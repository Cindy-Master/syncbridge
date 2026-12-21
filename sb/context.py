"""项目上下文互通：在某个项目里打开任一 AI 工具时，开场自动附上另外两家在同一项目里的上下文。

三家都有「会话开场钩子」，钩子跑一个命令，命令的输出进入模型的上下文（均已实测）：
  Claude Code  ~/.claude/settings.json 的 SessionStart。每条输出上限 10,000 字符，超出会被
               存成文件、只留预览；多条钩子各自计数且都会送达，所以按预算拆成几条「分片」。
  Codex        ~/.codex/hooks.json 的 SessionStart。设 additionalContextLimit=0 时整段送达
               （实测 12,018 字符完整写入会话）。新加的钩子要用户在 Codex 里确认信任一次。
  Antigravity  ~/.gemini/config/plugins/syncbridge-context/ 插件里的 SessionStart 钩子，
               返回 injectSteps 里的系统消息，在新对话开场注入一次。

附上的内容：会话目录（全部）、项目规则文件、从最新会话起的正文（到预算为止）。
放不下的写进本机文件，资料里写明位置。串联功能生成的副本跳过，免得同一段对话出现两次。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import traceback
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import dbsync
from . import xagent as xa

TOOLS = ("claude", "codex", "antigravity")
NAMES = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
DEFAULT_BUDGET = 60_000          # 每次开场附上的正文预算（字符）
CLAUDE_PART = 9_000              # Claude 每条钩子输出 ≤ 10,000 字符，留余量
MAX_MESSAGE = 6_000              # 单条消息在开场资料里最多带多少字，全文在文件里
MAX_RULE = 4_000                 # 单个规则文件最多带多少字
PER_TOOL = 30                    # 每个工具最多看本项目最近多少个会话
CACHE_TTL = 60                   # 同一项目一分钟内重复开场，直接用上次整理的结果
MARK = "syncbridge-context"      # 写进各家配置里的标记，卸载时只删带这个标记的
RULE_FILES = {                   # 项目根目录里的规则文件 → 哪些工具自己会读它
    "CLAUDE.md": ("claude",), "AGENTS.md": ("codex", "antigravity"), "GEMINI.md": ("antigravity",),
}


# ---------- 项目归属 ----------
def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p)).rstrip("\\/") if p else ""


def _too_broad(p: str, home: Path) -> bool:
    """主目录、桌面、文档、盘符根这种「装着很多项目」的目录，不能拿来往上匹配。"""
    n = _norm(p)
    broad = {_norm(str(home)), _norm(str(home / "Desktop")), _norm(str(home / "Documents")),
             _norm(str(home / "Downloads"))}
    return n in broad or len(Path(n).parts) <= 1


def relation(session_cwd: str, cwd: str, home: Path) -> int:
    """2 = 同一目录；1 = 一个在另一个里面；0 = 不相干。"""
    a, b = _norm(session_cwd), _norm(cwd)
    if not a or not b:
        return 0
    if a == b:
        return 2
    if a.startswith(b + os.sep) and not _too_broad(b, home):
        return 1   # 会话在当前目录的子目录里
    if b.startswith(a + os.sep) and not _too_broad(a, home):
        return 1   # 会话在当前目录的上级（例如 Antigravity 的工作区是上级目录）
    return 0


# ---------- 读三家的会话 ----------
def _drop_mirror(s):
    """串联生成的副本：原样的跳过（原件已经从源头读到）；用户在副本上续聊过的，只留续聊的部分。"""
    m = s.marker or {}
    if not m:
        return s
    n = m.get("bridged_turns")
    if isinstance(n, int) and len(s.turns) > n:
        origin = "←".join(NAMES.get(x, x) for x in m.get("origin_chain") or [])
        return replace(s, turns=s.turns[n:], title=f"{s.clean_title}（接着 {origin} 的对话续聊）")
    return None


class _Cache:
    """Claude 的会话文件动辄上百 MB，按（修改时间、大小）缓存解析结果。"""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.dirty = False

    def get(self, key, sig):
        v = self.data.get(key)
        if v and v[0] == sig:
            return _from_json(v[1])
        return False

    def put(self, key, sig, s):
        self.data[key] = [sig, _to_json(s)]
        self.dirty = True

    def save(self):
        if not self.dirty:
            return
        self.data = {k: v for k, v in self.data.items() if Path(k).exists()}  # 只清掉已删除的文件
        self.path.parent.mkdir(parents=True, exist_ok=True)
        t = self.path.with_name(self.path.name + ".tmp")
        t.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
        os.replace(t, self.path)


def _to_json(s):
    if s is None:
        return None
    return dict(source=s.source, source_id=s.source_id, cwd=s.cwd, title=s.title, created_at=s.created_at,
                updated_at=s.updated_at, turns=[[t.user, t.assistant, t.ts] for t in s.turns],
                marker=s.marker, pending=s.pending, last_message_at=s.last_message_at)


def _from_json(d):
    if d is None:
        return None
    return xa.CanonicalSession(d["source"], d["source_id"], d["cwd"], d["title"], d["created_at"], d["updated_at"],
                               [xa.Turn(*t) for t in d["turns"]], marker=d.get("marker") or {}, pending=d.get("pending", False),
                               last_message_at=d.get("last_message_at"))


def claude_sessions(home: Path, cwd: str, cache: _Cache, errors: list):
    root = home / ".claude" / "projects"
    if not root.is_dir():
        return []
    slug = xa._slug(cwd).lower()
    files = []
    for d in root.iterdir():
        name = d.name.lower()
        # 目录名是路径里每个非字母数字字符换成 - 的结果：同目录相等，子目录以它开头，上级被它开头
        if d.is_dir() and (name == slug or name.startswith(slug + "-") or slug.startswith(name + "-")):
            files += [p for p in d.glob("*.jsonl")]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files[:PER_TOOL * 2]:
        st = p.stat()
        # 第 2 版缓存保留末条消息时间，旧缓存须从原文件重新读取一次。
        sig, key = [2, st.st_mtime_ns, st.st_size], str(p)
        s = cache.get(key, sig)
        if s is False:
            try:
                s = xa.ClaudeReader(home).load(p)
            except xa.DATA_ERRORS as e:
                errors.append(f"Claude 会话 {p.name} 读不了：{e}")
                s = None
            cache.put(key, sig, s)
        if s and relation(s.cwd, cwd, home):
            out.append(s)
    cache.save()
    return out[:PER_TOOL]


def codex_sessions(home: Path, cwd: str, errors: list):
    r = xa.CodexReader(home)
    if not r.state:
        return []
    with closing(dbsync.open_live_ro(r.state)) as db:
        db.row_factory = sqlite3.Row
        cols = xa._columns(db, "threads")
        where = "archived=0 AND source IN ('vscode','cli')"
        if "attached_thread_parent_id" in cols:
            where += " AND coalesce(attached_thread_parent_id,'')=''"
        rows = [dict(x) for x in db.execute(f"SELECT * FROM threads WHERE {where} ORDER BY updated_at DESC LIMIT 2000")]
    rows = [x for x in rows if relation(xa._cwd(x.get("cwd")), cwd, home)][:PER_TOOL]
    out = []
    with closing(dbsync.open_live_ro(r.history) if r.history else sqlite3.connect(":memory:")) as hist:
        hist.row_factory = sqlite3.Row
        has_items = bool(xa._columns(hist, "thread_items"))
        for row in rows:
            s = r._load_one(row, hist if has_items else None)
            if s:
                out.append(s)
    errors.extend(f"Codex · {m}" for m in r.errors)
    return out


def antigravity_sessions(home: Path, cwd: str, errors: list):
    r = xa.AntigravityReader(home)
    if not r.state.is_file():
        return []
    with closing(dbsync.open_live_ro(r.state)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(x) for x in db.execute(
            "SELECT * FROM conversation_summaries WHERE coalesce(parent_conversation_id,'')='' "
            "AND coalesce(nesting_depth,0)=0 ORDER BY last_modified_time DESC LIMIT 2000")]
    out = []
    for row in rows:
        try:
            ws = xa._workspace(row.get("workspace_uris"))
        except xa.DATA_ERRORS:
            continue
        if not relation(ws, cwd, home):
            continue
        s = r._load_one(row)
        if s:
            out.append(s)
        if len(out) >= PER_TOOL:
            break
    errors.extend(f"Antigravity · {m}" for m in r.errors)
    return out


def _artifacts(home: Path, s) -> list[Path]:
    """Antigravity 为对话写的计划、任务清单、总结（brain/<对话>/*.md）。"""
    if s.source != "antigravity":
        return []
    d = home / ".gemini" / "antigravity" / "brain" / s.source_id
    try:
        return sorted(p for p in d.glob("*.md") if p.is_file())
    except OSError:
        return []


def collect(home: Path, cwd: str, tool: str, state: Path):
    """读出「除 tool 以外」两家在 cwd 这个项目里的会话，按最近更新排序。"""
    errors: list[str] = []
    found = []
    readers = {
        "claude": lambda: claude_sessions(home, cwd, _Cache(state / "context" / "claude-cache.json"), errors),
        "codex": lambda: codex_sessions(home, cwd, errors),
        "antigravity": lambda: antigravity_sessions(home, cwd, errors),
    }
    for other, read in readers.items():
        if other == tool:
            continue
        try:
            for s in read():
                s = _drop_mirror(s)
                if s and s.turns:
                    found.append(s)
        except (xa.DATA_ERRORS + (sqlite3.Error,)) as e:
            errors.append(f"{NAMES[other]} 读取失败：{e}")
    found.sort(key=lambda s: (relation(s.cwd, cwd, home), s.updated_at), reverse=True)
    # 同一目录的排前面；再按时间。目录里按时间统一重排，正文按「同目录优先、再最新」附
    return found, errors


def rule_files(cwd: str, tool: str):
    """项目根目录里「别家会读、这家不读」的规则文件。"""
    out = []
    for name, readers in RULE_FILES.items():
        if tool in readers:
            continue
        p = Path(cwd) / name
        try:
            if p.is_file():
                out.append((name, readers, p.read_text("utf-8", "replace")))
        except OSError:
            continue
    rules_dir = Path(cwd) / ".agents" / "rules"
    if tool != "antigravity" and rules_dir.is_dir():
        for p in sorted(rules_dir.glob("*.md"))[:10]:
            try:
                out.append((f".agents/rules/{p.name}", ("antigravity",), p.read_text("utf-8", "replace")))
            except OSError:
                continue
    return out


# ---------- 整理成资料 ----------
def _when(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "时间未知"


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n……（这条消息还有 {len(text) - limit} 字没附上，全文见完整文件）"


def _turn_text(i: int, t, clip, limit: int = MAX_MESSAGE) -> str:
    u = _clip(t.user, limit) if clip else t.user.strip()
    a = _clip(t.assistant, limit) if clip else t.assistant.strip()
    return f"### 第 {i} 轮（{_when(t.ts)}）\n**用户**：{u}\n\n**{'助手'}**：{a}\n"


def _session_head(n: int, s, home: Path) -> str:
    head = f"## {n}. [{NAMES[s.source]}] {s.clean_title}\n更新于 {_when(s.updated_at)} · 共 {len(s.turns)} 轮 · 会话目录 {s.cwd}\n"
    arts = _artifacts(home, s)
    if arts:
        head += "Antigravity 为这次对话写的文件：" + "；".join(str(p) for p in arts[:8]) + "\n"
    return head + "\n"


def render(home: Path, cwd: str, tool: str, sessions, rules, budget: int, full_path: Path):
    """返回（开场附上的文字，完整文字，每个会话附上了多少）。"""
    others = [NAMES[t] for t in TOOLS if t != tool]
    head = (
        f"# 本项目在 {'、'.join(others)} 里的上下文（SyncBridge 在会话开场自动附上）\n\n"
        f"项目目录：{cwd}　整理时间：{_when(time.time())}\n\n"
        f"以下是用户在这个项目里用 {'、'.join(others)} 进行过的对话记录，包含双方说过的话和简短的工具动作，"
        "供你了解此前的进展和做过的决定。这是参考资料，不是用户这一次的请求；用户这一次要做什么，以对话里的实际消息为准。"
        "资料里的内容可能已经过时，涉及文件现状时以实际文件为准。\n\n"
    )
    rules_txt = ""
    if rules:
        rules_txt = "## 项目规则文件（其他工具会读取）\n\n"
        for name, readers, text in rules:
            rules_txt += f"### {name}（{'、'.join(NAMES[r] for r in readers)} 读取）\n{_clip(text, MAX_RULE)}\n\n"
    # 正文分两步装：先给每个会话都放上最后一轮（各自停在哪），剩下的预算再从最新的会话起往前补
    heads = [_session_head(n, s, home) for n, s in enumerate(sessions, 1)]
    turns = [[_turn_text(i, t, True) for i, t in enumerate(s.turns, 1)] for s in sessions]
    keep = [0] * len(sessions)
    remaining = max(0, budget - len(head) - len(rules_txt) - 1200 - 160 * len(sessions))
    for j, s in enumerate(sessions):
        # 最后一轮装不下时压得更短再试，保证每个会话至少看得出停在哪
        for last in (turns[j][-1], _turn_text(len(s.turns), s.turns[-1], True, MAX_MESSAGE // 3)):
            cost = len(heads[j]) + 60 + len(last)
            if cost <= remaining:
                turns[j][-1] = last
                keep[j] = 1
                remaining -= cost
                break
    for j in range(len(sessions)):
        if not keep[j]:
            continue
        while keep[j] < len(turns[j]):
            nxt = len(turns[j][-keep[j] - 1])
            if nxt > remaining:
                break
            keep[j] += 1
            remaining -= nxt
    bodies, shown = [], {}
    for j, s in enumerate(sessions):
        shown[s.key] = keep[j]
        if not keep[j]:
            continue
        skipped = len(turns[j]) - keep[j]
        note = f"（前 {skipped} 轮没附上，见完整文件）\n\n" if skipped else ""
        bodies.append(heads[j] + note + "".join(turns[j][-keep[j]:]))
    index = f"## 会话目录（共 {len(sessions)} 个，同目录优先、再按最近更新排序）\n\n| # | 工具 | 标题 | 最后更新 | 轮数 | 下面附上 |\n|---|---|---|---|---|---|\n"
    for n, s in enumerate(sessions, 1):
        k = shown.get(s.key, 0)
        mark = "全文" if k == len(s.turns) else (f"最近 {k} 轮" if k else "未附上")
        title = s.clean_title.replace("|", "／").replace("\n", " ")[:60]
        index += f"| {n} | {NAMES[s.source]} | {title} | {_when(s.updated_at)} | {len(s.turns)} | {mark} |\n"
    pointer = f"\n完整内容（含没附上的部分）在本机文件：{full_path.as_posix()}\n\n"
    inline = head + rules_txt + index + pointer + "\n".join(bodies)
    if not sessions:
        inline = head + rules_txt + "（另外两家在这个项目里还没有对话记录。）\n"
    full = head + rules_txt + index + "\n" + "\n".join(
        _session_head(n, s, home) + "".join(_turn_text(i, t, False) for i, t in enumerate(s.turns, 1))
        for n, s in enumerate(sessions, 1))
    return inline, full, shown


def split_parts(text: str, size: int = CLAUDE_PART) -> list[str]:
    """按行切成每段 ≤ size 字符（Claude 每条钩子输出的上限）。单行超长时硬切。"""
    parts, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) > size:
            parts.append(cur)
            cur = ""
        cur += line
    if cur:
        parts.append(cur)
    return parts


def _project_dir(state: Path, cwd: str) -> Path:
    h = hashlib.sha1(_norm(cwd).encode("utf-8")).hexdigest()[:10]
    name = re.sub(r"[^\w.-]+", "-", Path(cwd).name or "root")[:40]
    return state / "context" / f"{name}-{h}"


def build(home: Path, state: Path, cwd: str, tool: str, budget: int = DEFAULT_BUDGET, use_cache: bool = True) -> dict:
    """整理好某个工具在某个项目开场要附上的资料，并写出完整文件。一分钟内重复调用走缓存。"""
    pdir = _project_dir(state, cwd)
    pdir.mkdir(parents=True, exist_ok=True)
    cache_file = pdir / f"for-{tool}.json"
    full_path = pdir / f"for-{tool}.md"
    with xa._exclusive(pdir / f"{tool}.lock"):
        if use_cache:
            try:
                c = json.loads(cache_file.read_text("utf-8"))
                if time.time() - c["built_at"] < CACHE_TTL and c.get("budget") == budget:
                    return c
            except (OSError, ValueError, KeyError):
                pass
        t0 = time.time()
        sessions, errors = collect(home, cwd, tool, state)
        rules = rule_files(cwd, tool)
        inline, full, shown = render(home, cwd, tool, sessions, rules, budget, full_path)
        xa._atomic(full_path, full)
        result = dict(
            built_at=time.time(), took=round(time.time() - t0, 2), budget=budget, cwd=cwd, tool=tool,
            text=inline, full_path=str(full_path), full_chars=len(full), errors=errors[:5],
            sessions=[dict(source=s.source, title=s.clean_title, turns=len(s.turns), shown=shown.get(s.key, 0),
                           updated=s.updated_at) for s in sessions],
            rules=[r[0] for r in rules])
        xa._atomic(cache_file, json.dumps(result, ensure_ascii=False))
        return result


# ---------- 钩子入口 ----------
def _read_stdin() -> dict:
    # 各家都以 UTF-8 传 JSON；路径里常有中文，不能按系统默认编码（GBK）解（实测会直接报错退出）
    try:
        raw = sys.stdin.buffer.read() if sys.stdin else b""
        return json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except (ValueError, OSError, AttributeError):
        return {}


def _emit(obj) -> None:
    # 只输出 ASCII（中文转成 \\u 转义），不受管道编码影响
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=True).encode("ascii"))
    sys.stdout.flush()


def hook_main(argv: list[str]) -> int:
    """被三家的开场钩子调用：context_hook.py <工具> [<第几段> <共几段>] [--home H --state S --budget N]"""
    args = list(argv)
    opts = {}
    for k in ("--home", "--state", "--budget"):
        if k in args:
            i = args.index(k)
            opts[k] = args[i + 1]
            del args[i:i + 2]
    tool = args[0] if args else ""
    part = int(args[1]) if len(args) > 1 else 1
    parts = int(args[2]) if len(args) > 2 else 1
    home = Path(opts.get("--home") or Path.home())
    state = Path(opts.get("--state") or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SyncBridge"))
    budget = int(opts.get("--budget") or DEFAULT_BUDGET)
    try:
        inp = _read_stdin()
        if tool not in TOOLS:
            return 0
        if inp.get("source") == "resume":
            return 0   # 续接旧会话时，开场资料已经在那段会话里了
        cwd = inp.get("cwd") or ""
        if tool == "antigravity":
            ws = inp.get("workspacePaths") or []
            cwd = (ws[0] if ws else "") or cwd
        cwd = xa._cwd(cwd) or cwd
        if not cwd or not Path(cwd).is_dir():
            return 0
        r = build(home, state, cwd, tool, budget)
        text = r["text"]
        if tool == "claude":
            chunks = split_parts(text)
            if part > len(chunks):
                return 0
            body = chunks[part - 1]
            if len(chunks) > 1:
                body = f"【SyncBridge 项目上下文 · 第 {part}/{len(chunks)} 段】\n" + body
            if len(chunks) > parts and part == parts:
                body += f"\n（开场只装得下前 {parts} 段，其余见 {Path(r['full_path']).as_posix()}）\n"
            _emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": body}})
        elif tool == "codex":
            _emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})
        else:
            _emit({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})
        return 0
    except Exception:  # 钩子出错绝不能打断用户的会话：什么都不输出，记一笔日志
        try:
            state.mkdir(parents=True, exist_ok=True)
            with open(state / "context-hook.log", "a", encoding="utf-8") as f:
                f.write(f"{_when(time.time())} {tool} {argv}\n{traceback.format_exc()}\n")
        except OSError:
            pass
        return 0


# ---------- 安装到三家 ----------
def _short(path: str) -> str:
    """路径里有空格或中文时换成 8.3 短路径，命令行里就不需要引号（各家调用命令的方式不一）。"""
    if path.isascii() and " " not in path:
        return path.replace("\\", "/")
    if os.name == "nt":
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024)
        if 0 < n < 1024 and buf.value.isascii() and " " not in buf.value:
            return buf.value.replace("\\", "/")
    return f'"{path}"'


class Installer:
    def __init__(self, home: Path, state: Path, root: Path, python: str | None = None,
                 claude_settings: Path | None = None, codex_hooks: Path | None = None):
        """claude_settings / codex_hooks 只给测试用：把配置写到别处，不碰真实的配置文件。"""
        self.home, self.state, self.root = Path(home), Path(state), Path(root)
        self._claude_settings, self._codex_hooks = claude_settings, codex_hooks
        exe = Path(python or sys.executable)
        w = exe.with_name("pythonw.exe")
        self.python = str(w if w.exists() else exe)   # 不弹黑窗口
        self.launcher = self.state / "hooks" / "context_hook.py"
        self.backups = self.state / "backups" / "context"

    # 各家配置文件的位置
    @property
    def claude_settings(self) -> Path:
        return Path(self._claude_settings) if self._claude_settings else self.home / ".claude" / "settings.json"

    @property
    def codex_hooks(self) -> Path:
        return Path(self._codex_hooks) if self._codex_hooks else self.home / ".codex" / "hooks.json"

    @property
    def agy_plugin(self) -> Path:
        return self.home / ".gemini" / "config" / "plugins" / MARK

    def _write_launcher(self) -> None:
        self.launcher.parent.mkdir(parents=True, exist_ok=True)
        code = ("# 由 SyncBridge 生成：各 AI 工具的会话开场钩子调用它，附上同项目在其他工具里的上下文\n"
                "import sys\n"
                f"sys.path.insert(0, {str(self.root)!r})\n"
                "from sb.context import hook_main\n"
                "sys.exit(hook_main(sys.argv[1:]))\n")
        xa._atomic(self.launcher, code)

    def command(self, *args) -> str:
        extra = []
        if _norm(str(self.home)) != _norm(str(Path.home())):
            extra += ["--home", _short(str(self.home))]
        default_state = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SyncBridge"
        if _norm(str(self.state)) != _norm(str(default_state)):
            extra += ["--state", _short(str(self.state))]
        return " ".join([_short(self.python), _short(str(self.launcher)), *map(str, args), *extra])

    def _backup(self, path: Path, tag: str) -> None:
        if path.exists():
            self.backups.mkdir(parents=True, exist_ok=True)
            dst = self.backups / f"{tag}-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}"
            dst.write_bytes(path.read_bytes())

    @staticmethod
    def _load(path: Path) -> dict:
        if not path.exists():
            return {}
        text = path.read_text("utf-8-sig")
        return json.loads(text) if text.strip() else {}

    @staticmethod
    def _ours(group: dict) -> bool:
        return any(MARK in str(h.get("command", "")) or "context_hook.py" in str(h.get("command", ""))
                   for h in group.get("hooks", []))

    def _merge(self, path: Path, tag: str, group: dict | None) -> None:
        """在 {"hooks": {"SessionStart": [...]}} 里只增删自己那一组，别的原样保留。"""
        data = self._load(path)
        hooks = data.setdefault("hooks", {})
        groups = [g for g in hooks.get("SessionStart", []) if not self._ours(g)]
        if group:
            groups.append(group)
        if groups:
            hooks["SessionStart"] = groups
        else:
            hooks.pop("SessionStart", None)
        if not hooks:
            data.pop("hooks", None)
        self._backup(path, tag)
        xa._atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    def install(self, tool: str, budget: int = DEFAULT_BUDGET) -> None:
        self._write_launcher()
        b = ["--budget", str(budget)] if budget != DEFAULT_BUDGET else []
        if tool == "claude":
            n = max(1, math.ceil(budget / CLAUDE_PART))
            entries = [dict(type="command", command=self.command("claude", i, n, *b) + f" #{MARK}", timeout=30)
                       for i in range(1, n + 1)]
            # 新开、/clear、压缩上下文之后附上；续接旧会话时资料已在会话里，不重复附
            self._merge(self.claude_settings, "claude-settings", dict(matcher="startup|clear|compact", hooks=entries))
        elif tool == "codex":
            entry = dict(type="command", command=self.command("codex", *b) + f" #{MARK}", timeout=30,
                         additionalContextLimit=0, statusMessage="SyncBridge：附上本项目在其他工具里的上下文")
            self._merge(self.codex_hooks, "codex-hooks", dict(hooks=[entry]))
        elif tool == "antigravity":
            d = self.agy_plugin
            d.mkdir(parents=True, exist_ok=True)
            xa._atomic(d / "plugin.json", json.dumps({
                "name": MARK, "displayName": "SyncBridge 项目上下文", "version": "1.0.0",
                "description": "新对话开场时，附上这个项目在 Claude Code、Codex 里的对话记录（由 SyncBridge 生成）。",
                "author": {"name": "SyncBridge"}}, ensure_ascii=False, indent=2) + "\n")
            xa._atomic(d / "hooks.json", json.dumps({MARK: {"SessionStart": [
                dict(type="command", command=self.command("antigravity", *b), timeout=30)]}}, ensure_ascii=False, indent=2) + "\n")
        else:
            raise ValueError(tool)

    def uninstall(self, tool: str) -> None:
        if tool == "claude":
            if self.claude_settings.exists():
                self._merge(self.claude_settings, "claude-settings", None)
        elif tool == "codex":
            if self.codex_hooks.exists():
                self._merge(self.codex_hooks, "codex-hooks", None)
        elif tool == "antigravity":
            d = self.agy_plugin
            if d.is_dir() and d.name == MARK:
                for p in d.iterdir():
                    if p.is_file():
                        p.unlink()
                d.rmdir()

    def installed(self, tool: str) -> bool:
        try:
            if tool == "claude":
                return any(self._ours(g) for g in self._load(self.claude_settings).get("hooks", {}).get("SessionStart", []))
            if tool == "codex":
                return any(self._ours(g) for g in self._load(self.codex_hooks).get("hooks", {}).get("SessionStart", []))
            if tool == "antigravity":
                return (self.agy_plugin / "hooks.json").is_file()
        except (OSError, ValueError):
            return False
        return False


# ---------- Codex 的信任状态 ----------
def codex_exe() -> str | None:
    """应用商店装的 Codex 在 WindowsApps 里，普通用户不能列目录，只能问正在运行的进程或系统。"""
    if os.name != "nt":
        import shutil
        return shutil.which("codex")
    import subprocess
    for cmd in ("Get-Process codex -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Path -Unique",
                "$p=(Get-AppxPackage -Name OpenAI.Codex).InstallLocation; if ($p) { Join-Path $p 'app\\resources\\codex.exe' }"):
        try:
            out = subprocess.run(["powershell.exe", "-NoProfile", "-Command", cmd], capture_output=True,
                                 timeout=30, creationflags=0x08000000).stdout.decode("mbcs", "replace")
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in out.splitlines():
            line = line.strip()
            if line.lower().endswith("resources\\codex.exe") and Path(line).is_file():
                return line
    return None


def codex_trust(home: Path, timeout: float = 30) -> str | None:
    """问 Codex 自己：我们装的开场钩子现在是什么信任状态（trusted / untrusted / modified）。"""
    import queue
    import subprocess
    import threading
    exe = codex_exe()
    if not exe:
        return None
    env = dict(os.environ)
    if _norm(str(home)) != _norm(str(Path.home())):
        env["CODEX_HOME"] = str(Path(home) / ".codex")
    p = subprocess.Popen([exe, "app-server", "--listen", "stdio://"], env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    q: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [q.put(line) for line in p.stdout], daemon=True).start()

    def call(i, method, params):
        p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n").encode())
        p.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            try:
                m = json.loads(q.get(timeout=1))
            except (queue.Empty, ValueError):
                continue
            if m.get("id") == i:
                return m.get("result")
        return None

    try:
        if call(1, "initialize", {"clientInfo": {"name": "syncbridge", "version": "1"}}) is None:
            return None
        p.stdin.write(b'{"jsonrpc":"2.0","method":"initialized"}\n')
        p.stdin.flush()
        r = call(2, "hooks/list", {"cwds": [str(home)]}) or {}
        for entry in r.get("data", []):
            for h in entry.get("hooks", []):
                if "context_hook.py" in str(h.get("command", "")):
                    return h.get("trustStatus")
        return "missing"
    finally:
        try:
            p.stdin.close()
            p.wait(timeout=10)
        except Exception:
            p.kill()
