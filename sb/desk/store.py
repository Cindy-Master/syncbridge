"""对话台的本地存储：对话、每一条记录、每个工具各自的原生会话。

一条记录（item）是对话里的一件事：用户消息、助手回复、执行的命令、改动的文件、出错、提示。
每个工具在这个对话里有自己的原生会话（provider thread），记着它「已经看过」到第几条，
下次再用这个工具时，只需把它没看过的那几条交接过去。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .providers import normalize_mode

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY, cwd TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, updated REAL NOT NULL,
    provider TEXT NOT NULL DEFAULT 'claude', model TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'default',
    source TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0,
    parent_id TEXT, kind TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
    provider TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'done', created REAL NOT NULL, updated REAL NOT NULL,
    UNIQUE (thread_id, ordinal)
);
CREATE INDEX IF NOT EXISTS items_by_thread ON items (thread_id, ordinal);
CREATE TABLE IF NOT EXISTS queue (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
    provider TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'default', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_threads (
    thread_id TEXT NOT NULL, provider TEXT NOT NULL, native_id TEXT NOT NULL DEFAULT '',
    covered INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
    PRIMARY KEY (thread_id, provider)
);
CREATE TABLE IF NOT EXISTS rewinds (
    thread_id TEXT PRIMARY KEY, token TEXT NOT NULL, native TEXT NOT NULL,
    backup TEXT NOT NULL, auto_title TEXT NOT NULL, paused INTEGER NOT NULL
);
"""

KINDS = ("user", "assistant", "command", "file_change", "question", "error", "notice", "reasoning")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=20)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(threads)")}
        if "parent_id" not in cols:
            self.db.execute("ALTER TABLE threads ADD COLUMN parent_id TEXT")
        if "kind" not in cols:
            self.db.execute("ALTER TABLE threads ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
        self.db.execute("CREATE INDEX IF NOT EXISTS threads_by_parent ON threads(parent_id, kind)")
        if "pinned" not in cols:    # 置顶的时间（0 = 没置顶）
            self.db.execute("ALTER TABLE threads ADD COLUMN pinned REAL NOT NULL DEFAULT 0")
        if "settled" not in cols:   # 收起来了（做完了先放一边；再发消息自动放回）
            self.db.execute("ALTER TABLE threads ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
        if "queue_paused" not in cols:
            self.db.execute("ALTER TABLE threads ADD COLUMN queue_paused INTEGER NOT NULL DEFAULT 0")
        if "rewound" not in {r[1] for r in self.db.execute("PRAGMA table_info(items)")}:
            self.db.execute("ALTER TABLE items ADD COLUMN rewound TEXT")
        # 页面和搜索保留完整时间线。只读 MCP 用原有的 visible_items，只许看本会话。
        self.db.execute("""CREATE INDEX IF NOT EXISTS session_boundaries ON items(thread_id, ordinal)
                        WHERE rewound IS NULL AND kind='notice' AND json_extract(data,'$.new_session')=1""")
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='timeline_items'").fetchone():
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("CREATE VIEW timeline_items AS SELECT * FROM items WHERE rewound IS NULL")
                self.db.execute("DROP VIEW IF EXISTS visible_items")
                self.db.execute("""CREATE VIEW visible_items AS SELECT i.* FROM timeline_items i
                    WHERE i.ordinal > coalesce((SELECT max(b.ordinal) FROM timeline_items b
                        WHERE b.thread_id=i.thread_id AND b.kind='notice'
                        AND json_extract(b.data,'$.new_session')=1), 0)""")
        self._migrate_modes()
        self._migrate_tasks()
        self._migrate_sidebar()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 4:
                self.db.execute("ALTER TABLE threads ADD COLUMN effort TEXT NOT NULL DEFAULT ''")
                # 原生会话可能跨工具切换保留上次的覆盖值，回到默认时用它判断是否要重载。
                self.db.execute("ALTER TABLE provider_threads ADD COLUMN effort TEXT NOT NULL DEFAULT ''")
                self.db.execute("PRAGMA user_version=4")

    def _migrate_sidebar(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] >= 3:
                return
            # 沿用旧 pinned 值作为降序排序键。旧收起标记没有时间，用最近活动时间补齐。
            self.db.execute("CREATE TABLE groups (id TEXT PRIMARY KEY, name TEXT NOT NULL, created REAL NOT NULL)")
            self.db.execute("ALTER TABLE threads ADD COLUMN settled_at REAL")
            self.db.execute("ALTER TABLE threads ADD COLUMN snooze_until REAL")
            self.db.execute("ALTER TABLE threads ADD COLUMN group_id TEXT")
            self.db.execute("ALTER TABLE threads ADD COLUMN project_root TEXT")
            self.db.execute("UPDATE threads SET settled_at=updated WHERE settled=1")
            self.db.execute("CREATE INDEX threads_by_group ON threads(group_id)")
            self.db.execute("CREATE INDEX threads_settled ON threads(archived,kind,settled_at DESC,id)")
            self.db.execute("CREATE INDEX threads_asleep ON threads(snooze_until) WHERE snooze_until IS NOT NULL")
            self.db.execute("PRAGMA user_version=3")

    def _migrate_tasks(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] >= 2:
                return
            self.db.execute("""CREATE TABLE delegated_tasks (
                task_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, child_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'working', mode TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT ''
            )""")
            self.db.execute("CREATE INDEX tasks_by_parent ON delegated_tasks(parent_id)")
            self.db.execute("PRAGMA user_version=2")

    def register_task(self, child, mode):
        # 卡片编号也是任务编号。保留首次交付的答案，之后在子对话里追问不会改掉它。
        with self.lock, self.db:
            card = self._insert_item(child["parent_id"], "notice", child["title"],
                                     {"child_id": child["id"], "task_status": "working"},
                                     child["provider"], child["model"], "done")
            self.db.execute("""INSERT INTO delegated_tasks(task_id,parent_id,child_id,title,mode)
                            VALUES(?,?,?,?,?)""", (card["id"], child["parent_id"], child["id"], child["title"], mode))
            return card

    def task(self, parent, task_id, deliver=False):
        with self.lock, self.db:
            if deliver:
                self.db.execute("""UPDATE delegated_tasks SET delivered=1
                                WHERE parent_id=? AND task_id=? AND status!='working'""", (parent, task_id))
            row = self.db.execute("SELECT * FROM delegated_tasks WHERE parent_id=? AND task_id=?",
                                  (parent, task_id)).fetchone()
            if not row:
                raise KeyError("没有这个子任务")
            return dict(row)

    def finish_task(self, child_id, status):
        with self.lock, self.db:
            row = self.db.execute("""UPDATE delegated_tasks SET status=?, result=coalesce((
                SELECT substr(text,1,8000) FROM timeline_items WHERE thread_id=? AND kind='assistant'
                ORDER BY ordinal DESC LIMIT 1),'') WHERE child_id=? AND status='working' RETURNING *""",
                                  (status, child_id, child_id)).fetchone()
            if row:
                self.db.execute("UPDATE items SET data=json_set(data,'$.task_status',?),updated=? WHERE id=?",
                                (status, time.time(), row["task_id"]))
                return dict(row)

    def task_of_child(self, child_id):
        """这个子任务对话对应的那条派活记录。"""
        with self.lock:
            row = self.db.execute("SELECT * FROM delegated_tasks WHERE child_id=?", (child_id,)).fetchone()
            return dict(row) if row else None

    def task_by_id(self, task_id):
        """按子任务编号找（不管是谁派的）。"""
        with self.lock:
            row = self.db.execute("SELECT * FROM delegated_tasks WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def reopen_task(self, child_id):
        """子任务被同桥退出打断、重启后接着做：改回「进行中」，做完照常把结果交给派它的对话。"""
        with self.lock, self.db:
            old = self.db.execute("SELECT status FROM delegated_tasks WHERE child_id=?", (child_id,)).fetchone()
            row = self.db.execute("""UPDATE delegated_tasks SET status='working', delivered=0, result=''
                WHERE child_id=? AND status IN ('failed','cancelled') RETURNING *""", (child_id,)).fetchone()
            if row:
                self.db.execute("UPDATE items SET data=json_set(data,'$.task_status','working'),updated=? WHERE id=?",
                                (time.time(), row["task_id"]))
                return {**dict(row), "was": old["status"]}   # was：原来是失败还是已取消，没接上时改回去

    def clear_queue(self, tid):
        with self.lock, self.db:
            return self.db.execute("DELETE FROM queue WHERE thread_id=?", (tid,)).rowcount


    def _migrate_modes(self):
        # 旧版 Claude / agy 的 default 指具体模式。迁移后新写入的 default 表示沿用工具默认。
        # 对话和队列一起升级，避免排队消息在重启后把旧值写回对话。
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] >= 1:
                return
            for table in ("threads", "queue"):
                # 按原记录编号更新，避免未知值先变成 default 又被二次映射成 ask。
                rows = self.db.execute(f"SELECT id, provider, mode FROM {table}").fetchall()
                for row_id, provider, mode in rows:
                    tier = normalize_mode(provider, mode, legacy=True)
                    if tier != mode:
                        self.db.execute(f"UPDATE {table} SET mode=? WHERE id=?", (tier, row_id))
            self.db.execute("PRAGMA user_version=1")

    # ---------- 对话 ----------
    def create_thread(self, cwd: str, title: str = "", provider: str = "claude", model: str = "",
                      mode: str = "default", source: str = "", *, parent_id=None, kind="", group_id=None, effort="") -> dict:
        with self.lock, self.db:
            if group_id is not None:
                if kind or parent_id:
                    raise ValueError("旁聊和子任务不能加入分组")
                self.group(group_id)
            return self._insert_thread(str(uuid.uuid4()), cwd, title, provider, model, mode,
                                       source, parent_id, kind, group_id, effort=effort)

    def _insert_thread(self, tid, cwd, title, provider, model, mode, source, parent_id, kind, group_id,
                       project_root=None, effort=""):
        now = time.time()
        self.db.execute("""INSERT INTO threads
            (id,cwd,title,created,updated,provider,model,mode,source,parent_id,kind,group_id,project_root,effort)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, cwd, title, now, now, provider, model, normalize_mode(provider, mode),
             source, parent_id, kind, group_id, project_root, effort))
        return self.thread(tid)

    def fork_thread(self, source: dict, upto: int, title: str, tidy) -> dict:
        """新开一个对话，带上原对话到 upto 为止的记录。序号照旧，「工具看到哪一条」才对得上；
        记录编号是新的，两边互不影响。tidy 逐条整理成 (文字, 附带数据, 状态)。"""
        with self.lock, self.db:
            new = self._insert_thread(str(uuid.uuid4()), source["cwd"], title, source["provider"], source["model"],
                                      source["mode"], "", None, "", source.get("group_id"),
                                      source.get("project_root"), source.get("effort") or "")
            rows = self.db.execute("SELECT * FROM timeline_items WHERE thread_id=? AND ordinal<=? ORDER BY ordinal",
                                   (source["id"], upto)).fetchall()
            for row in rows:
                it = _item(row)
                text, data, status = tidy(it)
                self.db.execute("INSERT INTO items (id, thread_id, ordinal, kind, text, data, provider, model, status, created, updated) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (str(uuid.uuid4()), new["id"], it["ordinal"], it["kind"], text,
                                 json.dumps(data, ensure_ascii=False), it["provider"], it["model"], status,
                                 it["created"], it["updated"]))
            return self.thread(new["id"])

    def create_batch(self, name, project_root, targets, mode):
        """所有工作区就绪后，分组和新对话一同提交。"""
        with self.lock, self.db:
            group = self._insert_group(name)
            rows = [self._insert_thread(tid, cwd, "", provider, model, mode, "", None, "",
                                        group["id"], project_root)
                    for tid, cwd, provider, model in targets]
            return group, rows

    def groups(self):
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM groups ORDER BY created,rowid")]

    def group(self, gid):
        with self.lock:
            row = self.db.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
            if not row:
                raise KeyError("没有这个分组")
            return dict(row)

    def _insert_group(self, name):
        gid = str(uuid.uuid4())
        self.db.execute("INSERT INTO groups VALUES(?,?,?)", (gid, name, time.time()))
        return self.group(gid)

    def group_create(self, name):
        with self.lock, self.db:
            return self._insert_group(name)

    def group_rename(self, gid, name):
        with self.lock, self.db:
            self.db.execute("UPDATE groups SET name=? WHERE id=?", (name, gid))
            return self.group(gid)

    def group_delete(self, gid):
        with self.lock, self.db:
            self.group(gid)
            self.db.execute("UPDATE threads SET group_id=NULL WHERE group_id=?", (gid,))
            self.db.execute("DELETE FROM groups WHERE id=?", (gid,))

    def members(self, gid):
        with self.lock:
            self.group(gid)
            return [dict(r) for r in self.db.execute("""SELECT * FROM threads WHERE group_id=?
                    AND kind='' AND archived=0 ORDER BY created,rowid""", (gid,))]

    def last_turn_failed(self, tid):
        with self.lock:
            row = self.db.execute("""SELECT json_extract(data,'$.turn.state') FROM timeline_items
                WHERE thread_id=? AND kind='user' AND NOT coalesce(json_extract(data,'$.steer'),0)
                ORDER BY ordinal DESC LIMIT 1""", (tid,)).fetchone()
            return bool(row and row[0] == "error")

    def set_group(self, tid, gid, until=None):
        with self.lock, self.db:
            if gid is not None:
                self.group(gid)
            row = self.thread(tid)
            if not row:
                raise KeyError(tid)
            if row["kind"] or row["parent_id"]:
                raise ValueError("旁聊和子任务不能加入分组")
            self.db.execute("UPDATE threads SET group_id=?,snooze_until=coalesce(?,snooze_until) WHERE id=?",
                            (gid, until, tid))
            return self.thread(tid)

    def sidebar_rows(self, now, offset, limit):
        with self.lock, self.db:
            self.db.execute("""UPDATE threads SET snooze_until=NULL
                            WHERE snooze_until IS NOT NULL AND snooze_until!=-1 AND snooze_until<=?""", (now,))
            base = """SELECT t.*, (SELECT count(*) FROM timeline_items i WHERE i.thread_id=t.id) AS items
                      FROM threads t WHERE archived=0 AND kind='' AND settled_at """
            rows = self.db.execute(base + "IS NULL ORDER BY updated DESC,rowid DESC").fetchall()
            page = self.db.execute(base + "IS NOT NULL ORDER BY settled_at DESC,id LIMIT ? OFFSET ?",
                                   (limit + 1, offset)).fetchall()
            return [dict(r) for r in rows + page[:limit]], len(page) > limit

    def save_sidebar(self, rows):
        # 只写整理字段，撤销不改消息、标题、组别或活动时间。兼容旧列表的 settled 布尔值。
        with self.lock, self.db:
            self.db.executemany("""UPDATE threads SET pinned=:pinned, settled_at=:settled_at,
                settled=(:settled_at IS NOT NULL), snooze_until=:snooze_until, archived=:archived
                WHERE id=:id""", rows)

    def top_pin(self):
        with self.lock:
            return self.db.execute("SELECT coalesce(max(pinned),0) FROM threads").fetchone()[0]

    def reorder_pinned(self, ids):
        with self.lock, self.db:
            visible = self.db.execute("""SELECT id,pinned FROM threads WHERE kind='' AND archived=0
                AND pinned>0 AND snooze_until IS NULL AND settled_at IS NULL ORDER BY pinned DESC,id""").fetchall()
            if (not isinstance(ids, (list, tuple)) or not all(isinstance(key, str) for key in ids)
                    or len(ids) != len(visible) or set(ids) != {r["id"] for r in visible}):
                raise ValueError("请提交当前置顶区的全部对话编号，不能遗漏或重复")
            # 只交换可见的位置，保留暂时隐藏的置顶对话的位置。
            self.db.executemany("UPDATE threads SET pinned=? WHERE id=?",
                                [(r["pinned"], tid) for r, tid in zip(visible, ids)])

    def touch_family(self, tid):
        with self.lock, self.db:
            self.db.execute("""WITH RECURSIVE lineage(id) AS (
                    SELECT ? UNION SELECT t.parent_id FROM threads t JOIN lineage l ON l.id=t.id
                    WHERE t.parent_id IS NOT NULL)
                UPDATE threads SET updated=? WHERE id IN lineage""", (tid, time.time()))

    def wake(self, tid, reopen=False):
        with self.lock, self.db:
            if reopen:
                self.db.execute("""UPDATE threads SET settled=0,settled_at=NULL,snooze_until=NULL
                                WHERE id=? AND (settled=1 OR snooze_until IS NOT NULL)""", (tid,))
            else:
                self.db.execute("UPDATE threads SET snooze_until=NULL WHERE id=? AND snooze_until IS NOT NULL",
                                (tid,))

    def thread(self, tid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM threads WHERE id=?", (tid,)).fetchone()
        return dict(r) if r else None

    def threads(self, limit: int = 300, archived: bool = False) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT t.*, (SELECT count(*) FROM timeline_items i WHERE i.thread_id=t.id) AS items "
                "FROM threads t WHERE kind='' AND archived=? ORDER BY updated DESC LIMIT ?", (int(archived), limit)).fetchall()
        return [dict(r) for r in rows]

    def children(self, parent_id: str) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(
                """SELECT t.*, d.task_id, d.status AS task_status FROM threads t
                   LEFT JOIN delegated_tasks d ON t.id=d.child_id WHERE t.parent_id=? ORDER BY updated DESC""", (parent_id,))]

    def families(self, parents):
        """批量读取左栏的子对话，不让每次刷新都对每个对话单独查库。"""
        groups = {}
        if parents:
            marks = ",".join("?" * len(parents))
            with self.lock:
                rows = self.db.execute(f"""WITH RECURSIVE family(root,id) AS (
                        SELECT parent_id,id FROM threads WHERE parent_id IN ({marks})
                        UNION SELECT f.root,t.id FROM threads t JOIN family f ON t.parent_id=f.id)
                    SELECT f.root,t.*,d.task_id,d.status AS task_status FROM family f
                    JOIN threads t ON t.id=f.id LEFT JOIN delegated_tasks d ON t.id=d.child_id
                    ORDER BY t.updated DESC""", parents)
                for row in rows:
                    child = dict(row)
                    groups.setdefault(child.pop("root"), []).append(child)
        return groups

    def archive(self, tid, on):
        with self.lock, self.db:
            self.db.execute("""WITH RECURSIVE family(id) AS (
                                SELECT ? UNION SELECT t.id FROM threads t JOIN family f ON t.parent_id=f.id)
                            UPDATE threads SET archived=? WHERE id IN family""", (tid, int(on)))

    def move_thread(self, tid, cwd):
        """换项目文件夹：各家的原生会话是在原来的文件夹里开的，一起作废（下一轮按历史交接）。"""
        with self.lock, self.db:
            self.db.execute("UPDATE threads SET cwd=?, project_root=NULL WHERE id=?", (cwd, tid))
            self.db.execute("DELETE FROM provider_threads WHERE thread_id=?", (tid,))
            self.db.execute("DELETE FROM rewinds WHERE thread_id=?", (tid,))

    def clear_session(self, tid):
        # 旧的撤销凭据也能恢复原生会话，必须与分隔线一起提交。
        with self.lock, self.db:
            self.db.execute("DELETE FROM provider_threads WHERE thread_id=?", (tid,))
            self.db.execute("DELETE FROM rewinds WHERE thread_id=?", (tid,))
            return self._insert_item(tid, "notice", "新会话", {"new_session": True}, "", "", "done")

    def update_thread(self, tid: str, touch: bool = True, **fields) -> None:
        """touch=False：只是整理（置顶、收起、改名、归档），不算对话有新动静，不改「最近活动」时间。"""
        allowed = {k: v for k, v in fields.items() if k in ("title", "provider", "model", "mode", "effort", "archived", "cwd", "pinned", "settled", "queue_paused")}
        if "settled" in allowed:
            allowed["settled_at"] = time.time() if allowed["settled"] else None
        if not allowed:
            return
        with self.lock:
            if "mode" in allowed:
                provider = allowed.get("provider") or (self.thread(tid) or {}).get("provider")
                allowed["mode"] = normalize_mode(provider, allowed["mode"])
            sets = ", ".join(f"{k}=?" for k in allowed) + (", updated=?" if touch else "")
            args = (*allowed.values(), *((time.time(),) if touch else ()), tid)
            self.db.execute(f"UPDATE threads SET {sets} WHERE id=?", args)
            self.db.commit()

    def search(self, q: str, limit: int = 40) -> list[dict]:
        """按标题、项目目录、对话内容找（不含已归档）。引号括起来的整段要原样出现，其余每个词都要出现。"""
        import re as _re
        terms = [a or b for a, b in _re.findall(r'"([^"]+)"|(\S+)', q or "")][:8]
        if not terms:
            return []
        esc = lambda s: "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        hits = None
        with self.lock:
            for term in terms:
                like = esc(term)
                ids = {r[0] for r in self.db.execute(
                    "SELECT id FROM threads WHERE archived=0 AND kind='' AND (title LIKE ? ESCAPE '\\' OR cwd LIKE ? ESCAPE '\\') "
                    "UNION SELECT i.thread_id FROM timeline_items i JOIN threads t ON t.id=i.thread_id "
                    "WHERE t.archived=0 AND t.kind='' AND i.kind IN ('user','assistant') AND i.text LIKE ? ESCAPE '\\'", (like, like, like))}
                hits = ids if hits is None else hits & ids
                if not hits:
                    return []
            out = []
            for tid in hits:
                t = dict(self.db.execute("SELECT * FROM threads WHERE id=?", (tid,)).fetchone())
                m = self.db.execute("SELECT ordinal, kind, text FROM timeline_items WHERE thread_id=? AND kind IN ('user','assistant') "
                                    "AND text LIKE ? ESCAPE '\\' ORDER BY ordinal DESC LIMIT 1", (tid, esc(terms[0]))).fetchone()
                if m:
                    s = m["text"].replace("\n", " ")
                    k = s.lower().find(terms[0].lower())
                    t["snippet"] = ("…" if k > 30 else "") + s[max(0, k - 30): k + 90]
                    t["snippet_kind"] = m["kind"]
                out.append(t)
        out.sort(key=lambda t: t["updated"], reverse=True)
        return out[:limit]

    # ---------- 记录 ----------
    def rewind(self, tid, item, backup):
        """只保留最近一次撤销凭据。旧批次仍留在 items 中，记录编号永不复用。"""
        token = uuid.uuid4().hex
        with self.lock, self.db:
            native = [dict(r) for r in self.db.execute("SELECT * FROM provider_threads WHERE thread_id=?", (tid,))]
            t = self.thread(tid)
            self.db.execute("UPDATE items SET rewound=? WHERE thread_id=? AND ordinal>=? AND rewound IS NULL",
                            (token, tid, item["ordinal"]))
            self.db.execute("DELETE FROM provider_threads WHERE thread_id=?", (tid,))
            title = ""
            if (t["title"] and t["title"] == item["text"].partition("\n")[0][:40]
                    and not self.db.execute("SELECT 1 FROM timeline_items WHERE thread_id=? AND kind='user'", (tid,)).fetchone()):
                title = t["title"]
                self.db.execute("UPDATE threads SET title='' WHERE id=?", (tid,))
            self.db.execute("INSERT OR REPLACE INTO rewinds VALUES (?,?,?,?,?,?)",
                            (tid, token, json.dumps(native), json.dumps(backup), title, t["queue_paused"]))
            self.db.execute("UPDATE threads SET queue_paused=1 WHERE id=? AND EXISTS "
                            "(SELECT 1 FROM queue WHERE thread_id=?)", (tid, tid))
        return token

    def rewind_backup(self, tid, token):
        with self.lock:
            row = self.db.execute("SELECT * FROM rewinds WHERE thread_id=? AND token=?", (tid, token)).fetchone()
            if not row:
                raise ValueError("对话已经变了，不能再撤销这次退回")
            return json.loads(row["backup"])

    def rewind_undo(self, tid, token):
        with self.lock, self.db:
            row = self.db.execute("DELETE FROM rewinds WHERE thread_id=? AND token=? RETURNING *", (tid, token)).fetchone()
            if not row:
                raise ValueError("对话已经变了，不能再撤销这次退回")
            self.db.execute("UPDATE items SET rewound=NULL WHERE thread_id=? AND rewound=?", (tid, token))
            native = ({"effort": "", **pt} for pt in json.loads(row["native"]))
            self.db.executemany("INSERT INTO provider_threads (thread_id,provider,native_id,covered,model,updated,effort) "
                                "VALUES (:thread_id,:provider,:native_id,:covered,:model,:updated,:effort)", native)
            self.db.execute("UPDATE threads SET title=CASE WHEN title='' THEN ? ELSE title END, queue_paused=? WHERE id=?",
                            (row["auto_title"], row["paused"], tid))

    def _insert_item(self, tid, kind, text, data, provider, model, status, created=None):
        """由调用方持锁并提交，方便和出队、异常恢复放在同一个事务里。"""
        now = time.time()
        iid = str(uuid.uuid4())
        if kind == "user":
            self.db.execute("DELETE FROM rewinds WHERE thread_id=?", (tid,))
        n = self.db.execute("SELECT coalesce(max(ordinal), 0) + 1 FROM items WHERE thread_id=?", (tid,)).fetchone()[0]
        self.db.execute("INSERT INTO items (id, thread_id, ordinal, kind, text, data, provider, model, status, created, updated) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (iid, tid, n, kind, text, json.dumps(data or {}, ensure_ascii=False), provider, model, status,
                         created or now, now))
        self.db.execute("UPDATE threads SET updated=? WHERE id=?", (now, tid))
        return self.item(iid)

    def add_item(self, tid: str, kind: str, text: str = "", data: dict | None = None, provider: str = "",
                 model: str = "", status: str = "done", created: float | None = None) -> dict:
        if kind not in KINDS:
            raise ValueError(kind)
        with self.lock, self.db:
            return self._insert_item(tid, kind, text, data, provider, model, status, created)

    def recover_interrupted(self):
        """只在对话台启动时处理。插话属于前面那一轮，导入记录本来就没有结束信息。"""
        with self.lock, self.db:
            for row in self.db.execute("SELECT child_id FROM delegated_tasks WHERE status='working'").fetchall():
                self.finish_task(row[0], "failed")
            self.db.execute("""UPDATE items SET text='上次的确认已结束',data=json_set(data,'$.pending',0)
                            WHERE kind='notice' AND json_extract(data,'$.child_id') IS NOT NULL
                            AND json_extract(data,'$.pending')=1""")
            self.db.execute("UPDATE items SET status='interrupted' WHERE status='running' AND rewound IS NULL")
            rows = self.db.execute("""
                SELECT i.* FROM threads t JOIN timeline_items i ON i.id=(
                    SELECT id FROM timeline_items WHERE thread_id=t.id AND kind='user'
                    AND NOT coalesce(json_extract(data, '$.steer'), 0)
                    ORDER BY ordinal DESC LIMIT 1)
            """).fetchall()
            for row in rows:
                data = json.loads(row["data"])
                turn = data.get("turn") or {}
                if data.get("imported") or turn.get("state"):
                    continue
                data["turn"] = {**turn, "state": "interrupted"}
                # 同桥没来得及收尾就没了（崩了、被杀、关机超时）：这一轮是被退出打断的，启动后可以接着做
                data["cut"] = "crash"
                self.db.execute("UPDATE items SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), row["id"]))
                self._insert_item(row["thread_id"], "notice", "上次关闭时这一轮还没做完", {}, row["provider"], "", "done")

    def cut_turns(self) -> list[dict]:
        """被同桥退出打断、启动后还没判过要不要接着做的轮次（它们的用户消息），按被打断的先后。
        data.cut 只有被退出打断的轮次才有（正常退出时还在跑记 shutdown / waiting，没来得及收尾记 crash）；
        data.resume 是判过之后记下的结果，有了就不再判。已经不是最后一轮的、被退回的也列出来，好让调用方把它们记成不接。"""
        with self.lock:
            rows = self.db.execute("""SELECT * FROM items WHERE kind='user'
                AND json_extract(data, '$.cut') IS NOT NULL AND json_extract(data, '$.resume') IS NULL
                ORDER BY created, id""").fetchall()
        return [_item(r) for r in rows]

    def settle_cut(self, iid: str, state: str) -> None:
        """记下对一个被打断轮次的处理结果。被退回的记录也要能记上，所以不走 update_item。"""
        with self.lock, self.db:
            self.db.execute("UPDATE items SET data=json_set(data, '$.resume', ?) WHERE id=?", (state, iid))

    def last_user(self, tid: str) -> dict | None:
        """这个对话最后一轮的用户消息（不算插话）。"""
        with self.lock:
            r = self.db.execute("""SELECT * FROM timeline_items WHERE thread_id=? AND kind='user'
                AND NOT coalesce(json_extract(data, '$.steer'), 0) ORDER BY ordinal DESC LIMIT 1""", (tid,)).fetchone()
        return _item(r) if r else None

    def update_item(self, iid: str, text: str | None = None, data: dict | None = None, status: str | None = None) -> dict:
        with self.lock:
            cur = self.item(iid)
            if not cur:
                raise KeyError(iid)
            merged = dict(cur["data"])
            if data:
                merged.update(data)
            self.db.execute("UPDATE items SET text=?, data=?, status=?, updated=? WHERE id=?",
                            (cur["text"] if text is None else text, json.dumps(merged, ensure_ascii=False),
                             cur["status"] if status is None else status, time.time(), iid))
            self.db.commit()
        return self.item(iid)

    def delete_item(self, iid: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM items WHERE id=?", (iid,))
            self.db.commit()

    # ---------- 排队的消息（工具还在跑时发的，等这一轮做完再发） ----------
    def take_queued(self, tid: str, qid: str, *, steer=False, provider=None, model=None) -> dict:
        """出队和记录用户消息一同提交，插入失败时原队列不变。"""
        with self.lock, self.db:
            row = self.db.execute("DELETE FROM queue WHERE thread_id=? AND id=? RETURNING *", (tid, qid)).fetchone()
            if not row:
                raise KeyError(qid)
            data = json.loads(row["data"])
            if steer:
                data["steer"] = True
            return self._insert_item(tid, "user", row["text"], data, provider or row["provider"], row["model"] if model is None else model, "done")

    def restore_queued(self, q: dict, iid: str):
        """启动或插话失败，原编号、顺序和附件一起还原。"""
        with self.lock, self.db:
            self.db.execute("DELETE FROM items WHERE thread_id=? AND id=?", (q["thread_id"], iid))
            self.db.execute("INSERT INTO queue (id, thread_id, text, data, provider, model, mode, created) "
                            "VALUES (?,?,?,?,?,?,?,?)", (q["id"], q["thread_id"], q["text"], json.dumps(q["data"]),
                                                         q["provider"], q["model"], q["mode"], q["created"]))

    def queue(self, tid: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM queue WHERE thread_id=? ORDER BY created", (tid,)).fetchall()
        return [{**dict(r), "data": json.loads(r["data"] or "{}")} for r in rows]

    def queue_add(self, tid: str, text: str, data: dict | None, provider: str, model: str, mode: str,
                  created: float | None = None) -> dict:
        mode = normalize_mode(provider, mode)
        qid = str(uuid.uuid4())
        with self.lock:
            self.db.execute("INSERT INTO queue (id, thread_id, text, data, provider, model, mode, created) VALUES (?,?,?,?,?,?,?,?)",
                            (qid, tid, text, json.dumps(data or {}, ensure_ascii=False), provider, model, mode,
                             time.time() if created is None else created))
            self.db.commit()
        return next(q for q in self.queue(tid) if q["id"] == qid)

    def queue_remove(self, qid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM queue WHERE id=?", (qid,)).fetchone()
            if not r:
                return None
            self.db.execute("DELETE FROM queue WHERE id=?", (qid,))
            self.db.commit()
        return {**dict(r), "data": json.loads(r["data"] or "{}")}

    def item(self, iid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM timeline_items WHERE id=?", (iid,)).fetchone()
        return _item(r) if r else None

    def items(self, tid: str, after: int = 0, before: int | None = None) -> list[dict]:
        q, args = "SELECT * FROM timeline_items WHERE thread_id=? AND ordinal>?", [tid, after]
        if before is not None:
            q += " AND ordinal<?"
            args.append(before)
        with self.lock:
            rows = self.db.execute(q + " ORDER BY ordinal", args).fetchall()
        return [_item(r) for r in rows]

    # ---------- 各工具的原生会话 ----------
    def provider_thread(self, tid: str, provider: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM provider_threads WHERE thread_id=? AND provider=?", (tid, provider)).fetchone()
        return dict(r) if r else None

    def set_provider_thread(self, tid: str, provider: str, native_id: str, covered: int, model: str = "",
                            effort: str = "") -> None:
        with self.lock:
            self.db.execute("INSERT INTO provider_threads (thread_id, provider, native_id, covered, model, updated, effort) VALUES (?,?,?,?,?,?,?) "
                            "ON CONFLICT(thread_id, provider) DO UPDATE SET native_id=excluded.native_id, covered=excluded.covered, "
                            "model=excluded.model, updated=excluded.updated, effort=excluded.effort",
                            (tid, provider, native_id, covered, model, time.time(), effort))
            self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()


def has_cut_turns(path) -> bool:
    """不创建对话台，先只读地看一眼：有没有上次退出时被打断、还没判过的轮次。
    最后一轮没有结束信息的（还没被 recover_interrupted 标过）也算。库读不了就当有，交给对话台自己判断。"""
    path = Path(path)
    if not path.is_file():
        return False
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            return db.execute("""
                SELECT 1 FROM items WHERE kind='user'
                    AND json_extract(data, '$.cut') IS NOT NULL AND json_extract(data, '$.resume') IS NULL
                UNION ALL
                SELECT 1 FROM threads t JOIN items i ON i.id=(
                    SELECT id FROM items WHERE thread_id=t.id AND kind='user' AND rewound IS NULL
                    AND NOT coalesce(json_extract(data, '$.steer'), 0)
                    ORDER BY ordinal DESC LIMIT 1)
                WHERE json_extract(i.data, '$.turn.state') IS NULL
                AND NOT coalesce(json_extract(i.data, '$.imported'), 0)
                LIMIT 1""").fetchone() is not None
        finally:
            db.close()
    except sqlite3.Error:
        return True


def _item(r) -> dict:
    d = dict(r)
    d.pop("rewound", None)
    try:
        d["data"] = json.loads(d.get("data") or "{}")
    except ValueError:
        d["data"] = {}
    return d
