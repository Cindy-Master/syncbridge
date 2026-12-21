"""本机原生会话互转。只传用户、助手的文本和简短动作，保留续聊分支。"""
from __future__ import annotations

import hashlib
import heapq
import json
import ntpath
import os
import re
import sqlite3
import threading
import time
import tomllib
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

from . import dbsync

BADGES = {"claude": "Claude", "codex": "Codex", "antigravity": "AGY"}
SNAPSHOT_LIMIT = 64 * 1024 * 1024
CLAUDE_SNAPSHOTS = ('"api-request', '"file-history', '"data-flow')
PREFIX = "\\\\?\\"
PLACEHOLDER = "（此轮在源工具中尚未生成回复）"
DATA_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError)


@dataclass
class Turn:
    user: str
    assistant: str
    ts: float


@dataclass
class CanonicalSession:
    source: str
    source_id: str
    cwd: str
    title: str
    created_at: float
    updated_at: float
    turns: list[Turn]
    origin_chain: list[str] = field(default_factory=list)
    # 存储层附带的来源凭据。未完成的续聊也需要保护。
    marker: dict = field(default_factory=dict)
    pending: bool = False
    # 一轮的 ts 只记首次提问，updated_at 也可能只是文件修改时间。
    last_message_at: float | None = None

    @property
    def key(self):
        return f"{self.source}:{self.source_id}"

    @property
    def clean_title(self):
        return re.sub(r"^(?:\[(?:(?:AGY|Claude|Codex|Antigravity)←?)+\]\s*)+", "", self.title).strip()

    @property
    def formatted_title(self):
        badge = "←".join(BADGES[x] for x in [self.source, *self.origin_chain])
        return f"[{badge}] {self.clean_title}"

    def fingerprint(self):
        # 回退到文件时间的会话不能因 touch 而重写，正文和标题变化才更新。
        content = [self.cwd, self.formatted_title, [(t.user, t.assistant) for t in self.turns]]
        return hashlib.sha256(_json(content).encode("utf-8")).hexdigest()


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _lines(path, *, claude=False):
    if path.is_file():
        with path.open(encoding="utf-8") as f:
            for line in f:
                if claude and len(line) > 8192 and any(tag in line for tag in CLAUDE_SNAPSHOTS):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row


def _atomic(path, data, check=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        if isinstance(data, bytearray):
            tmp.write_bytes(data)
        else:
            tmp.write_text(data, encoding="utf-8", newline="\n")
        if check:
            check()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ts(value, default):
    if isinstance(value, (float, int)):
        return value / 1000 if value > 1e11 else value
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return default


def _cwd(path):
    path = (path or "").removeprefix(PREFIX)
    if re.match(r"^[A-Za-z]:[\\/]", path) and not re.search(r'[\x00-\x1f<>:"|?*]', path[2:]):
        return ntpath.normpath(path[0].upper() + path[1:])
    if os.name != "nt" and path.startswith("/"):
        return os.path.normpath(path)
    return ""


def _workspace(uris):
    for uri in json.loads(uris or "[]"):
        if uri.startswith("file:///"):
            path = unquote(uri[7:])
            return _cwd(path[1:] if re.match("^/[a-zA-Z]:/", path) else path)
    return ""


def _uris(cwd):
    path = quote(cwd.replace("\\", "/"), safe="/:")
    if path.startswith("/"):
        return ("file://" + path,) * 2
    plain = "file:///" + path[0].lower() + path[1:]
    return plain, "file:///" + path[0].lower() + "%3A" + path[2:]


def _text(content):
    if isinstance(content, str):
        return content.strip()
    return "\n".join(b["text"] for b in content or [] if isinstance(b, dict)
                     and b.get("type", "text") in ("text", "input_text", "output_text")
                     and isinstance(b.get("text"), str)).strip()


def _tool(call):
    call = call.get("function") or call
    name = call.get("name") or call.get("tool_name") or call.get("type") or "tool"
    if name in ("update_focus", "update_steps", "update_running_summary"):
        return ""
    args = call.get("args") or call.get("input") or call.get("arguments") or call
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    detail = next((args[k] for k in ("file_path", "path", "Path", "TargetFile", "command", "cmd", "CommandLine")
                   if isinstance(args.get(k), str)), "")
    if not detail and isinstance(args.get("changes"), list):
        detail = ", ".join(c.get("path", "") for c in args["changes"] if isinstance(c, dict))
    return "> [工具动作: " + " ".join(f"{name} {detail}".split())[:160] + "]"


class _Dialogue:
    def __init__(self):
        self.turns = []
        self.questions = []
        self.answers = []
        self.ts = None
        self.last_message_at = None

    def add(self, user, text, ts):
        if not text:
            return
        self.last_message_at = ts
        if user:
            if self.answers:
                self._flush()
            if not self.questions:
                self.ts = ts
            self.questions.append(text)
        elif self.questions:
            self.answers.append(text)

    def _flush(self):
        self.turns.append(Turn("\n\n".join(self.questions), "\n\n".join(self.answers) or PLACEHOLDER, self.ts))
        self.questions.clear()
        self.answers.clear()

    def session(self, agent, sid, cwd, title, created, updated, marker):
        pending = bool(self.questions and not self.answers)
        if self.answers or (self.questions and not self.turns):
            self._flush()
        if self.turns and _cwd(cwd):
            return CanonicalSession(agent, sid, _cwd(cwd), (title or "").strip() or self.turns[0].user[:40],
                                    created, updated, self.turns, marker=marker, pending=pending,
                                    last_message_at=self.last_message_at)


# 只处理 trajectory 使用的无符号 varint 和 length-delimited 字段。
def _varint(n):
    if n < 0:
        raise ValueError("negative varint")
    buf = bytearray()
    while n >= 128:
        buf.append((n & 127) | 128)
        n >>= 7
    return bytes(buf) + bytes([n])


def _pb(fields):
    buf = bytearray()
    for key, value in fields.items():
        if isinstance(value, int):
            buf += _varint(key << 3) + _varint(value)
        else:
            if isinstance(value, dict):
                value = _pb(value)
            if isinstance(value, str):
                value = value.encode("utf-8")
            buf += _varint(key << 3 | 2) + _varint(len(value)) + value
    return bytes(buf)


def _decode(data):
    pos, result = 0, {}

    def number():
        nonlocal pos
        n = 0
        for shift in range(0, 70, 7):
            if pos >= len(data):
                break
            b = data[pos]
            pos += 1
            n |= (b & 127) << shift
            if b < 128:
                return n
        raise ValueError("invalid varint")

    while pos < len(data):
        key, wire = divmod(number(), 8)
        n = number()
        if wire == 0:
            result[key] = n
        elif wire == 2 and pos + n <= len(data):
            result[key] = data[pos:pos+n]
            pos += n
        else:
            raise ValueError("invalid protobuf field")
    return result


def _stamp(ts):
    return {1: int(ts), 2: int((ts - int(ts)) * 1e9)}


def _columns(db, table, schema="main"):
    return {r[1] for r in db.execute(f"PRAGMA {schema}.table_info({table})")}


def _insert(db, table, values, schema="main", key=None):
    cols = [k for k in values if k in _columns(db, table, schema)]
    sql = f"INSERT INTO {schema}.{table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    if key:
        sql += f" ON CONFLICT({key}) DO UPDATE SET " + ",".join(f"{k}=excluded.{k}" for k in cols if k != key)
    db.execute(sql, [values[k] for k in cols])


@contextmanager
def _transaction(path, other=None):
    with closing(sqlite3.connect(path, timeout=20)) as db:
        db.execute("PRAGMA busy_timeout=20000")
        db.execute("PRAGMA journal_mode=WAL")
        if other:
            db.execute("ATTACH DATABASE ? AS aux", (str(other),))
            db.execute("PRAGMA aux.journal_mode=WAL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def _slug(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


class _Reader:
    def __init__(self):
        self.errors = []

    def _load_one(self, *args):
        try:
            return self.load(*args)
        except DATA_ERRORS as exc:
            self.errors.append(f"跳过一条无法读取的会话 · {exc}")


class ClaudeReader(_Reader):
    def __init__(self, home, file_cache=None):
        super().__init__()
        self.root = home / ".claude/projects"
        self.file_cache = file_cache if file_cache is not None else {}

    def _files(self):
        for path in self.root.glob("*/*.jsonl"):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            yield path, (stat.st_mtime_ns, stat.st_size)

    def read(self, limit):
        recent = heapq.nlargest(limit, self._files(), key=lambda entry: entry[1][0])
        # 缓存只保留当前扫描窗口。写入前的续聊保护仍直接 load，读取最新内容。
        for key in self.file_cache.keys() - {str(path) for path, _ in recent}:
            del self.file_cache[key]
        for path, signature in recent:
            key = str(path)
            cached = self.file_cache.get(key)
            if cached and cached[0] == signature:
                yield cached[1]
                continue
            try:
                session = self.load(path)
            except DATA_ERRORS as exc:
                self.errors.append(f"跳过一条无法读取的会话 · {exc}")
                continue
            self.file_cache[key] = (signature, session)
            yield session

    def load(self, path):
        dialog, cwd, title, marker = _Dialogue(), "", "", {}
        created, updated = None, path.stat().st_mtime
        for row in _lines(path, claude=True):
            if row.get("isSidechain"):
                continue
            if row.get("syncbridge"):
                marker = row["syncbridge"]
            if row.get("entrypoint") == "syncbridge-xagent":
                marker.setdefault("native", True)
            cwd = cwd or row.get("cwd", "")
            kind = row.get("type")
            if kind in ("custom-title", "ai-title"):
                title = row.get("customTitle") or row.get("aiTitle") or title
            if kind not in ("user", "assistant"):
                continue
            stamp = _ts(row.get("timestamp"), updated)
            if created is None:
                created = stamp
            content = (row.get("message") or {}).get("content")
            if kind == "assistant" and isinstance(content, list):
                for b in content:
                    if isinstance(b, dict):
                        dialog.add(False, _tool(b) if b.get("type") == "tool_use" else _text([b]), stamp)
            else:
                dialog.add(kind == "user", _text(content), stamp)
        return dialog.session("claude", path.stem, cwd, title, created, updated, marker)


class ClaudeWriter(ClaudeReader):
    def write(self, s, tid, marker, guard):
        path = self.root / _slug(s.cwd) / (tid + ".jsonl")
        rows = [dict(type="mode", mode="normal"),
                dict(type="permission-mode", permissionMode="default")]
        parent = None
        for n, turn in enumerate(s.turns):
            for role in ("user", "assistant"):
                mid = _det(tid, n, role)
                row = dict(type=role, parentUuid=parent, isSidechain=False, uuid=mid, timestamp=_iso(turn.ts),
                           userType="external", entrypoint="syncbridge-xagent", cwd=s.cwd,
                           version="2.1.351", gitBranch="HEAD")
                if role == "user":
                    row.update(promptId=_det(tid, n, "prompt"), message=dict(role=role, content=turn.user))
                    if parent is None:
                        row["syncbridge"] = marker
                else:
                    row["message"] = dict(model="claude-sonnet-5-5", id="msg_" + _hex(tid, n, "msg", n=20),
                                          type="message", role=role, content=[dict(type="text", text=turn.assistant)],
                                          stop_reason="end_turn", stop_sequence=None,
                                          usage=dict(input_tokens=0, output_tokens=0))
                rows.append(row)
                parent = mid
        rows.extend([dict(type="custom-title", customTitle=s.formatted_title),
                     dict(type="ai-title", aiTitle=s.formatted_title),
                     dict(type="last-prompt", lastPrompt=s.turns[-1].user[:200], leafUuid=parent)])
        raw = "".join(_json(dict(row, sessionId=tid)) + "\n" for row in rows)

        def check():
            if path.exists():
                guard(self.load(path))

        _atomic(path, raw, check)
        # 同长度的回复也可能被改写，且下面会恢复源时间。
        self.file_cache.pop(str(path), None)
        os.utime(path, (s.updated_at, s.updated_at))


# 两台电脑会各自串联同一批（已互相同步的）源会话。编号与内容必须由源会话算出来、
# 逐字节一致：随机编号会让每台各生成一份，同步后每个会话都出现两份（实测 192 对里 0 对相同）。
# 内容一致的文件两边各自生成，同步引擎不会当成冲突（实测 0 份冲突副本；内容不同则会产生）。
_NS = uuid.UUID("5b6f0d3e-8a41-4c2e-9f17-3d2a6c9e8b10")


def _det(*parts):
    return str(uuid.uuid5(_NS, "\x1f".join(map(str, parts))))


def _hex(*parts, n=32):
    return hashlib.sha256("\x1f".join(map(str, parts)).encode("utf-8")).hexdigest()[:n]


def _uuid7(ts, *parts):
    """时间排序的 UUIDv7（Codex 要求）。后 76 位由 parts 算出，不再随机。"""
    bits = int(_hex(*parts, n=20), 16) & ((1 << 76) - 1)
    bits = (bits & ~(0b11 << 62)) | (0b10 << 62)  # RFC 4122 变体位
    return str(uuid.UUID(int=(int(ts * 1000) << 80) | (7 << 76) | bits))


def _rollout(path, dialog, created):
    marker = {}
    for row in _lines(path):
        p = row.get("payload") or {}
        if row.get("type") == "session_meta":
            if p.get("originator") == "SyncBridge":
                marker = p.get("syncbridge") or {"native": True}
            if not dialog:
                break
        if not dialog or row.get("type") != "response_item":
            continue
        role = p.get("role")
        ts = _ts(row.get("timestamp"), created)
        if role in ("user", "assistant"):
            text = _text(p.get("content"))
            if role == "user" and text.startswith(("<environment_context>", "<app-context>", "<permissions instructions>",
                                                   "# AGENTS.md instructions", "<turn_aborted>", "<skills_instructions>")):
                continue
            dialog.add(role == "user", text, ts)
        elif p.get("type") in ("function_call", "custom_tool_call"):
            dialog.add(False, _tool(p), ts)
    return marker


class CodexReader(_Reader):
    def __init__(self, home):
        super().__init__()
        self.root = home / ".codex"
        self.state = dbsync._latest(self.root, "state")
        self.history = dbsync._latest(self.root, "thread_history")

    def read(self, limit, tid=None):
        if not self.state:
            return
        with closing(dbsync.open_live_ro(self.state)) as db:
            db.row_factory = sqlite3.Row
            cols = _columns(db, "threads")
            where = "archived=0"
            if "attached_thread_parent_id" in cols:
                where += " AND coalesce(attached_thread_parent_id,'')=''"
            where += " AND source IN ('vscode','cli')"
            if tid:
                where, args = "id=?", (tid,)
            else:
                args = ()
            rows = db.execute(f"SELECT * FROM threads WHERE {where} ORDER BY updated_at DESC LIMIT ?",
                              (*args, limit)).fetchall()
        with closing(dbsync.open_live_ro(self.history) if self.history else sqlite3.connect(":memory:")) as hist:
            hist.row_factory = sqlite3.Row
            has_items = bool(_columns(hist, "thread_items"))
            for row in rows:
                yield self._load_one(dict(row), hist if has_items else None)

    def load(self, row, hist):
        sid = row["id"]
        created = (row.get("created_at_ms") or row["created_at"] * 1000) / 1000
        updated = (row.get("updated_at_ms") or row["updated_at"] * 1000) / 1000
        fallback_title = (row.get("title") or "").strip() or row.get("first_user_message") or "\n"
        title = (row.get("name") or "").strip() or fallback_title.splitlines()[0][:40]
        dialog = _Dialogue()
        if hist:
            for item in hist.execute("SELECT * FROM thread_items WHERE thread_id=? AND "
                                     "item_type IN ('userMessage','agentMessage','fileChange','commandExecution','') "
                                     "ORDER BY rollout_ordinal", (sid,)):
                data = json.loads(item["item_json"])
                kind = item["item_type"] or data.get("type")
                ts = (item["created_at_ms"] or created * 1000) / 1000
                if kind == "userMessage":
                    dialog.add(True, _text(data.get("content")), ts)
                elif kind == "agentMessage":
                    dialog.add(False, _text(data.get("text")), ts)
                elif kind in ("commandExecution", "fileChange"):
                    dialog.add(False, _tool(dict(data, type=kind)), ts)
        marker = {"native": True} if row.get("originator") == "SyncBridge" else {}
        path = Path(row["rollout_path"].removeprefix(PREFIX))
        if path.is_absolute() and path.resolve().is_relative_to(self.root.resolve()) and path.is_file():
            # 历史库可能尚未追上刚追加的 rollout。镜像额外检查末尾，防止覆盖刚发的问题。
            fallback = _Dialogue() if not dialog.questions or marker else None
            marker = _rollout(path, fallback, created) or marker
            if fallback and (not dialog.questions or len(fallback.turns) > len(dialog.turns)):
                dialog = fallback
        return dialog.session("codex", sid, row.get("cwd"), title, created, updated, marker)


def _codex_records(s, meta):
    raw = bytearray()
    turns, items = [], []
    ordinal = 0

    def emit(kind, payload):
        nonlocal ordinal
        raw.extend((_json(dict(timestamp=stamp, type=kind, payload=payload)) + "\n").encode("utf-8"))
        ordinal += 1

    stamp = _iso(s.created_at)
    emit("session_meta", meta)
    for n, t in enumerate(s.turns):
        stamp = _iso(t.ts)
        start, offset = ordinal, len(raw)
        turn_id = _uuid7(t.ts, meta["id"], n, "turn")
        uid = _uuid7(t.ts, meta["id"], n, "user")
        aid = "msg_" + _hex(meta["id"], n, "agent")
        ids = dict(turn_id=turn_id, root_turn_id=turn_id)
        emit("event_msg", dict(type="task_started", **ids))
        emit("event_msg", dict(type="user_message", message=t.user))
        emit("response_item", dict(type="message", id=uid, role="user", content=[dict(type="input_text", text=t.user)]))
        emit("response_item", dict(type="message", id=aid, role="assistant", content=[dict(type="output_text", text=t.assistant)]))
        emit("event_msg", dict(type="agent_message", message=t.assistant))
        emit("event_msg", dict(type="task_complete", last_agent_message=t.assistant, **ids))
        turns.append(dict(thread_id=meta["id"], **ids, rollout_ordinal=start, status="completed",
                          started_at=int(t.ts), completed_at=int(t.ts), duration_ms=0,
                          first_user_item_id=uid, final_agent_item_id=aid, rollout_byte_offset=offset,
                          rollout_end_ordinal=ordinal-1, rollout_end_byte_offset=len(raw)))
        user = dict(type="userMessage", id=uid, clientId=uid, content=[dict(type="text", text=t.user, text_elements=[])])
        agent = dict(type="agentMessage", id=aid, text=t.assistant, phase="final_answer",
                     memoryCitation=None, delivery=None, questions=None)
        ms = int(t.ts * 1000)
        for i, item in enumerate((user, agent), start+2):
            items.append(dict(thread_id=meta["id"], turn_id=turn_id, item_id=item["id"], rollout_ordinal=i,
                              created_at_ms=ms, item_json=_json(item), item_type=item["type"],
                              updated_at_ordinal=i, started_at_ms=ms, completed_at_ms=ms))
    return raw, turns, items, ordinal


def _backup_once(path, backups, *, max_bytes=None):
    dst = backups / path.name
    if not dst.exists() and (max_bytes is None or path.stat().st_size < max_bytes):
        dbsync.snapshot(path, dst, backups)


class CodexWriter(CodexReader):
    def __init__(self, home, state):
        super().__init__(home)
        self.backups = state / "backups/xagent-codex"

    def write(self, s, tid, marker, guard):
        _backup_once(self.state, self.backups)
        if self.history:
            _backup_once(self.history, self.backups, max_bytes=SNAPSHOT_LIMIT)
        try:
            cfg = tomllib.loads((self.root / "config.toml").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        date = datetime.fromtimestamp(s.created_at, timezone.utc)
        rp = self.root / "sessions" / date.strftime("%Y/%m/%d") / f"rollout-{date:%Y-%m-%dT%H-%M-%S}-{tid}.jsonl"
        with _transaction(self.state, self.history) as db:
            cols = _columns(db, "threads")
            provider = cfg.get("model_provider")
            if not provider and "model_provider" in cols:
                latest = db.execute("SELECT model_provider FROM threads WHERE model_provider IS NOT NULL "
                                    "AND model_provider != '' ORDER BY updated_at DESC LIMIT 1").fetchone()
                if latest:
                    provider = latest[0]
            provider = provider or "chatgpt_http"
            uid = aid = None
            if {"creator_user_id", "creator_account_id"} <= cols:
                account = db.execute("SELECT creator_user_id,creator_account_id FROM threads "
                                     "WHERE creator_user_id IS NOT NULL AND creator_user_id!='' "
                                     "ORDER BY updated_at DESC LIMIT 1").fetchone()
                if account:
                    uid, aid = account
            existing = db.execute("SELECT rollout_path FROM threads WHERE id=?", (tid,)).fetchone()
            if existing:
                guard(next(self.read(1, tid), None))
                rp = Path(existing[0].removeprefix(PREFIX))
                if not rp.resolve().is_relative_to((self.root / "sessions").resolve()) or not rp.name.endswith(tid + ".jsonl"):
                    raise ValueError("会话文件路径不匹配")
            meta = dict(id=tid, session_id=tid, timestamp=_iso(s.created_at), cwd=s.cwd, originator="SyncBridge",
                        cli_version="0.178.0", source="vscode", model_provider=provider, account_scoped=bool(uid),
                        creator_user_id=uid, creator_account_id=aid, syncbridge=marker)
            raw, turns, items, ordinal = _codex_records(s, meta)
            ms, preview = int(s.updated_at * 1000), s.turns[0].user[:200]
            _insert(db, "threads", dict(
                id=tid, rollout_path=PREFIX + str(rp), created_at=int(s.created_at), updated_at=int(s.updated_at),
                source="vscode", model_provider=provider, cwd=PREFIX + s.cwd, title=s.formatted_title,
                sandbox_policy='{"type":"workspace-write"}', approval_mode="never", tokens_used=0, has_user_event=1,
                archived=0, cli_version="0.178.0", first_user_message=preview, memory_mode="enabled",
                model=cfg.get("model") or "gpt-6.3-astra", reasoning_effort="high",
                created_at_ms=int(s.created_at * 1000), updated_at_ms=ms, thread_source="user", preview=preview,
                recency_at=int(s.updated_at), recency_at_ms=ms, history_mode="paginated", name=s.formatted_title,
                is_pinned=0, originator="SyncBridge", creator_user_id=uid, creator_account_id=aid), key="id")
            if self.history:
                for table in ("thread_items", "thread_turns", "thread_history_projection_state"):
                    db.execute(f"DELETE FROM aux.{table} WHERE thread_id=?", (tid,))
                for row in turns:
                    _insert(db, "thread_turns", row, "aux")
                for row in items:
                    _insert(db, "thread_items", row, "aux")
                _insert(db, "thread_history_projection_state", dict(thread_id=tid,
                        next_rollout_byte_offset=len(raw), next_rollout_ordinal=ordinal), "aux")
            _atomic(rp, raw)


def _transcript(root, sid):
    return root / "brain" / sid / ".system_generated/logs/transcript.jsonl"


def _read_steps(path, created):
    dialog = _Dialogue()
    with closing(dbsync.open_live_ro(path)) as db:
        for kind, payload in db.execute("SELECT step_type,step_payload FROM steps WHERE step_type IN (14,15) ORDER BY idx"):
            fields = _decode(payload)
            clock = _decode(_decode(fields.get(5, b"")).get(1, b""))
            ts = clock.get(1, created) + clock.get(2, 0) / 1e9
            user = kind == 14
            body = _decode(fields.get(19 if user else 20, b""))
            text = body.get(2) if user else body.get(8) or body.get(1)
            if text:
                dialog.add(user, text.decode("utf-8"), ts)
    return dialog


class AntigravityReader(_Reader):
    def __init__(self, home):
        super().__init__()
        self.root = home / ".gemini/antigravity"
        self.state = self.root / "conversation_summaries.db"

    def read(self, limit):
        if self.state.is_file():
            with closing(dbsync.open_live_ro(self.state)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("SELECT * FROM conversation_summaries WHERE coalesce(parent_conversation_id,'')='' "
                                  "AND coalesce(nesting_depth,0)=0 ORDER BY last_modified_time DESC LIMIT ?", (limit,)).fetchall()
            for row in rows:
                yield self._load_one(dict(row))

    def load(self, row):
        sid = row["conversation_id"]
        cwd = _workspace(row["workspace_uris"])
        if not cwd or not re.fullmatch(r"[\w-]+", sid):
            return
        updated = _ts(row["last_modified_time"], 0)
        created = updated
        dialog = _Dialogue()
        marker = {"native": True} if row.get("source") == "syncbridge" else {}
        annotation = self.root / "annotations" / (sid + ".pbtxt")
        if not marker and annotation.is_file():
            text = annotation.read_text(encoding="utf-8")
            if re.search(r'title:\s*"\[(?:AGY|Claude|Codex)(?:←(?:AGY|Claude|Codex))*\] ', text):
                marker = {"native": True}
        log = _transcript(self.root, sid)
        for data in _lines(log):
            marker = data.get("syncbridge") or marker
            kind, source = data.get("type"), data.get("source")
            ts = _ts(data.get("created_at") or data.get("timestamp"), updated)
            if kind == "USER_INPUT" or (not kind and source == "USER_EXPLICIT"):
                text = _text(data.get("content"))
                request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
                dialog.add(True, request[1].strip() if request else text, ts)
            elif kind == "PLANNER_RESPONSE":
                dialog.add(False, _text(data.get("content") or data.get("response")), ts)
                for call in data.get("tool_calls") or []:
                    dialog.add(False, _tool(call), ts)
        path = self.root / "conversations" / (sid + ".db")
        if path.is_file() and (not dialog.questions or (marker and row["step_count"] > 2 * (len(dialog.turns)+1))):
            other = _read_steps(path, created)
            if not dialog.questions or len(other.turns) > len(dialog.turns):
                dialog = other
        if dialog.turns or dialog.questions:
            created = dialog.turns[0].ts if dialog.turns else dialog.ts
        return dialog.session("antigravity", sid, cwd, row["title"], created, updated or created, marker)


_TRAJECTORY = """
CREATE TABLE IF NOT EXISTS aux.trajectory_meta (trajectory_id text PRIMARY KEY,cascade_id text,trajectory_type integer,source integer);
CREATE TABLE IF NOT EXISTS aux.trajectory_metadata_blob (id text DEFAULT 'main' PRIMARY KEY,data blob);
CREATE TABLE IF NOT EXISTS aux.steps (idx integer PRIMARY KEY,step_type integer NOT NULL DEFAULT 0,
    status integer NOT NULL DEFAULT 0,has_subtrajectory numeric NOT NULL DEFAULT false,metadata blob,
    error_details blob,permissions blob,task_details blob,render_info blob,step_payload blob,step_format integer NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS aux.gen_metadata (idx integer PRIMARY KEY,data blob,size integer NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS aux.executor_metadata (idx integer PRIMARY KEY,data blob);
CREATE TABLE IF NOT EXISTS aux.parent_references (idx integer PRIMARY KEY,data blob);
CREATE TABLE IF NOT EXISTS aux.battle_mode_infos (idx integer PRIMARY KEY,data blob);
"""


def _step(i, turn, trajectory, tid):
    ts = _stamp(turn.ts)
    ref = {1: trajectory, 4: tid}
    if i % 2 == 0:
        kind = 14
        meta = {1: ts, 3: 4, 20: ref}
        body = {2: turn.user, 3: {1: turn.user}, 19: _det(tid, i, "user")}
    else:
        kind = 15
        ref[2] = 1
        meta = {1: ts, 3: 2, 6: ts, 7: ts, 8: ts, 20: ref}
        mid = _det(tid, i, "msg")
        body = {1: turn.assistant, 6: mid, 8: turn.assistant, 12: 2, 15: mid}
    return i, kind, 3, _pb(meta), _pb({1: kind, 4: 3, 5: meta, kind+5: body}), 0


def _fts(db, s, tid, project):
    if not _columns(db, "conversations_fts"):
        return
    db.execute("DELETE FROM conversations_fts WHERE conversation_id=?", (tid,))
    base = dict(conversation_id=tid, chunk_index=-1, chunk_first_step=0, chunk_last_step=0,
                last_modified_time=int(s.updated_at * 1e9), step_count=len(s.turns)*2,
                last_step_created_at=int(s.turns[-1].ts * 1e9), archived=0, user_step_byte_offsets="",
                agent_step_byte_offsets="", title=s.formatted_title, workspace=s.cwd, project=project,
                user_body="", agent_body="")
    _insert(db, "conversations_fts", base)
    base.update(chunk_index=0, chunk_last_step=len(s.turns)*2-1, last_modified_time=0, step_count=0,
                last_step_created_at=0, title="", workspace="", project="")
    for parity, role in enumerate(("user", "agent")):
        offset, offsets, body = 0, [], []
        for i, turn in enumerate(s.turns):
            text = turn.assistant if parity else turn.user
            offsets.append([2*i+parity, offset])
            body.append(text)
            offset += len(text.encode("utf-8")) + 1
        base[role + "_body"] = "\n".join(body)
        base[role + "_step_byte_offsets"] = _json(offsets).encode("utf-8")
    _insert(db, "conversations_fts", base)


class AntigravityWriter(AntigravityReader):
    def __init__(self, home, state):
        super().__init__(home)
        self.backups = state / "backups/xagent-antigravity"

    def project(self, db, cwd):
        for path in (self.root.parent / "config/projects").glob("*.json"):
            try:
                cfg = json.loads(path.read_text(encoding="utf-8"))
                resources = [cfg, *cfg.get("projectResources", {}).get("resources", [])]
                if any(_workspace(_json([r.get("folderUri", "")])).lower() == cwd.lower() for r in resources):
                    return cfg.get("projectId") or cfg.get("id") or path.stem
            except DATA_ERRORS:
                continue
        for uris, project in db.execute("SELECT workspace_uris,project_id FROM conversation_summaries WHERE project_id!=''"):
            try:
                if _workspace(uris).lower() == cwd.lower():
                    return project
            except DATA_ERRORS:
                continue
        return ""

    def write(self, s, tid, marker, guard):
        _backup_once(self.state, self.backups, max_bytes=SNAPSHOT_LIMIT)
        path = self.root / "conversations" / (tid + ".db")
        path.parent.mkdir(parents=True, exist_ok=True)
        plain, encoded = _uris(s.cwd)
        title, count = s.formatted_title, len(s.turns)*2
        created, updated = _stamp(s.created_at), _stamp(s.updated_at)
        workspace = {1: plain, 3: ""}
        modified = _iso(s.updated_at)
        with _transaction(self.state, path) as db:
            db.row_factory = sqlite3.Row
            existing = db.execute("SELECT * FROM conversation_summaries WHERE conversation_id=?", (tid,)).fetchone()
            if existing:
                guard(self.load(dict(existing)))
                # 在摘要尚未刷新时，真实 steps 也可能已有新输入。
                if _columns(db, "steps", "aux"):
                    user_count = db.execute("SELECT count(*) FROM aux.steps WHERE step_type=14").fetchone()[0]
                    if user_count > existing["step_count"] // 2:
                        raise _Protected
            project = self.project(db, s.cwd)
            for statement in _TRAJECTORY.strip().rstrip(";").split(";"):
                db.execute(statement)
            previous = db.execute("SELECT trajectory_id FROM aux.trajectory_meta").fetchone()
            trajectory = previous[0] if previous else _det(tid, "trajectory")
            blob = _pb({1: workspace, 2: created, 6: tid, 7: encoded, 18: project, 25: 1})
            db.execute("INSERT OR REPLACE INTO aux.trajectory_meta VALUES (?,?,4,1)", (trajectory, tid))
            db.execute("INSERT OR REPLACE INTO aux.trajectory_metadata_blob VALUES ('main',?)", (blob,))
            db.execute("DELETE FROM aux.steps")
            db.executemany("INSERT INTO aux.steps(idx,step_type,status,metadata,step_payload,step_format) VALUES (?,?,?,?,?,?)",
                           (_step(i, s.turns[i//2], trajectory, tid) for i in range(count)))
            summary = _pb({1: title, 2: count, 3: updated, 4: trajectory, 5: 1, 7: created, 9: workspace,
                           10: updated, 15: {1: title, 7: updated}, 16: 0, 17: blob, 22: 4, 28: 4})
            _insert(db, "conversation_summaries", dict(
                conversation_id=tid, title=title, preview=s.turns[0].user[:120], step_count=count,
                last_modified_time=modified, workspace_uris=_json([encoded]), status="CASCADE_RUN_STATUS_IDLE",
                source="syncbridge", project_id=project, nesting_depth=0, not_fully_idle=0, killed=0,
                last_user_input_time=modified, last_user_input_step_index=count-2, app_data_dir="antigravity",
                raw_summary=summary), key="conversation_id")
            _fts(db, s, tid, project)
            rows = []
            for t in s.turns:
                ts = _iso(t.ts)
                rows.append(dict(type="USER_INPUT", source="USER_EXPLICIT", content=t.user, created_at=ts, timestamp=ts))
                rows.append(dict(type="PLANNER_RESPONSE", source="MODEL", content=t.assistant, created_at=ts, timestamp=ts))
            rows[0]["syncbridge"] = marker
            _atomic(_transcript(self.root, tid), "".join(_json(r) + "\n" for r in rows))
            _atomic(self.root / "annotations" / (tid + ".pbtxt"),
                    f'title:{_json(title)} last_user_view_time:{{seconds:{int(s.updated_at)} nanos:0}}\n')


class _Protected(Exception):
    """目标已续聊，或不再是可确认归属的镜像。"""


@contextmanager
def _exclusive(path):
    # CLI 与后台可能同时启动。操作系统在进程退出时释放锁。
    with path.open("a+b") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


class XAgentBridge:
    def __init__(self, home: Path, state: Path, *, require_existing_cwd=False, max_per_source=50):
        self.home, self.state = Path(home).absolute(), Path(state).absolute()
        self.path = self.state / "xagent.json"
        self.require_existing_cwd = require_existing_cwd
        self.max_per_source = max_per_source
        self._file_cache: dict[str, tuple[tuple, CanonicalSession | None]] = {}
        self.lock = threading.Lock()
        self.status = self._index().get("status") or dict(
            last_sync=None, session_count=0, project_count=0, discovered_projects=0, projects=[], pending={}, errors=[])

    def _index(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    def sync(self, force=False, safe_mode=True, max_per_source=None):
        self.state.mkdir(parents=True, exist_ok=True)
        with self.lock, _exclusive(self.state / "xagent.lock"):
            return self._sync(force, safe_mode, max_per_source or self.max_per_source)

    def _sync(self, force, safe_mode, limit):
        index = self._index()
        links = index.setdefault("links", {})
        targets = index.setdefault("targets", {})
        writers = {"claude": ClaudeWriter(self.home, self._file_cache), "codex": CodexWriter(self.home, self.state),
                   "antigravity": AntigravityWriter(self.home, self.state)}
        if not writers["codex"].state:
            del writers["codex"]
        if not writers["antigravity"].state.is_file():
            del writers["antigravity"]
        busy = set()
        if safe_mode and not force:
            for adapter in (dbsync.CodexAdapter(self.home), dbsync.AntigravityAdapter(self.home)):
                if adapter.app in writers and adapter.is_running():
                    busy.add(adapter.app)
        errors, sources, pending = [], [], {}
        # 先把三个来源都读完，再写任何一个目标，避免顺序影响分叉判断。
        for agent, reader in writers.items():
            try:
                for s in reader.read(limit):
                    if not s or (self.require_existing_cwd and not Path(s.cwd).is_dir()):
                        continue
                    rec = targets.get(s.key)
                    if not rec and s.marker:
                        m = s.marker
                        if not all(k in m for k in ("from_source", "from_id", "bridged_turns", "origin_chain", "source_fp")):
                            continue
                        # 只有程序生成的 UUID 才可用作写入路径。
                        if str(uuid.UUID(s.source_id)) != s.source_id or m["from_source"] not in BADGES:
                            continue
                        rec = targets[s.key] = m.copy()
                        key = f"{m['from_source']}:{m['from_id']}->{agent}"
                        links.setdefault(key, dict(target_id=s.source_id, source_fp=m["source_fp"],
                                                   bridged_turns=m["bridged_turns"], updated_at=s.updated_at))
                    if rec:
                        if len(s.turns) <= rec["bridged_turns"]:
                            if s.pending:
                                rec["locked"] = True
                            continue
                        rec["locked"] = True
                        s = replace(s, origin_chain=rec["origin_chain"])
                    sources.append(s)
                errors.extend(f"{BADGES[agent]} · {msg}" for msg in reader.errors)
            except DATA_ERRORS as e:
                errors.append(f"{BADGES[agent]} 读取失败 · {e}")

        created = updated = 0
        projects = {}
        for s in sorted(sources, key=lambda x: x.updated_at, reverse=True):
            fp = s.fingerprint()
            project = projects.setdefault(s.cwd.casefold(), dict(cwd=s.cwd, sessions=[], counts=dict.fromkeys(BADGES, 0)))
            synced = []
            for target, writer in writers.items():
                if target == s.source:
                    continue
                key = f"{s.key}->{target}"
                link = links.get(key)
                tid = link["target_id"] if link else (_uuid7(s.created_at, key) if target == "codex" else _det(key))
                target_key = f"{target}:{tid}"
                old = targets.get(target_key, {})
                if old.get("locked"):
                    continue
                if link and link["source_fp"] == fp:
                    synced.append(target)
                    continue
                if target in busy:
                    pending[target] = pending.get(target, 0) + 1
                    continue
                marker = dict(from_source=s.source, from_id=s.source_id, bridged_turns=len(s.turns),
                              origin_chain=[s.source, *s.origin_chain], source_fp=fp)

                def guard(current):
                    # 再次检查实际目标，即使它不在本轮最近 50 条中。
                    if (not current or not current.marker or current.pending or not link
                            or len(current.turns) > link["bridged_turns"]):
                        raise _Protected

                try:
                    if str(uuid.UUID(tid)) != tid:
                        raise ValueError("目标会话 ID 无效")
                    writer.write(s, tid, marker, guard)
                except _Protected:
                    old["locked"] = True
                    continue
                except DATA_ERRORS as e:
                    errors.append(f"{BADGES[s.source]} → {BADGES[target]} 写入失败 · {e}")
                    continue
                targets[target_key] = marker
                links[key] = dict(target_id=tid, source_fp=fp, bridged_turns=len(s.turns), updated_at=s.updated_at)
                created += int(not link)
                updated += int(bool(link))
                synced.append(target)
            if synced:
                project["sessions"].append(dict(title=s.clean_title, source=s.source, targets=synced))
                for target in synced:
                    project["counts"][target] += 1
        covered = [p for p in projects.values() if p["sessions"]]
        status = dict(last_sync=time.time(), created=created, updated=updated, projects=covered,
                      project_count=len(covered), discovered_projects=len(projects),
                      session_count=sum(len(p["sessions"]) for p in covered), pending=pending, errors=errors)
        index["status"] = status
        _atomic(self.path, _json(index))
        self.status = status
        return status

