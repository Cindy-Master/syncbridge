"""数据库合并：处理 Codex、Antigravity 这类「把重要记录存在数据库里」的软件。

为什么不能把数据库当普通文件传：
  软件开着的时候，数据库文件是「半成品」——一部分内容还在旁边的日志文件里。
  直接拷走会得到残缺的库；直接拷进来会把正在用的库冲掉。两台都开着还会互相覆盖。

本模块的做法：
  导出：用数据库自带的「在线备份」给本机的库拍一张完整快照，放进一个专门的交换目录，
        由同步引擎传给对面。原库不受任何影响，软件开着也能拍。
  合并：收到对面的快照后，把里面的记录「按条」并进本机的库：
        本机没有的 → 加进来；两边都有的 → 留较新的那条；本机独有的 → 原样保留。
        从不删除任何记录。合并前先给本机的库留一份备份。
  路径：两台电脑主目录不同时，把记录里的路径前缀换成本机的。

安全模式（默认开）：对应的软件开着时不动它的库，标成「待合并」，等软件关了再并。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import tomllib
from pathlib import Path

# ---------- 基础 ----------


def _uri(path: Path, **params) -> str:
    q = "&".join(f"{k}={v}" for k, v in params.items())
    return Path(path).resolve().as_uri() + ("?" + q if q else "")


def open_live_ro(path: Path) -> sqlite3.Connection:
    """只读打开一个可能正被软件使用的库。"""
    return sqlite3.connect(_uri(path, mode="ro"), uri=True, timeout=15)


def open_snapshot(path: Path) -> sqlite3.Connection:
    """打开一份快照：声明它不会再变，不产生任何旁路文件。"""
    return sqlite3.connect(_uri(path, immutable=1), uri=True, timeout=15)


def snapshot(src: Path, dst: Path, tmp_dir: Path) -> None:
    """给 src 拍一张完整、自洽的快照到 dst。先写到临时目录再一步换入，对面永远拿不到半张。"""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / (dst.name + f".{os.getpid()}.tmp")
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        if p.exists():
            p.unlink()
    s = open_live_ro(src)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d)
        # 让快照成为单个文件：把日志模式改回最朴素的那种
        d.execute("pragma journal_mode=delete")
        d.commit()
    finally:
        d.close()
        s.close()
    for p in (Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        if p.exists():
            p.unlink()
    os.replace(tmp, dst)


def install_copy(src: Path, dst: Path) -> None:
    """把一份快照整个安放到 dst（用于「一个对话一个库」的软件）。
    先在旁边写好临时文件、恢复成软件惯用的日志模式，再一步换入。"""
    tmp = dst.with_name(dst.name + ".sbtmp")
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        if p.exists():
            p.unlink()
    shutil.copyfile(src, tmp)
    con = sqlite3.connect(tmp)
    try:
        con.execute("pragma journal_mode=wal")
        con.commit()
    finally:
        con.close()  # 最后一个连接关闭时，日志会并回主文件并自行删除
    for p in (Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        if p.exists():
            p.unlink()
    os.replace(tmp, dst)


def integrity_ok(path: Path, snapshot_mode: bool = True) -> bool:
    try:
        con = open_snapshot(path) if snapshot_mode else open_live_ro(path)
        try:
            return con.execute("pragma integrity_check").fetchone()[0] == "ok"
        finally:
            con.close()
    except sqlite3.Error:
        return False


def sig(path: Path) -> list:
    """库文件的「指纹」：主文件和日志文件的大小与修改时间。变了就说明有新内容。"""
    out = []
    for p in (path, Path(str(path) + "-wal")):
        try:
            st = p.stat()
            out += [st.st_size, st.st_mtime_ns]
        except OSError:
            out += [0, 0]
    return out


def _cols(con: sqlite3.Connection, schema: str, table: str):
    return con.execute(f'pragma {schema}.table_info("{table}")').fetchall()  # cid,name,type,notnull,dflt,pk


def merge_tables(dst: Path, src: Path, spec: dict[str, str | None],
                 rewrite: list[tuple[str, str]] | None = None,
                 path_cols: dict[str, list[str]] | None = None) -> dict:
    """把快照 src 里 spec 列出的表并进 dst。
    spec: 表名 → 用来比新旧的列（None 表示这张表只补缺、不覆盖）
    返回 {表名: {"added": n, "updated": m} | {"skipped": 原因}}"""
    rewrite = [(a, b) for a, b in (rewrite or []) if a and a != b]
    path_cols = path_cols or {}
    out: dict = {}
    con = sqlite3.connect(_uri(dst), uri=True, timeout=20)
    try:
        con.execute("pragma busy_timeout=20000")
        con.execute("attach database ? as src", (_uri(src, immutable=1),))
        con.execute("begin immediate")
        for table, fresh in spec.items():
            d = _cols(con, "main", table)
            s = _cols(con, "src", table)
            if not d or not s:
                out[table] = {}  # 这个版本的软件没有这张表，属正常，不必提示
                continue
            s_names = {c[1] for c in s}
            common = [c[1] for c in d if c[1] in s_names]
            pk = [c[1] for c in sorted((c for c in d if c[5]), key=lambda c: c[5])]
            if not pk or any(p not in s_names for p in pk):
                out[table] = {"skipped": "没有可用来对条目的主键"}
                continue
            lacking = [c[1] for c in d if c[3] and c[4] is None and c[1] not in s_names and not c[5]]
            if lacking:
                out[table] = {"skipped": "对面的表缺少必填列：" + "、".join(lacking)}
                continue

            def expr(col: str) -> str:
                e = f's."{col}"'
                if rewrite and col in path_cols.get(table, []):
                    for _ in rewrite:
                        e = f"replace({e}, ?, ?)"
                return e

            def params(cols_: list[str]) -> list[str]:
                p: list[str] = []
                for col in cols_:
                    if rewrite and col in path_cols.get(table, []):
                        # replace 是从里往外套的，参数顺序要和嵌套顺序一致
                        for a, b in rewrite:
                            p += [a, b]
                return p

            on = " AND ".join(f'd."{p}" IS s."{p}"' for p in pk)
            col_list = ", ".join(f'"{c}"' for c in common)
            sel_list = ", ".join(expr(c) for c in common)
            before = con.total_changes
            con.execute(
                f'INSERT OR IGNORE INTO main."{table}" ({col_list}) SELECT {sel_list} FROM src."{table}" s '
                f'WHERE NOT EXISTS (SELECT 1 FROM main."{table}" d WHERE {on})', params(common))
            added = con.total_changes - before
            updated = 0
            non_pk = [c for c in common if c not in pk]
            if fresh and fresh in common and non_pk:
                set_cols = ", ".join(f'"{c}"' for c in non_pk)
                set_sel = ", ".join(expr(c) for c in non_pk)
                before = con.total_changes
                con.execute(
                    f'UPDATE main."{table}" AS d SET ({set_cols}) = (SELECT {set_sel} FROM src."{table}" s WHERE {on}) '
                    f'WHERE EXISTS (SELECT 1 FROM src."{table}" s WHERE {on} AND s."{fresh}" > d."{fresh}")',
                    params(non_pk))
                updated = con.total_changes - before
            out[table] = {"added": added, "updated": updated}
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        try:
            con.execute("detach database src")
        except sqlite3.Error:
            pass
        con.close()
    return out


ROLLOUT_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([0-9a-f-]{36})(?:_([0-9a-f-]{36}))?\.jsonl(?:\.zst)?$")


def _schema_in(sql: str, table: str, schema: str) -> str:
    """把 CREATE TABLE 语句改成建在指定的库里。"""
    return re.sub(r'^\s*CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?["`]?' + re.escape(table) + r'["`]?',
                  f'CREATE TABLE {schema}."{table}"', sql, count=1, flags=re.I)


def write_history_pack(src: Path, h: str, dst: Path, schema: dict, tables: list[str], hver, tmp_dir: Path) -> None:
    """把按轮库里某一段（编号 h）的所有行打成一个小库。在同一个读事务里取，保证各表彼此对得上。"""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{h}.{os.getpid()}.pack"
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(_uri(tmp, mode="rwc"), uri=True)
    try:
        con.execute("attach database ? as s", (_uri(src, mode="ro"),))
        con.execute("begin")
        for t in tables:
            if t in schema and schema[t]:
                con.execute(_schema_in(schema[t], t, "main"))
                con.execute(f'insert into main."{t}" select * from s."{t}" where thread_id = ?', (h,))
        o, b = con.execute("select next_rollout_ordinal, next_rollout_byte_offset from s.thread_history_projection_state "
                           "where thread_id = ?", (h,)).fetchone() or (0, 0)
        con.execute("create table sb_meta (k text primary key, v text)")
        con.executemany("insert into sb_meta values (?, ?)",
                        [("id", h), ("ordinal", str(o)), ("offset", str(b)), ("hver", str(hver))])
        con.commit()
        con.execute("detach database s")
    finally:
        con.close()
    os.replace(tmp, dst)


def write_schema_template(src: Path, dst: Path, tmp_dir: Path) -> None:
    """只带结构不带内容的空库：所有表、索引，外加 Codex 自己的建库版本记录（_sqlx_migrations）。
    对面本机还没有这个库时，照它建一个，和 Codex 自己建出来的一样。"""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / (dst.name + f".{os.getpid()}.tpl")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(_uri(tmp, mode="rwc"), uri=True)
    try:
        con.execute("attach database ? as s", (_uri(src, mode="ro"),))
        con.execute("begin")
        objs = con.execute("select type, name, sql from s.sqlite_master where sql is not null "
                           "and name not like 'sqlite_%' order by case type when 'table' then 0 else 1 end, rowid").fetchall()
        for typ, name, sql in objs:
            if typ == "table":
                con.execute(_schema_in(sql, name, "main"))
            else:
                con.execute(sql)  # 索引、触发器：语句里不带库名，默认建在 main
        if any(o[1] == "_sqlx_migrations" for o in objs):
            con.execute("insert into main._sqlx_migrations select * from s._sqlx_migrations")
        con.commit()
        con.execute("detach database s")
    finally:
        con.close()
    os.replace(tmp, dst)


def create_from_template(tpl: Path, dst: Path) -> None:
    """按模板建库，日志模式与 Codex 惯用的一致。dst 已存在则什么都不做。"""
    if dst.exists():
        return
    t = dst.with_name(dst.name + ".sbtmp")
    shutil.copyfile(tpl, t)
    con = sqlite3.connect(t)
    try:
        con.execute("pragma journal_mode=wal")
        con.commit()
    finally:
        con.close()
    for x in (Path(str(t) + "-wal"), Path(str(t) + "-shm")):
        if x.exists():
            x.unlink()
    os.replace(t, dst)


def replace_history(local: Path, pack: Path, h: str, tables: list[str]) -> None:
    """用包里的内容整段替换本机按轮库里的这一段。一个事务，失败就整段不动。"""
    con = sqlite3.connect(_uri(local), uri=True, timeout=30)
    try:
        con.execute("pragma busy_timeout=30000")
        con.execute("attach database ? as p", (_uri(pack, immutable=1),))
        con.execute("begin immediate")
        for t in tables:
            d = [c[1] for c in _cols(con, "main", t)]
            s = {c[1] for c in _cols(con, "p", t)}
            if not d or not s:
                continue
            common = ", ".join(f'"{c}"' for c in d if c in s)
            con.execute(f'delete from main."{t}" where thread_id = ?', (h,))
            con.execute(f'insert into main."{t}" ({common}) select {common} from p."{t}" where thread_id = ?', (h,))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        try:
            con.execute("detach database p")
        except sqlite3.Error:
            pass
        con.close()


_BARE = re.compile(r"^[A-Za-z0-9_-]+$")


def toml_key(k: str) -> str:
    if _BARE.match(k):
        return k
    if "'" not in k and "\n" not in k:
        return f"'{k}'"  # 字面量写法，路径里的反斜杠不用转义
    return json.dumps(k, ensure_ascii=False)


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)  # JSON 字符串的转义写法 TOML 也认
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{toml_key(k)} = {toml_value(x)}" for k, x in v.items()) + " }"
    raise ValueError(f"无法写成配置的值：{v!r}")


def toml_table(path: list[str], body: dict) -> str:
    head = "[" + ".".join(toml_key(p) for p in path) + "]"
    return head + "\n" + "".join(f"{toml_key(k)} = {toml_value(v)}\n" for k, v in body.items())


# ---------- 软件是否开着 ----------
_proc_cache: tuple[float, set[str]] = (0.0, set())


def running_processes() -> set[str]:
    global _proc_cache
    if time.time() - _proc_cache[0] < 5:
        return _proc_cache[1]
    names: set[str] = set()
    try:
        r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=20,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        for line in r.stdout.decode("mbcs", "replace").splitlines():
            if line.startswith('"'):
                n = line.split('","')[0].strip('"').lower()
                names.add(n[:-4] if n.endswith(".exe") else n)
    except Exception:
        pass
    _proc_cache = (time.time(), names)
    return names


def home_rewrites(peer_home: str, my_home: str) -> list[tuple[str, str]]:
    """主目录不同时要替换的几种写法：反斜杠、JSON 里的双反斜杠、正斜杠。"""
    if not peer_home or not my_home or os.path.normcase(peer_home) == os.path.normcase(my_home):
        return []
    a, b = peer_home.rstrip("\\/"), my_home.rstrip("\\/")
    return [
        (a.replace("\\", "\\\\"), b.replace("\\", "\\\\")),
        (a, b),
        (a.replace("\\", "/"), b.replace("\\", "/")),
    ]


# ---------- 各软件 ----------
class Adapter:
    item_id = ""
    app = ""
    label = ""
    processes: list[str] = []

    def __init__(self, home: Path):
        self.home = Path(home)

    def present(self) -> bool:
        raise NotImplementedError

    def is_running(self) -> bool:
        procs = running_processes()
        return any(p in procs for p in self.processes)

    def export(self, out_dir: Path, tmp: Path, record: dict) -> int:
        raise NotImplementedError

    def pending(self, in_dir: Path, record: dict) -> int:
        """对面还有多少份快照没并进来。"""
        raise NotImplementedError

    def import_(self, in_dir: Path, backups: Path, tmp: Path, record: dict, rewrite) -> dict:
        raise NotImplementedError


def _latest(dir_: Path, prefix: str) -> Path | None:
    """Codex 的库名带版本号（state_5.sqlite），取号最大的那个。"""
    best = None
    for p in dir_.glob(prefix + "_*.sqlite"):
        try:
            n = int(p.stem.split("_")[-1])
        except ValueError:
            continue
        if best is None or n > best[0]:
            best = (n, p)
    return best[1] if best else None


def _schema_version(con: sqlite3.Connection, schema: str = "main"):
    try:
        return con.execute(f"select max(version) from {schema}._sqlx_migrations").fetchone()[0]
    except sqlite3.Error:
        return None


class CodexAdapter(Adapter):
    item_id = "app-codex"
    app = "codex"
    label = "Codex"
    processes = ["codex", "codex-code-mode-host"]

    # 表名 → 比新旧用的列。顺序：先父表后子表
    SPEC = {
        "state": {
            "threads": "updated_at",
            "thread_spawn_edges": None,
            "thread_sections": None,
            "thread_read_receipts": None,
            "thread_attachments": None,
            "projects": "updated_at_ms",
            "project_roots": None,
            "project_idempotency_keys": None,
        },
        "goals": {"thread_goals": "updated_at_ms"},
    }
    PATH_COLS = {"threads": ["rollout_path", "cwd", "sandbox_policy"], "project_roots": ["path"]}

    @property
    def dir(self) -> Path:
        return self.home / ".codex"

    def present(self) -> bool:
        return self.dir.is_dir() and _latest(self.dir, "state") is not None

    def _sources(self) -> list[tuple[str, Path]]:
        out = []
        for prefix in self.SPEC:
            p = _latest(self.dir, prefix)
            if p:
                out.append((prefix, p))
        return out

    def export(self, out_dir, tmp, record) -> int:
        n = 0
        for prefix, p in self._sources():
            s = sig(p)
            if record.get("exp:" + p.name) == s and (out_dir / p.name).exists():
                continue
            snapshot(p, out_dir / p.name, tmp)
            record["exp:" + p.name] = s
            n += 1
        n += self._export_history(out_dir, tmp, record)
        n += self._export_config(out_dir, record)
        return n

    # ---------- 按轮库：每一段一个小包 ----------
    # Codex 把每个会话按轮拆好存在 thread_history_N.sqlite 里，读会话内容时只认这里，
    # 不会自己从会话文件补建（实测：只并会话列表、不并这里，Codex 读出来是 0 轮）。
    # 一个会话可能拆成好几段文件（rollout-时间-会话号_段号.jsonl），每段在这个库里有自己的编号。
    # 整个库动辄几百 MB，不能每次都整份传，所以按段打包，只有某段长了才重打那一段。
    HIST_TABLES = ["thread_turns", "thread_items", "thread_realtime_items", "thread_history_projection_state"]

    def _history_db(self) -> Path | None:
        return _latest(self.dir, "thread_history")

    def _export_history(self, out_dir: Path, tmp: Path, record: dict) -> int:
        src = self._history_db()
        if not src:
            return 0
        hdir = out_dir / "history"
        hdir.mkdir(parents=True, exist_ok=True)
        con = open_live_ro(src)
        try:
            state = {h: (o, b) for h, o, b in con.execute(
                "select thread_id, next_rollout_ordinal, next_rollout_byte_offset from thread_history_projection_state")}
            hver = _schema_version(con)
            schema = {r[0]: r[1] for r in con.execute(
                "select name, sql from sqlite_master where type = 'table' and name in (%s)" % ",".join("?" * len(self.HIST_TABLES)),
                self.HIST_TABLES)}
        finally:
            con.close()
        n = 0
        tpl = out_dir / ("template-" + src.name)
        if record.get("exp:tpl") != [src.name, hver] or not tpl.exists():
            for old in out_dir.glob("template-*"):
                old.unlink()
            write_schema_template(src, tpl, tmp)
            record["exp:tpl"] = [src.name, hver]
            n += 1
        for h, (ordinal, offset) in state.items():
            key = f"exph:{h}"
            if record.get(key) == ordinal and (hdir / f"{h}.sqlite").exists():
                continue
            write_history_pack(src, h, hdir / f"{h}.sqlite", schema, self.HIST_TABLES, hver, tmp)
            record[key] = ordinal
            n += 1
        return n

    @staticmethod
    def rollout_index(codex_dir: Path) -> dict[str, Path]:
        """会话文件名 → 编号：rollout-时间-会话号.jsonl 归会话号；rollout-时间-会话号_段号.jsonl 归段号。"""
        idx: dict[str, Path] = {}
        for sub in ("sessions", "archived_sessions"):
            d = codex_dir / sub
            if not d.is_dir():
                continue
            for p in d.rglob("rollout-*"):
                m = ROLLOUT_RE.match(p.name)
                if m:
                    idx[m.group(2) or m.group(1)] = p
        return idx

    def _history_incoming(self, in_dir: Path, record: dict) -> list[Path]:
        hdir = in_dir / "history"
        if not hdir.is_dir():
            return []
        return [p for p in hdir.glob("*.sqlite") if record.get("imph:" + p.stem) != sig(p)]

    def _import_history(self, in_dir: Path, backups: Path, tmp: Path, record: dict, res: dict) -> None:
        packs = self._history_incoming(in_dir, record)
        if not packs:
            return
        local = self._history_db()
        if local is None:
            tpls = sorted(in_dir.glob("template-thread_history_*.sqlite"))
            if not tpls or not integrity_ok(tpls[-1]):
                res["notes"].append("本机 Codex 还没有会话内容库，对面的库结构模板也还没传到，稍后自动重试")
                return
            local = self.dir / tpls[-1].name.removeprefix("template-")
            create_from_template(tpls[-1], local)
            res["notes"].append(f"本机还没有 Codex 会话内容库，已按对面的结构新建 {local.name}")
        con = sqlite3.connect(_uri(local), uri=True, timeout=30)
        try:
            con.execute("pragma busy_timeout=30000")
            mine = {h: o for h, o in con.execute("select thread_id, next_rollout_ordinal from thread_history_projection_state")}
            lver = _schema_version(con)
            schema = {r[0]: r[1] for r in con.execute(
                "select name, sql from sqlite_master where type = 'table' and name in (%s)" % ",".join("?" * len(self.HIST_TABLES)),
                self.HIST_TABLES)}
        finally:
            con.close()
        idx = self.rollout_index(self.dir)
        waiting = added = updated = 0
        version_note = False
        for pack in packs:
            h = pack.stem
            try:
                pc = open_snapshot(pack)
                try:
                    meta = dict(pc.execute("select k, v from sb_meta"))
                finally:
                    pc.close()
            except sqlite3.Error:
                continue  # 还没传完整，下次再看
            if str(meta.get("hver")) != str(lver):
                version_note = True
                continue
            ordinal, offset = int(meta["ordinal"]), int(meta["offset"])
            if mine.get(h, -1) >= ordinal:
                record["imph:" + h] = sig(pack)  # 本机这段不比对面旧
                continue
            rf = idx.get(h)
            # 内容库里记着「读到会话文件第几个字节」，文件没传到这个长度就先不并，否则 Codex 会读到半截
            if rf is None or (rf.suffix == ".jsonl" and rf.stat().st_size < offset):
                waiting += 1
                continue
            if h in mine:
                write_history_pack(local, h, backups / "history" / f"{h}.sqlite", schema, self.HIST_TABLES, lver, tmp)
            replace_history(local, pack, h, self.HIST_TABLES)
            record["imph:" + h] = sig(pack)
            if h in mine:
                updated += 1
            else:
                added += 1
        res["history_added"] = res.get("history_added", 0) + added
        res["history_updated"] = res.get("history_updated", 0) + updated
        res["history_waiting"] = waiting
        if waiting:
            res["notes"].append(f"{waiting} 段会话内容在等会话文件传完，传完后自动并入")
        if version_note:
            res["notes"].append("两台电脑的 Codex 会话内容库版本不同，先把两边升到同一版本")

    # ---------- config.toml：按项补齐 ----------
    # 不能整份同步：里面有 Codex 安装目录的版本号路径、每次启动随机生成的管道名，
    # 桌面版启动时会改写它们，两台互传会互相覆盖。这里只补「对面有、本机没有」的
    # 服务商设置、默认服务商和项目信任，本机已有的一项都不改。
    # 默认服务商必须对得上：Codex 列会话时默认只列当前服务商名下的（实测）。
    def _export_config(self, out_dir: Path, record: dict) -> int:
        f = self.dir / "config.toml"
        if not f.exists():
            return 0
        s = sig(f)
        # 使旧版未过滤的导出缓存失效。
        if record.get("exp:config-filtered") == s and (out_dir / "config.json").exists():
            return 0
        try:
            cfg = tomllib.loads(f.read_text("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            return 0
        allowed = {"name", "base_url", "wire_api", "requires_openai_auth", "supports_websockets",
                   "supports_standalone_web_search", "env_key"}
        providers = {name: {k: v for k, v in body.items() if k in allowed and isinstance(v, (str, bool))}
                     for name, body in (cfg.get("model_providers") or {}).items() if isinstance(body, dict)}
        portable = {"model_provider": cfg.get("model_provider"),
                    "model_providers": providers,
                    "projects": cfg.get("projects") or {}}
        out_dir.mkdir(parents=True, exist_ok=True)
        t = out_dir / "config.json.tmp"
        t.write_text(json.dumps(portable, ensure_ascii=False, sort_keys=True), "utf-8")
        os.replace(t, out_dir / "config.json")
        record["exp:config-filtered"] = s
        return 1

    def _import_config(self, in_dir: Path, backups: Path, record: dict, rewrite, res: dict) -> None:
        src = in_dir / "config.json"
        if not src.exists() or record.get("imp:config") == sig(src):
            return
        try:
            theirs = json.loads(src.read_text("utf-8"))
        except ValueError:
            return
        f = self.dir / "config.toml"
        text = f.read_text("utf-8") if f.exists() else ""
        try:
            mine = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            res["notes"].append("本机的 Codex 配置文件格式有误，没有补齐服务商设置")
            return
        add_top, add_tables = [], []
        if theirs.get("model_provider") and "model_provider" not in mine:
            add_top.append(f"model_provider = {toml_value(theirs['model_provider'])}")
        my_prov = mine.get("model_providers") or {}
        for name, body in sorted((theirs.get("model_providers") or {}).items()):
            if name not in my_prov and isinstance(body, dict):
                add_tables.append(toml_table(["model_providers", name], body))
        my_proj = {os.path.normcase(k) for k in (mine.get("projects") or {})}
        for path, body in sorted((theirs.get("projects") or {}).items()):
            local_path = path
            # 配置里的项目路径是普通反斜杠写法（C:\Users\x\...），只用这一种改写
            for a, b in rewrite or []:
                if "\\\\" in a or "/" in a:
                    continue
                if local_path.lower() == a.lower() or local_path.lower().startswith(a.lower() + "\\"):
                    local_path = b + local_path[len(a):]
                    break
            if os.path.normcase(local_path) not in my_proj and isinstance(body, dict):
                add_tables.append(toml_table(["projects", local_path], body))
        if add_top or add_tables:
            if f.exists():
                (backups).mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, backups / "config.toml")
            new = ("\n".join(add_top) + "\n" if add_top else "") + text
            if add_tables:
                new = new.rstrip("\n") + "\n\n# 以下由 SyncBridge 从另一台电脑补齐\n" + "\n".join(add_tables)
            tomllib.loads(new)  # 写之前自己先解析一遍，保证没写坏
            t = f.with_name("config.toml.sbtmp")
            t.write_text(new, "utf-8")
            os.replace(t, f)
            res["config_added"] = len(add_top) + len(add_tables)
        record["imp:config"] = sig(src)

    def _incoming(self, in_dir: Path, record: dict) -> list[tuple[str, Path]]:
        out = []
        if not in_dir.is_dir():
            return out
        for prefix in self.SPEC:
            p = _latest(in_dir, prefix)
            if p and record.get("imp:" + p.name) != sig(p):
                out.append((prefix, p))
        return out

    def pending(self, in_dir, record) -> int:
        n = len(self._incoming(in_dir, record)) + len(self._history_incoming(in_dir, record))
        c = in_dir / "config.json"
        if c.exists() and record.get("imp:config") != sig(c):
            n += 1
        return n

    def import_(self, in_dir, backups, tmp, record, rewrite) -> dict:
        res = {"added": 0, "updated": 0, "notes": []}
        self._import_config(in_dir, backups, record, rewrite, res)
        for prefix, src in self._incoming(in_dir, record):
            local = self.dir / src.name
            if not local.exists():
                mine = _latest(self.dir, prefix)
                res["notes"].append(
                    f"两台电脑的 Codex 版本不一致（对面是 {src.name}，本机是 {mine.name if mine else '无'}），先把两边升到同一版本")
                continue
            if not integrity_ok(src):
                res["notes"].append(f"对面传来的 {src.name} 不完整，等下一份")
                continue
            a, b = open_snapshot(src), open_live_ro(local)
            try:
                va, vb = _schema_version(a), _schema_version(b)
            finally:
                a.close(); b.close()
            if va != vb:
                res["notes"].append(f"两台电脑的 Codex 数据格式版本不同（对面 {va}，本机 {vb}），先把两边升到同一版本")
                continue
            snapshot(local, backups / local.name, tmp)
            r = merge_tables(local, src, self.SPEC[prefix], rewrite, self.PATH_COLS)
            for t, v in r.items():
                res["added"] += v.get("added", 0)
                res["updated"] += v.get("updated", 0)
                if "skipped" in v:
                    res["notes"].append(f"{t}：{v['skipped']}")
            record["imp:" + src.name] = sig(src)
        self._import_history(in_dir, backups, tmp, record, res)
        return res


class AntigravityAdapter(Adapter):
    item_id = "app-agy"
    app = "antigravity"
    label = "Antigravity"
    processes = ["antigravity"]
    SUMMARIES = "conversation_summaries.db"

    @property
    def dir(self) -> Path:
        return self.home / ".gemini" / "antigravity"

    @property
    def conv(self) -> Path:
        return self.dir / "conversations"

    def present(self) -> bool:
        return self.conv.is_dir()

    @staticmethod
    def _steps(con: sqlite3.Connection) -> tuple[int, int]:
        try:
            r = con.execute("select coalesce(max(idx), -1), count(*) from steps").fetchone()
            return int(r[0]), int(r[1])
        except sqlite3.Error:
            return (-1, 0)

    def export(self, out_dir, tmp, record) -> int:
        n = 0
        for p in sorted(self.conv.glob("*.db")):
            s = sig(p)
            key = "exp:conv/" + p.name
            if record.get(key) == s and (out_dir / "conversations" / p.name).exists():
                continue
            snapshot(p, out_dir / "conversations" / p.name, tmp)
            record[key] = s
            n += 1
        sm = self.dir / self.SUMMARIES
        if sm.exists():
            s = sig(sm)
            if record.get("exp:" + sm.name) != s or not (out_dir / sm.name).exists():
                snapshot(sm, out_dir / sm.name, tmp)
                record["exp:" + sm.name] = s
                n += 1
        return n

    def _incoming(self, in_dir: Path, record: dict) -> list[Path]:
        d = in_dir / "conversations"
        if not d.is_dir():
            return []
        return [p for p in sorted(d.glob("*.db")) if record.get("imp:conv/" + p.name) != sig(p)]

    def pending(self, in_dir, record) -> int:
        n = len(self._incoming(in_dir, record))
        sm = in_dir / self.SUMMARIES
        if sm.exists() and record.get("imp:" + sm.name) != sig(sm):
            n += 1
        return n

    def import_(self, in_dir, backups, tmp, record, rewrite) -> dict:
        res = {"added": 0, "updated": 0, "notes": []}
        touched: list[str] = []
        self.conv.mkdir(parents=True, exist_ok=True)
        for src in self._incoming(in_dir, record):
            cid = src.stem
            local = self.conv / src.name
            if not integrity_ok(src):
                res["notes"].append(f"对面传来的对话 {cid[:8]} 不完整，等下一份")
                continue
            c = open_snapshot(src)
            try:
                theirs = self._steps(c)
            finally:
                c.close()
            if not local.exists():
                install_copy(src, local)
                res["added"] += 1
                touched.append(cid)
            else:
                c = open_live_ro(local)
                try:
                    mine = self._steps(c)
                finally:
                    c.close()
                if theirs > mine:
                    if Path(str(local) + "-wal").exists():
                        res["notes"].append(f"对话 {cid[:8]} 正在本机打开，对面较新的版本暂不替换")
                        continue  # 不记为已导入，下次再试
                    snapshot(local, backups / "conversations" / local.name, tmp)
                    install_copy(src, local)
                    res["updated"] += 1
                    touched.append(cid)
            record["imp:conv/" + src.name] = sig(src)

        sm_src = in_dir / self.SUMMARIES
        sm_local = self.dir / self.SUMMARIES
        if sm_src.exists() and sm_local.exists() and integrity_ok(sm_src):
            n = self._merge_summaries(sm_local, sm_src, touched, backups, tmp, res)
            res["summaries"] = n
            record["imp:" + sm_src.name] = sig(sm_src)
        elif sm_src.exists() and not sm_local.exists():
            res["notes"].append("本机还没有 Antigravity 的对话目录，先在这台电脑上打开一次 Antigravity")
        if rewrite:
            res["notes"].append("两台电脑的主目录不同：对话内容里记的文件路径无法改写，旧对话里的文件链接可能点不开")
        return res

    def _merge_summaries(self, local: Path, src: Path, touched: list[str], backups: Path, tmp: Path, res: dict) -> int:
        """对话目录（标题、预览、所属工作区）和搜索索引：
        刚从对面拿到的对话、以及本机目录里缺的对话，用对面的条目。"""
        con = sqlite3.connect(_uri(local), uri=True, timeout=20)
        n = 0
        try:
            con.execute("pragma busy_timeout=20000")
            con.execute("attach database ? as src", (_uri(src, immutable=1),))
            mine = {r[0] for r in con.execute("select conversation_id from main.conversation_summaries")}
            theirs = {r[0] for r in con.execute("select conversation_id from src.conversation_summaries")}
            have_file = {p.stem for p in self.conv.glob("*.db")}
            want = [c for c in theirs if (c in touched or c not in mine) and c in have_file]
            if not want:
                return 0
            con.execute("detach database src")
            con.close()
            snapshot(local, backups / local.name, tmp)
            con = sqlite3.connect(_uri(local), uri=True, timeout=20)
            con.execute("pragma busy_timeout=20000")
            con.execute("attach database ? as src", (_uri(src, immutable=1),))
            d = [c[1] for c in _cols(con, "main", "conversation_summaries")]
            s = {c[1] for c in _cols(con, "src", "conversation_summaries")}
            common = ", ".join(f'"{c}"' for c in d if c in s)
            fts_ok = False
            try:
                va = con.execute("select max(version) from main.search_schema_version").fetchone()[0]
                vb = con.execute("select max(version) from src.search_schema_version").fetchone()[0]
                fts_ok = va == vb and va is not None
            except sqlite3.Error:
                pass
            fts_cols = ""
            if fts_ok:
                fd = [c[1] for c in _cols(con, "main", "conversations_fts")]
                fs = {c[1] for c in _cols(con, "src", "conversations_fts")}
                fts_ok = bool(fd) and all(c in fs for c in fd)
                fts_cols = ", ".join(f'"{c}"' for c in fd)
            has_parents = bool(_cols(con, "main", "conversation_parents")) and bool(_cols(con, "src", "conversation_parents"))
            con.execute("begin immediate")
            for cid in want:
                con.execute("delete from main.conversation_summaries where conversation_id = ?", (cid,))
                con.execute(f"insert into main.conversation_summaries ({common}) "
                            f"select {common} from src.conversation_summaries where conversation_id = ?", (cid,))
                if fts_ok:
                    con.execute("delete from main.conversations_fts where conversation_id = ?", (cid,))
                    con.execute(f"insert into main.conversations_fts ({fts_cols}) "
                                f"select {fts_cols} from src.conversations_fts where conversation_id = ?", (cid,))
                if has_parents:
                    con.execute("insert or replace into main.conversation_parents (conversation_id, parent_id) "
                                "select conversation_id, parent_id from src.conversation_parents where conversation_id = ?", (cid,))
                n += 1
            con.commit()
            if not fts_ok:
                res["notes"].append("两边的搜索索引格式不同，新来的对话暂时搜不到（列表里能看到）")
        except Exception:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
        return n


ADAPTERS = [CodexAdapter, AntigravityAdapter]


# ---------- 调度 ----------
class DbSync:
    """每个软件一轮：先导出本机快照，再看对面有没有新快照要并。"""

    def __init__(self, home: Path, state: Path, meta: Path):
        self.home, self.state, self.meta = Path(home), Path(state), Path(meta)
        self.tmp = self.state / "tmp"
        self.rec_path = self.state / "dbsync.json"
        try:
            self.record = json.loads(self.rec_path.read_text("utf-8"))
        except Exception:
            self.record = {}
        self.adapters = [cls(self.home) for cls in ADAPTERS]
        self.status: dict[str, dict] = {}

    def _save(self):
        t = self.rec_path.with_suffix(".tmp")
        t.write_text(json.dumps(self.record), "utf-8")
        os.replace(t, self.rec_path)

    def _backup_dir(self, app: str) -> Path:
        root = self.state / "backups" / app
        root.mkdir(parents=True, exist_ok=True)
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
        for old in dirs[:-4]:  # 加上这一次，共留 5 份
            shutil.rmtree(old, ignore_errors=True)
        return root / time.strftime("%Y%m%d-%H%M%S")

    def tick(self, me: str, peer: str | None, enabled: set[str], safe_mode: bool,
             peer_home: str = "", force: set[str] | None = None) -> None:
        force = force or set()
        for ad in self.adapters:
            st = self.status.setdefault(ad.app, {"label": ad.label, "state": "off", "msg": "", "pending": 0, "last": 0})
            st["item"] = ad.item_id
            if ad.item_id not in enabled:
                st.update(state="off", msg="这一项没有开启同步", pending=0)
                continue
            rec = self.record.setdefault(ad.app, {})
            try:
                if not ad.present():
                    st.update(state="absent", msg=f"本机还没有 {ad.label} 的数据，先在这台电脑上打开一次 {ad.label}", pending=0)
                    continue
                ad.export(self.meta / me / "db" / ad.app, self.tmp, rec)
                self._save()
                if not peer:
                    st.update(state="idle", msg="还没有配对对面的电脑", pending=0)
                    continue
                in_dir = self.meta / peer / "db" / ad.app
                n = ad.pending(in_dir, rec)
                st["pending"] = n
                st["running"] = ad.is_running()
                if n == 0:
                    if st.get("state") not in ("merged",):
                        st.update(state="idle", msg="已是最新")
                    continue
                if safe_mode and st["running"] and ad.app not in force:
                    st.update(state="pending", msg=f"对面有 {n} 份新记录待合并；{ad.label} 正开着，关掉后自动合并")
                    continue
                rw = home_rewrites(peer_home, str(self.home))
                r = ad.import_(in_dir, self._backup_dir(ad.app), self.tmp, rec, rw)
                self._save()
                left = ad.pending(in_dir, rec)
                st.update(state="merged" if not r["notes"] else "note", pending=left, last=time.time(),
                          msg=f"并入 {r['added']} 条新记录、更新 {r['updated']} 条" + ("；" + "；".join(r["notes"]) if r["notes"] else ""),
                          result=r)
            except Exception as e:  # 任何一个软件出错都不能拖累别的
                st.update(state="error", msg=f"出错：{type(e).__name__}: {e}")
