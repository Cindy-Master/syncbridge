"""对话台的调度：一轮对话从发出到结束的全过程，以及给界面的实时事件。

发一条消息时：
  1. 记下这条用户消息；
  2. 这个工具在本对话里有原生会话、且只是落后几条 → 接着用原会话，只交接它没看过的那几条；
     没有原生会话 → 新开一个，把之前的全部记录按预算交接过去；
  3. 跑一轮，过程中的每一件事写进存储、同时推给界面；工具要确认的操作挂起等用户点选；
  4. 记下这个工具现在已经看到第几条。
原会话找不到了（被删、换了电脑）时，自动改为新开会话、交接全部历史。
"""
from __future__ import annotations

import base64
import json
import logging
import math
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from ..xagent import CanonicalSession, PLACEHOLDER
from . import checkpoints, handoff, tool_prefs, vcs
from .acp import AntigravityAdapter, _write_json, resolve_agy_model
from .dsh import DshAdapter
from .providers import ClaudeAdapter, CodexAdapter, normalize_mode, tier_rank
from .tool_api import ToolServer
from .tools_config import ToolsConfig
from .store import Store

MAX_EVENTS = 4000
FOREVER = -1
_DEFAULT_SNOOZES = [{"minutes": 60}, {"minutes": 180},
                    {"day": "tomorrow", "time": "09:00"}, {"day": "next_monday", "time": "09:00"}]
_SIDEBAR_FIELDS = ("id", "pinned", "settled_at", "snooze_until", "archived")
# 重启后自动发的续跑消息。意思照 T3 Code 的 CONTINUE_PROMPT（RestartContinuation.ts:39-40），自己用中文写的。
RESUME_TEXT = ("接着上次没做完的往下做。上一轮是被中途打断的，当时已经发起的命令或其他操作，可能已经做完，也可能还在运行。"
               "要重做其中会改动状态的操作之前，先确认它当时没有生效、现在也不在运行；确认不了就直接说明，不要贸然重做。")
MAX_RESUME_CRASHES = 3   # 同一轮连着在意外退出时被打断，最多自动接这么多次（T3 的 MAX_CONTINUATION_CHAIN）
log = logging.getLogger(__name__)


# 只清理标题候选，原消息及跨工具串联使用的标题都保留。
_SYSTEM_BLOCK = re.compile(
    r"<(?P<tag>local-command-(?:caveat|stdout|stderr)|command-(?:name|message|args)|"
    r"task-notification|system-reminder|ide_opened_file|ide_selection|"
    r"environment_context|app-context|skills_instructions|turn_aborted)"
    r"(?:\s[^>]*?)?(?:/>|>.*?</(?P=tag)\s*>)", re.S | re.I)


def _import_title(s: CanonicalSession, updated: float) -> str:
    for role in ("user", "assistant"):
        for turn in s.turns:
            text = _SYSTEM_BLOCK.sub("", getattr(turn, role) or "")
            for line in text.splitlines():
                line = line.strip()
                if not line or line == PLACEHOLDER or line.startswith("> [工具动作: "):
                    continue
                return line[:40]
    date = time.strftime("%m-%d", time.localtime(updated))
    return f"{handoff.NAMES.get(s.source, s.source)} 对话 · {date}"


def import_metadata(s: CanonicalSession) -> tuple[str, float, float]:
    """导入预览和落库共用标题、首条消息时间、末条消息时间。"""
    created = s.turns[0].ts if s.turns else s.created_at
    last = s.turns[-1].ts if s.turns else s.updated_at
    updated = max(created, last, s.last_message_at or last)
    return _import_title(s, updated), created, updated


def _sink_write(method):
    """驱动的读线程可能正在回调。收尾时等正在写的回调完成，忽略迟到的片段。"""
    @wraps(method)
    def write(self, *args, **kwargs):
        with self.lock:
            if not self.finished:
                self.alive()
                return method(self, *args, **kwargs)
    return write


def _effort_value(value):
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise ValueError("思考等级不对")
    return value


_AGY_MODEL_GONE = "Antigravity 已没有原来选的模型，已改用工具默认模型和思考等级。"


def _model_gone(provider):
    return _AGY_MODEL_GONE.replace("Antigravity", handoff.NAMES.get(provider, provider), 1)


class _Sink:
    """一轮对话的「记账员」：把工具报来的东西写进存储，并推给界面。"""

    def __init__(self, desk: "Desk", tid: str, provider: str, model: str):
        self.desk, self.tid, self.provider, self.model = desk, tid, provider, model
        self.ids: dict[str, str] = {}        # 工具给的 key → 我们的记录编号
        self.text: dict[str, str] = {}       # 流式累计的文字
        self.out: dict[str, str] = {}        # 流式累计的命令输出
        self.cancelled = threading.Event()
        self.lock = threading.RLock()
        self.finished = False
        self.last_write = {}
        self.secrets = ()
        self.pending = {}
        self.suggest = None
        self.mcp_error = ""
        self.previous_effort = ""
        self.usage = {}
        self.tokens = 0             # 这一轮收到了多少 token（见 progress）
        self.progress_at = 0.0

    def alive(self):
        """工具这时候还有动静：记下时间，界面据此显示「多久没有新动静」。"""
        run = self.desk.running.get(self.tid)
        if run is not None:
            run["active"] = time.time()

    def progress(self, tokens):
        """这一轮到现在收到了多少 token（像 Claude Code 状态栏里的「↓ 170.5k tokens」）：工具报了确数用确数，
        正在流的那段按字数估。界面上数字一直在涨就是在干活，不涨了、也没有别的动静，多半是卡住了。"""
        with self.lock:
            if self.finished:
                return
            self.tokens = max(0, int(tokens))
            now = time.time()
            run = self.desk.running.get(self.tid)
            if run is not None:
                run["tokens"], run["active"] = self.tokens, now
            if now - self.progress_at < 0.7:      # 一秒推一两次就够看了
                return
            self.progress_at = now
            self.desk._publish(self.tid, "progress", {"tokens": self.tokens, "active": now})

    def reset_effort(self, requested):
        self.desk.store.update_thread(self.tid, touch=False, effort="")
        self.item("effort-reset", "notice", "当前模型不支持所选的思考等级，已改用工具默认。",
                  {"effort_reset": requested})

    def remap_model(self, model, effort):
        with self.desk.cond:
            self.model = self.desk.running[self.tid]["model"] = model
            self.desk.store.update_thread(self.tid, touch=False, model=model, effort=effort)
            if not model:
                self.desk._notice(self.tid, _model_gone(self.provider), self.provider)

    def clean(self, value):
        """工具可能把启动参数回显在审批、结果、诊断甚至模型回答里。"""
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[已隐藏]")
        elif isinstance(value, dict):
            return {k: self.clean(v) for k, v in value.items()}
        elif isinstance(value, list):
            return [self.clean(v) for v in value]
        return value

    def _delta(self, key, text):
        # 暂存可能是口令开头的尾巴，避免两段分别通过检查后在客户端拼出原文。
        text = self.clean(self.pending.pop(key, "") + text)
        cut = len(text)
        for secret in self.secrets:
            start = max(0, len(text) - len(secret) + 1)
            pos = text.find(secret[0], start, cut)
            while pos >= 0:
                if secret.startswith(text[pos:]):
                    cut = pos
                    break
                pos = text.find(secret[0], pos + 1, cut)
        if cut < len(text):
            self.pending[key] = text[cut:]
        return text[:cut]

    def keys(self):
        return self.ids.keys()

    def _ensure(self, key, kind, text="", data=None, status="running"):
        if key in self.ids:
            return self.ids[key], False
        it = self.desk.store.add_item(self.tid, kind, text, data, self.provider, self.model, status)
        if kind in ("assistant", "user", "error") or status == "error":
            self.desk._wake_event(self.tid, message=kind in ("assistant", "user"))
        self.ids[key] = it["id"]
        self.last_write[key] = self.desk.clock()
        self.desk._publish(self.tid, "item", it)
        return it["id"], True

    def _save_delta(self, key):
        now = self.desk.clock()
        if now - self.last_write[key] >= 1:
            data = {"output": self.out[key]} if key in self.out else None
            self.desk.store.update_item(self.ids[key], text=self.text.get(key), data=data)
            self.last_write[key] = now

    @_sink_write
    def text_delta(self, key, text, data=None):
        if not key or not text:
            return
        iid, _ = self._ensure(key, "assistant", data=self.clean(data))
        text = self._delta(key, text)
        if not text:
            return
        self.text[key] = self.text.get(key, "") + text
        self._save_delta(key)
        self.desk._publish(self.tid, "delta", {"id": iid, "text": text})

    @_sink_write
    def output_delta(self, key, text):
        if not key or not text or key not in self.ids:
            return
        text = self._delta(key, text)
        if not text:
            return
        self.out[key] = (self.out.get(key, "") + text)[-20_000:]
        self._save_delta(key)
        self.desk._publish(self.tid, "output", {"id": self.ids[key], "text": text})

    @_sink_write
    def item(self, key, kind, text=None, data=None, status="done"):
        if not key:
            return
        text, data = self.clean(text), self.clean(data)
        if key not in self.ids:
            if kind is None:
                return
            self._ensure(key, kind, text or "", data, status)
            return
        if kind == "error" or status == "error":
            self.desk._wake_event(self.tid)
        patch_data = dict(data or {})
        if status != "running" and key in self.pending:
            tail = self.pending.pop(key)
            if key in self.out:
                self.out[key] += tail
            elif not text:
                text = self.text.get(key, "") + tail
        if not patch_data.get("output") and key in self.out:
            patch_data["output"] = self.out[key]
        if not text and key in self.text and status != "running":
            text = self.text[key]
        store = self.desk.store
        with store.lock:
            # ACP 有时到下一条通知才带上文件差异。保留原编号和顺序，改正这一条的类型。
            if kind == "file_change" and self.provider in ("antigravity", "dsh"):
                store.db.execute("UPDATE items SET kind='file_change' WHERE id=? AND kind='command'", (self.ids[key],))
            it = store.update_item(self.ids[key], text=text, data=patch_data or None, status=status)
        self.last_write[key] = self.desk.clock()
        self.desk._publish(self.tid, "item", it)

    def approval(self, req: dict) -> str:
        return self._wait(req)["decision"] or "decline"

    def ask(self, req: dict) -> tuple[str, dict]:
        """工具想问用户几个问题（req["questions"]）：界面上给提问框，返回（决定, {问题: 答案}）。
        工具拿计划来等批准（req["plan"]）：界面上给计划卡片，退回时用户写的修改意见在 {"feedback": …} 里。"""
        slot = self._wait(req)
        return slot["decision"] or "decline", slot.get("answers") or {}

    def _wait(self, req: dict) -> dict:
        req = self.clean(req)
        rid = str(uuid.uuid4())
        slot = {"event": threading.Event(), "decision": None, "thread": self.tid, "req": req,
                "provider": self.provider, "created": time.time()}
        with self.desk.cond:
            if self.cancelled.is_set() or self.finished or self.desk.closing:
                return {"decision": "cancel"}
            self.desk._wake_event(self.tid)
            self.desk.approvals[rid] = slot
            child = self.desk.store.thread(self.tid)
            if child["kind"] == "delegate":
                parent = child["parent_id"]
                hint = self.desk.store.add_item(parent, "notice", f"子任务「{child['title']}」等你确认",
                                                {"child_id": self.tid, "pending": True})
                self.desk._publish(parent, "item", hint)
            self.desk._publish(self.tid, "approval", {"id": rid, "provider": self.provider, **req})
        while not slot["event"].wait(0.5):
            if self.cancelled.is_set():
                slot["decision"] = "cancel"
                break
        with self.desk.cond:
            self.desk.approvals.pop(rid, None)
            if child["kind"] == "delegate":
                resolved = self.desk.store.update_item(hint["id"], text=f"子任务「{child['title']}」的确认已结束",
                                                       data={"pending": False})
                self.desk._publish(parent, "item", resolved)
            self.desk._publish(self.tid, "approval_done", {"id": rid, "decision": slot["decision"]})
        return slot

    @_sink_write
    def finish_running(self, interrupted: bool):
        try:
            for key, iid in self.ids.items():
                it = self.desk.store.item(iid)
                if it and it["status"] == "running":
                    self.item(key, None, None, None, "interrupted" if interrupted else "done")
        finally:
            self.finished = True
            self.suggest = None


def _fork_tidy(item):
    """分叉带过去的记录只当历史看：这些事是原对话做的，不能在新对话里再被续跑、退回文件或当成还在跑。"""
    data, text, status = dict(item["data"]), item["text"], item["status"]
    for key in ("cut", "resumed", "pending"):
        data.pop(key, None)
    if isinstance(data.get("turn"), dict):
        data["turn"] = {k: v for k, v in data["turn"].items() if k != "checkpoint"}    # 文件快照是原对话的
    if data.pop("child_id", None):       # 子任务、旁聊留在原对话里
        data.pop("task_status", None)
        text = "（原对话里的子任务）" + text
    if status == "running":
        status = "interrupted"
    return text, data, status


def _writing(method):
    """登记可能跨越驱动调用的请求，防止关库时还有请求在插话或排队。"""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        token = object()
        with self.cond:
            self._check_open()
            tid = kwargs.get("tid", kwargs.get("parent_tid", args[0] if args else None))
            if method.__name__ in ("create", "import_session", "provider_commands", "send_multi", "reorder_pinned"):
                tid = method.__name__
            if tid in self._rewinding:
                raise ValueError("正在退回或撤销，请稍等")
            exclusive = method.__name__ in ("rewind", "rewind_undo", "clear_session")
            if exclusive:
                if tid in self.running:
                    raise ValueError("工具还在跑，请先停下")
                if tid in self._requests.values() or any(t == tid and w.is_alive() for w, t in self._workers.items()):
                    raise ValueError("这一轮还在收尾，请稍后再试")
                self._rewinding[tid] = None
            self._requests[token] = tid
        try:
            return method(self, *args, **kwargs)
        finally:
            with self.cond:
                if exclusive:
                    self._rewinding.pop(tid)
                self._requests.pop(token)
                self.cond.notify_all()
    return guarded


class Desk:
    def __init__(self, state: Path, adapters: dict | None = None, *, clock=time.monotonic,
                 wall_clock=time.time, settle_hook=None):
        self.state = Path(state)
        tool_prefs.bind(self.state)   # 工具接入页上的设置：停用、程序位置、默认模型和思考等级
        self.attach_dir = self.state / "desk-attachments"
        self.store = Store(Path(state) / "desk.sqlite")
        self.store.recover_interrupted()
        self.clock = clock
        self.wall_clock = wall_clock
        self.settle_hook = settle_hook
        self._undos = {}
        # 取消置顶后原位置可能在 5 秒内恢复，进程内不复用排序值。
        self._pin_top = self.store.top_pin()
        self._preset_file = self.state / "desk-snooze.json"
        self.adapters = adapters or {"claude": ClaudeAdapter(), "codex": CodexAdapter(),
                                     "antigravity": AntigravityAdapter(self.state), "dsh": DshAdapter(self.state)}
        self.cond = threading.Condition()
        self.events: dict[str, list] = {}
        self.seq = 0
        self.running: dict[str, dict] = {}
        self.approvals: dict[str, dict] = {}
        self.closing = False
        self._closed = False
        self._shutdown_jobs = {}
        self._workers: dict[threading.Thread, str] = {}
        self._requests = {}
        self._rewinding = {}
        self._commands = {}
        self._command_lock = threading.Lock()
        self._tool_server = None
        self._waiting_tasks = set()
        self._suggestions = {}
        self._suggestion_tokens = {}
        self._suggestion_file = self.state / "desk-suggestions.json"
        try:
            self._suggest_enabled = json.loads(self._suggestion_file.read_text(encoding="utf-8")) is True
        except FileNotFoundError:
            self._suggest_enabled = True
        except (ValueError, OSError):
            self._suggest_enabled = False

    def suggestions_enabled(self, enabled: bool | None = None) -> bool:
        with self.cond:
            if enabled is not None:
                if not isinstance(enabled, bool):
                    raise ValueError("建议开关需要布尔值")
                _write_json(self._suggestion_file, enabled)
                self._suggest_enabled = enabled
                if not enabled:
                    self._suggestion_tokens.clear()
                    self._suggestions.clear()
            return self._suggest_enabled

    def suggestion(self, thread_id: str) -> str:
        with self.cond:
            return self._suggestions.get(thread_id, "")

    def clear_suggestion(self, thread_id: str):
        with self.cond:
            self._suggestion_tokens.pop(thread_id, None)
            self._suggestions.pop(thread_id, None)

    def _suggest_callback(self, tid, token, sink, text, attachments):
        def receive(value):
            if not isinstance(value, str):
                return
            value = value.strip()
            if (not value or value.startswith(("Delegated task", "子任务「")) or
                    (attachments and value.casefold() == text.strip().casefold()) or sink.clean(value) != value):
                return
            with self.cond:
                if not self.closing and not sink.cancelled.is_set() and self._suggestion_tokens.get(tid) is token:
                    self._suggestions[tid] = value
                    # 告诉页面「建议到了」：Claude 的建议是一轮答完后才另外生成的，晚几秒；
                    # 页面原来只在一轮结束时问一次（Codex 另外再问几次），晚到的常常要切走再切回来才看得到
                    self._publish(tid, "suggestion", {})
        return receive

    def _check_open(self):
        if self.closing:
            raise ValueError("同桥正在关闭")

    def _notice(self, tid, text, provider="", data=None):
        """对话里的提示（换工具交接了多少条等）：存成记录，刷新页面、重画都还在；交接时不会带过去。"""
        self._publish(tid, "item", self.store.add_item(tid, "notice", text, data, provider))

    # ---------- 事件 ----------
    def _publish(self, tid, kind, data):
        with self.cond:
            self.seq += 1
            evs = self.events.setdefault(tid, [])
            evs.append({"seq": self.seq, "type": kind, "data": data})
            if len(evs) > MAX_EVENTS:
                del evs[: len(evs) - MAX_EVENTS]
            self.cond.notify_all()
            if kind in ("turn", "approval", "approval_done"):
                # 父窗口只需要知道列表变了，不能把子对话的内容或审批参数带过去。
                t = self.store.thread(tid)
                while t and t["parent_id"]:
                    self._publish(t["parent_id"], "children", {})
                    t = self.store.thread(t["parent_id"])

    def wait_events(self, tid, after: int, timeout: float = 25) -> dict:
        end = time.time() + timeout
        with self.cond:
            while True:
                evs = [e for e in self.events.get(tid, []) if e["seq"] > after]
                if evs or time.time() >= end:
                    return {"events": evs, "seq": self.seq, "running": tid in self.running}
                self.cond.wait(max(0.05, end - time.time()))

    # ---------- 查询 ----------
    @staticmethod
    def parse_command(text: str) -> tuple[str, str] | None:
        """只拦截内置命令，工具命令连同参数交给原工具。"""
        parts = (text or "").strip().split(None, 1)
        if not parts:
            return None
        name = parts[0].lower()
        if name not in ("/side", "/btw", "/model", "/compact", "/clear"):
            return None
        if name == "/clear" and len(parts) > 1:
            return None
        return ("side" if name == "/btw" else name[1:], parts[1] if len(parts) > 1 else "")

    @_writing
    def provider_commands(self, provider: str) -> list[dict]:
        ad = self.adapters.get(provider)
        if not ad:
            raise ValueError("未知的工具")
        with self._command_lock:
            # Claude / ACP 会异步换清单，Codex 收到技能变更通知后重新查询。
            version = getattr(ad, "commands_version", 0)
            cached = self._commands.get(provider)
            if not cached or cached[0] != version:
                try:
                    rows = ad.commands() if hasattr(ad, "commands") else []
                except Exception as e:
                    log.warning("取 %s 命令清单失败：%s", provider, e)
                    return []
                self._commands[provider] = (version, rows)
            return [dict(row) for row in self._commands[provider][1]]

    def children(self, parent_id: str) -> list[dict]:
        return self.store.children(parent_id)

    def _available(self, provider):
        """这家现在能不能用：先看是不是在同桥里停用了，再问它自己装好、登录没有。"""
        if not tool_prefs.enabled(provider):
            return False, f"{handoff.NAMES.get(provider, provider)} 已在同桥里停用（设置 → 工具接入里可以重新打开）"
        return self.adapters[provider].available()

    def _tool_default(self, provider, model, effort):
        """没指定模型或思考等级时，用工具接入页给这家设的默认；那个模型或等级已经没有了就不用。"""
        pref = tool_prefs.get(provider)
        if not model and pref["model"]:
            try:
                ids = {m.get("id") for m in self.adapters[provider].models()}
            except Exception:
                ids = set()
            if pref["model"] in ids:
                model = pref["model"]
        if effort is None and pref["effort"]:
            levels = self._model_efforts(provider, model)
            if levels and pref["effort"] in levels:
                effort = pref["effort"]
        return model, effort

    def providers(self) -> list[dict]:
        out = []
        for name, ad in self.adapters.items():
            ok, why = self._available(name)
            models = []
            if ok:
                try:
                    models = ad.models()
                except Exception as e:
                    why = f"取模型清单失败：{e}"
            pref = tool_prefs.get(name)
            out.append({"id": name, "label": handoff.NAMES[name], "available": ok, "why": why,
                        "models": models, "modes": [{"id": m, "label": l} for m, l in ad.MODES],
                        "steer": getattr(ad, "can_steer", True), "enabled": pref["enabled"],
                        "defaults": {"model": pref["model"], "effort": pref["effort"]}})
        return out

    def threads(self) -> list[dict]:
        """对话列表，带上每个对话此刻的状态：进行中、等你确认。"""
        with self.cond:
            return self._with_children(self.store.threads())

    def _with_children(self, rows):
        groups = self.store.families([t["id"] for t in rows])
        for t in rows:
            children = self._child_rows(groups.get(t["id"], []))
            t.update(running=t["id"] in self.running, children=children,
                     waiting=self._waiting_count(t["id"]) + sum(c["waiting"] for c in children))
        return rows

    def sidebar(self, offset=0, limit=50):
        """只有 settled 分页。各区按 group_id 对应 groups，组可跨区，children 一律挂在主对话。"""
        if type(offset) is not int or type(limit) is not int or offset < 0 or limit < 1:
            raise ValueError("分页位置或条数无效")
        with self.cond, self.store.lock:
            rows, more = self.store.sidebar_rows(self.wall_clock(), offset, limit)
            groups = self.store.groups()
            self._with_children(rows)
        result = dict(pinned=[], active=[], working=[], snoozed=[], settled=[], groups=groups,
                      next_offset=offset + limit if more else None)
        for t in rows:
            if t["settled_at"] is not None:
                section = "settled"
            elif t["snooze_until"] is not None:
                section = "snoozed"
            elif t["pinned"]:
                section = "pinned"
            elif not t["group_id"] and (t["running"] or t["waiting"] or any(c["running"] for c in t["children"])):
                section = "working"
            else:
                section = "active"
            result[section].append(t)
        order = {g["id"]: i for i, g in enumerate(groups)}
        result["active"].sort(key=lambda t: (order.get(t["group_id"], len(groups)),
                                             t["created"] if t["group_id"] else 0))
        result["pinned"].sort(key=lambda t: -t["pinned"])
        result["snoozed"].sort(key=lambda t: (t["snooze_until"] == FOREVER, t["snooze_until"]))
        result["next_wake_at"] = next((t["snooze_until"] for t in result["snoozed"]
                                       if t["snooze_until"] != FOREVER), None)
        # 每区各自聚合同组成员。已收起先分页，组头可跨页重现，页内只需画一次。
        for section in ("pinned", "snoozed", "settled"):
            blocks = {}
            for t in result[section]:
                key = ("group", t["group_id"]) if t["group_id"] else ("thread", t["id"])
                blocks.setdefault(key, []).append(t)
            result[section] = [t for block in blocks.values() for t in block]
        return result

    def snooze_time(self, preset):
        """绝对时间按本机日历计算，跨夏令时仍取当地钟点。"""
        now = self.wall_clock()
        if isinstance(preset, dict):
            minutes = preset.get("minutes")
            if set(preset) == {"minutes"} and type(minutes) is int and minutes > 0:
                return now + minutes * 60
            day = preset.get("day")
            if (set(preset) == {"day", "time"} and day in ("tomorrow", "next_monday")
                    and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(preset["time"]))):
                hour, minute = map(int, preset["time"].split(":"))
                local = datetime.fromtimestamp(now)
                target = local + timedelta(days=1 if day == "tomorrow" else 7 - local.weekday())
                return target.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
        raise ValueError("稍后提醒预设无效")

    def set_snooze_presets(self, presets):
        if not isinstance(presets, list):
            raise ValueError("需要稍后提醒预设列表")
        for preset in presets:
            self.snooze_time(preset)
        with self.cond:
            _write_json(self._preset_file, presets)

    def get_snooze_presets(self):
        with self.cond:
            try:
                presets = json.loads(self._preset_file.read_text(encoding="utf-8"))
                if isinstance(presets, list):
                    for preset in presets:
                        self.snooze_time(preset)
                    return presets
            except (ValueError, OSError, OverflowError):
                pass
            return [dict(p) for p in _DEFAULT_SNOOZES]

    def _waiting_count(self, tid):
        return sum(a["thread"] == tid for a in self.approvals.values())

    def _child_rows(self, family):
        return [{**c, "running": c["id"] in self.running, "waiting": self._waiting_count(c["id"])}
                for c in family if not c["archived"]]

    def child_views(self, tid):
        with self.cond:
            return self._child_rows(self._family(tid))

    def _upgrade_agy(self, tid):
        """选模型前先还原旧选择，否则页面会把不认识的编号直接清空。"""
        ad = self.adapters.get("antigravity")
        if not isinstance(ad, AntigravityAdapter):
            return

        def candidate(row):
            return row and row["provider"] == "antigravity" and row["model"]

        if not candidate(self.store.thread(tid)) and not any(map(candidate, self.store.queue(tid))):
            return
        # 取清单不能占着调度锁。工具暂时不可用时保留原值，等下次读取或开跑。
        try:
            rows = ad._cached_models() or (ad.models() if self._available("antigravity")[0] else [])
        except (RuntimeError, OSError, ValueError):
            return
        if not rows:
            return
        with self.cond, self.store.lock:
            if self.closing or tid in self._rewinding:
                return
            t = self.store.thread(tid)
            missing = False
            if tid not in self.running and candidate(t):
                model, effort = resolve_agy_model(rows, t["model"], t["effort"])
                if model != t["model"]:
                    self.store.update_thread(tid, touch=False, model=model, effort=effort)
                    missing = not model
            for q in self.store.queue(tid):
                if not candidate(q) or _follows_thread(q["data"]):
                    continue
                model, effort = resolve_agy_model(rows, q["model"], q["data"].get("effort", ""))
                if model != q["model"]:
                    with self.store.db:
                        self.store.db.execute("UPDATE queue SET model=?, data=json_set(data,'$.effort',?) WHERE id=?",
                                              (model, effort, q["id"]))
                    missing |= not model
            if missing:
                self._notice(tid, _AGY_MODEL_GONE, "antigravity")

    def thread_view(self, tid: str, tail: int = 0) -> dict:
        """tail：只要最近的至少这么多条记录（在一轮的开头切开，不把一轮拦腰截断），earlier 报还有多少条没给。
        手机上切换对话用：上千条记录的对话一次有好几 MB，经中转要一两秒，而打开时只看得到最后几轮。"""
        self._upgrade_agy(tid)
        with self.cond, self.store.lock:
            view = self._thread_view(tid)
        items, cut = view["items"], 0
        if tail > 0 and len(items) > tail:
            cut = len(items) - tail
            while cut > 0 and not (items[cut]["kind"] == "user" and not items[cut]["data"].get("steer")):
                cut -= 1
        view["items"], view["earlier"] = items[cut:], cut
        return view

    def _thread_view(self, tid):
        t = self.store.thread(tid)
        if not t:
            raise KeyError(tid)
        pts = {p: self.store.provider_thread(tid, p) for p in self.adapters}
        pending = [{"id": rid, "provider": s["provider"], **s["req"]} for rid, s in self.approvals.items() if s["thread"] == tid]
        run = self.running.get(tid)
        return {"thread": t, "items": self.store.items(tid), "native": {k: v for k, v in pts.items() if v},
                # idle：多少秒没有新动静（给秒数不给时刻：手机上的钟和电脑的可能对不上）
                "running": {**{k: v for k, v in run.items() if k in ("provider", "model", "started", "tokens")},
                            "idle": max(0.0, time.time() - run.get("active", run.get("started", time.time())))} if run else None,
                "approvals": pending, "seq": self.seq, "queue": self.store.queue(tid),
                "background": [] if run else self.background(tid)}

    # ---------- 动作 ----------
    def _reserve_repo(self, tid, root):
        cwd = self.store.thread(tid)["cwd"]
        if not root or checkpoints.repo_root(cwd) != root:
            raise ValueError("项目目录变了，找不到当时的仓库")
        root = Path(root).resolve()
        with self.cond:
            if root in self._rewinding.values() or any(
                    Path(self.store.thread(key)["cwd"]).resolve().is_relative_to(root) for key in self.running):
                raise ValueError("这个项目里还有工具在跑或正在恢复文件，请先停下或稍后再试")
            self._rewinding[tid] = root

    def _reset_events(self, tid):
        self.clear_suggestion(tid)
        # 旧的流式片段也不能再被长轮询取到。其他窗口收到通知后重读对话。
        self.events.pop(tid, None)
        self._publish(tid, "reset", {})

    @_writing
    def rewind(self, tid: str, item: str, files: bool = False) -> dict:
        if not isinstance(files, bool):
            raise ValueError("请选择是否退回文件")
        user = self.store.item(item)
        if not user or user["thread_id"] != tid or user["kind"] != "user" or user["data"].get("steer"):
            raise ValueError("请选择这个对话里一轮开始时发的消息")
        data = user["data"]
        backup = None
        if files:
            cp = data.get("turn", {}).get("checkpoint") or {}
            if not cp.get("before") or not cp.get("root"):
                raise ValueError("这一轮没有快照，只能退回对话")
            root, before = cp["root"], cp["before"]
            self._reserve_repo(tid, root)
            ref = f"{tid}/rewind-{time.time_ns()}"
            now = checkpoints.capture(root, ref, "退回前")
            if not now:
                raise ValueError("没能备份现在的文件，已取消退回")
            backup = {"root": root, "ref": ref, "now": now,
                      "paths": checkpoints.restore_paths(root, before, now)}
        self._release(tid)      # 开着的进程还带着被退回的那几轮，不能再用
        with self.cond:
            token = self.store.rewind(tid, user, backup)
            self._reset_events(tid)
        result = {"undo": token, "text": data.get("body", user["text"]), "attachments": data.get("attachments", []),
                  "quotes": data.get("quotes", []), "reviews": data.get("reviews", []),
                  "queued": len(self.store.queue(tid))}
        if backup:
            try:
                checkpoints.restore(root, before, now)
            except Exception as e:
                # 已经可能写回了部分文件，必须把撤销编号一并交给页面。
                result.update(ok=False, error=f"文件没能完全退回，请点撤销恢复。{e}", ref=ref)
        return result

    @_writing
    def rewind_undo(self, tid: str, undo: str) -> dict:
        backup = self.store.rewind_backup(tid, undo)
        if backup:
            root = backup["root"]
            self._reserve_repo(tid, root)
            try:
                checkpoints.restore(root, backup["now"], only=backup["paths"])
            except Exception as e:
                raise ValueError(f"文件没能恢复，备份还在 refs/syncbridge/checkpoints/{backup['ref']}。{e}") from e
        with self.cond:
            self.store.rewind_undo(tid, undo)
            self._reset_events(tid)
        return {"ok": True}

    @_writing
    def create(self, cwd: str, title: str = "", provider: str = "claude", model: str = "",
               mode: str = "default", *, group_id=None, effort="") -> dict:
        if provider not in self.adapters:
            raise ValueError("未知的工具")
        with self.cond:
            return self.store.create_thread(cwd, title, provider, model, mode, group_id=group_id, effort=_effort_value(effort))

    @_writing
    def move(self, tid: str, cwd: str) -> dict:
        """把对话换到另一个项目文件夹（照 T3 Code 的 Move to project / Change project folder）：
        之后的消息在新文件夹里做；各家原来的会话是在旧文件夹里开的，作废，下一轮把之前的记录交接过去。
        旧文件夹里的文件不动。空对话（刚点了新对话还没说话）就是选项目。"""
        path = os.path.normpath(str(cwd or "").strip().strip('"'))
        if path.startswith("\\\\") or not os.path.isabs(path) or not os.path.isdir(path):
            raise ValueError("要选本机上已有的文件夹")
        with self.cond:
            self._check_open()
            t = self._active_thread(tid)
            if t["kind"]:
                raise ValueError("旁聊和子任务跟着主对话的项目走")
            if tid in self.running:
                raise ValueError("这一轮做完再换")
            if os.path.normcase(os.path.normpath(t["cwd"])) == os.path.normcase(path):
                return t
            had = bool(self.store.items(tid))
        self._release(tid)      # 开着的进程是在旧文件夹里起的
        with self.cond:
            self.store.move_thread(tid, path)
            if had:
                self._notice(tid, f"换到了「{Path(path).name or path}」（{path}）。之后在这里做，之前的对话会交给工具接着看；"
                                  "原来文件夹里的文件没动。")
            self._publish(tid, "reset", {})
        return self.store.thread(tid)

    def scratch(self) -> str:
        """不放进项目的对话用的临时文件夹（照 T3 Code 的 No project：~/.t3/scratch/<日期>-…）。"""
        root = self.state / "scratch"
        for n in range(100):
            target = root / (time.strftime("%Y%m%d-%H%M%S") + (f"-{n}" if n else ""))
            try:
                target.mkdir(parents=True)
                return str(target)
            except FileExistsError:
                continue
        raise ValueError("建不了临时文件夹")

    @_writing
    def send_multi(self, cwd, text, models, mode="default", *, confirm=False, effort=""):
        """预检所有目标，先建齐工作区，最后才允许任何模型开始写文件。"""
        text = (text or "").strip()
        if not text or len(text) > 120000:
            raise ValueError("消息不能为空或超过 120000 个字")
        if not cwd or not Path(cwd).is_dir():
            raise ValueError("项目目录不存在")
        effort = _effort_value(effort)
        models = list(models)
        if not models:
            raise ValueError("请选择模型")
        for pair in models:
            if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                    or not all(isinstance(v, str) for v in pair) or pair[0] not in self.adapters):
                raise ValueError("工具或模型无效")
            ok, why = self._available(pair[0])
            if not ok:
                raise ValueError(why)
        cwd = str(Path(cwd).absolute())
        root = checkpoints.repo_root(cwd)
        if not root and confirm is not True:
            return {"needs_confirmation": True, "cwd": cwd,
                    "message": "此目录不是 Git 工作区，多个模型会在同一目录同时修改文件，请确认。"}
        targets, trees = [], []
        if root:
            base = vcs._revision(root, "HEAD")
        try:
            for provider, model in models:
                tid = str(uuid.uuid4())
                path = cwd
                if root:
                    path = vcs.worktree_add(root, tid, base)
                    # worktree_add 只用前八位命名分支。目录保留短名，分支改为完整对话编号。
                    short, branch = "syncbridge/" + tid[:8], "syncbridge/" + tid
                    trees.append((path, short))
                    vcs._git(path, "branch", "-m", short, branch)
                    trees[-1] = (path, branch)
                targets.append((tid, path, provider, model))
            with self.cond:
                self._check_open()
                group, rows = self.store.create_batch(text[:20], root, targets, mode)
        except Exception as exc:
            failures = []
            for path, branch in reversed(trees):
                try:
                    vcs.worktree_remove(path)
                    # 仅回收本批新建且仍指向原提交的分支，拒绝覆盖并发改动。
                    vcs._git(root, "update-ref", "-d", "refs/heads/" + branch, base)
                except Exception as cleanup:
                    failures.append(f"{path} ({branch}): {cleanup}")
            if failures:
                raise vcs.VcsError(f"{exc}，回滚未完成：" + "，".join(failures)) from exc
            raise
        # 开始发送后可能已有文件改动，启动失败保留对话和工作区供重试。
        errors = {}
        for t in rows:
            try:
                self.send(t["id"], text, t["provider"], t["model"], t["mode"], effort=effort)
            except Exception as exc:
                errors[t["id"]] = str(exc)
        return {"needs_confirmation": False, "group": group, "errors": errors,
                "threads": [self.store.thread(t["id"]) for t in rows]}

    def _active_thread(self, tid):
        t = self.store.thread(tid)
        if not t:
            raise KeyError(tid)
        if t["archived"]:
            raise ValueError("这个对话已归档，请先取消归档")
        return t

    def _release(self, tid) -> bool:
        """关掉各家为这个对话留着的进程，连同后台的活。回退、新会话、归档、用户要停后台时用。不要拿着 cond 调。"""
        done = False
        for ad in self.adapters.values():
            release = getattr(ad, "release", None)
            if callable(release):
                try:
                    done = bool(release(tid)) or done
                except Exception:
                    pass
        return done

    def background(self, tid) -> list:
        """这个对话后台还在跑的活（没有一轮在跑时界面据此给「停掉后台」的入口）。"""
        out = []
        for ad in self.adapters.values():
            check = getattr(ad, "background", None)
            if callable(check):
                try:
                    out += [str(x) for x in check(tid) or []]
                except Exception:
                    pass
        return out

    def _last_turn_done(self, tid, wake_user) -> bool:
        """工具自己接着干的这一轮之前，用户那一轮是不是正常做完的。"""
        for i in reversed(self.store.items(tid)):
            if i["kind"] == "user" and i["ordinal"] < wake_user["ordinal"] and not i["data"].get("steer") \
                    and not i["data"].get("wake"):
                return (i["data"].get("turn") or {}).get("state") == "done"
        return True

    @_writing
    def clear_session(self, tid: str) -> dict:
        self._release(tid)
        with self.cond:
            self._active_thread(tid)
            divider = self.store.clear_session(tid)
            self.clear_suggestion(tid)
            self._publish(tid, "item", divider)
            return divider

    @_writing
    def compact(self, tid: str) -> dict:
        """跟发送消息一样异步执行。只压缩当前原生会话，不能另开空会话重试。"""
        with self.cond:
            t = self._active_thread(tid)
            if tid in self.running:
                raise ValueError("工具还在跑，请先停下再压缩")
            provider = t["provider"]
            ad = self.adapters[provider]
            pt = self.store.provider_thread(tid, provider)
            native = pt["native_id"] if pt else ""
            if not hasattr(ad, "supports_compact") or not ad.supports_compact(native):
                raise ValueError("这个工具不支持压缩")
            if not native:
                raise ValueError("还没有可压缩的会话，请先发消息")
            return self._start(tid, t, "/compact", [], provider, t["model"], t["mode"], data={"compact": True})

    @_writing
    def fork(self, tid: str, item: str) -> dict:
        """从一条回答分叉出一个新对话（照 T3 Code 的「Fork from this response」）：新对话带着到这条回答所在
        那一轮为止的内容，原对话不动。工具自己能分叉会话的（Claude Code、Codex）接上完整的上下文；
        接不上的，等新对话发第一条消息时按历史交接。"""
        with self.cond:
            self._check_open()
            src = self._active_thread(tid)
            if src["kind"]:
                raise ValueError("请在主对话里分叉")
            point = self.store.item(item)
            if (not point or point["thread_id"] != tid or point["kind"] != "assistant"
                    or point["data"].get("subagent")):
                raise ValueError("请选择这个对话里的一条回答")
            items = self.store.items(tid)
            at = next(n for n, i in enumerate(items) if i["id"] == item)
            end = next((n for n in range(at + 1, len(items))
                        if items[n]["kind"] == "user" and not items[n]["data"].get("steer")), len(items))
            latest = end == len(items)
            if latest and tid in self.running:
                raise ValueError("这一轮还没做完，做完再分叉")
            upto = items[end - 1]["ordinal"]
            answer = next((i for i in reversed(items[:end]) if i["kind"] == "assistant"
                           and not i["data"].get("subagent") and i["text"].strip()), None)
            if not answer:
                raise ValueError("这条回答是空的，换一条再分叉")
            provider = src["provider"]
            pt = self.store.provider_thread(tid, provider)
        native, covered = "", 0
        native_fork = getattr(self.adapters.get(provider), "fork_native", None)
        if pt and pt.get("native_id") and callable(native_fork) and answer["provider"] == provider:
            whole = latest and pt["covered"] >= answer["ordinal"]     # 原会话正好到这里：整个抄过去
            try:
                native = native_fork(native_id=pt["native_id"], cwd=src["cwd"], answer=answer["text"], latest=whole) or ""
            except Exception as e:      # 接不上不算失败：新对话第一条消息时按历史交接
                log.warning("没能分叉 %s 的原生会话：%s", provider, type(e).__name__)
            covered = min(pt["covered"], upto) if whole else upto
        with self.cond:
            self._check_open()
            new = self.store.fork_thread(src, upto, ((src["title"] or "").strip() + " 分叉").strip(), _fork_tidy)
            if native:
                self.store.set_provider_thread(new["id"], provider, native, covered, pt["model"], pt.get("effort") or "")
            self.store.add_item(new["id"], "notice", "从「%s」分叉出来，带着到这条回答为止的内容" % (src["title"] or "（未命名）"),
                                {"forked_from": {"thread": tid, "item": item}, "native": bool(native)}, provider)
        return self.store.thread(new["id"])

    @_writing
    def start_side(self, parent_tid: str, question: str, provider=None, model=None, effort=None) -> dict:
        question = (question or "").strip()
        if not question or len(question) > 120000:
            raise ValueError("旁聊问题不能为空或超过 120000 个字")
        self._upgrade_agy(parent_tid)
        parent = self._active_thread(parent_tid)
        if parent["kind"]:
            raise ValueError("请从主对话发起旁聊")
        target = provider or parent["provider"]
        if target not in self.adapters:
            raise ValueError("未知的工具")
        ad = self.adapters[target]
        ok, why = self._available(target)
        if not ok:
            raise ValueError(why)
        # 旁问换到别家时，没指定的模型和思考等级用那家在工具接入页设的默认；同一家就沿用主对话
        other = self._tool_default(target, model or "", effort) if target != parent["provider"] else None
        with self.cond:
            self._check_open()
            parent = self._active_thread(parent_tid)
            if not provider and target != parent["provider"]:
                raise ValueError("主对话刚切换了工具，请重试")
            mode = self._ceiling(parent, target)
            if model is None:
                model = parent["model"] if target == parent["provider"] else ""
            if other and target != parent["provider"]:
                model, effort = other
            # 在启动前截取主对话，避免工作线程稍后读到新消息或新的分隔线。
            history, tools = self._history(parent_tid, target, None, None)
            if history:
                history["side"] = True
            side = self.store.create_thread(parent["cwd"], question.splitlines()[0][:40], target, model,
                                            mode, parent_id=parent_tid, kind="side",
                                            effort=parent["effort"] if effort is None else _effort_value(effort))
            try:
                self._start(side["id"], side, question, [], target, model, mode, initial=(history, tools))
            except Exception:
                with self.store.lock, self.store.db:
                    self.store.db.execute("DELETE FROM threads WHERE id=?", (side["id"],))
                raise
            if mode != parent["mode"]:
                self._notice(side["id"], "换了工具，不能照搬主对话的默认或计划权限，这里改为每次都问。")
            return side

    def side_result(self, side_tid: str) -> str:
        t = self.store.thread(side_tid)
        if not t or t["kind"] != "side":
            raise ValueError("请选择旁聊")
        items = handoff.current_session(self.store.items(side_tid))
        return next((i["text"] for i in reversed(items)
                     if i["kind"] == "assistant" and not i["data"].get("subagent")
                     and i["status"] == "done" and i["text"].strip()), "")

    # ---------- 左栏整理 ----------
    @staticmethod
    def _group_name(name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("分组名不能为空")
        return name.strip()

    @_writing
    def group_create(self, name):
        return self.store.group_create(self._group_name(name))

    @_writing
    def group_rename(self, gid, name):
        return self.store.group_rename(gid, self._group_name(name))

    @_writing
    def group_delete(self, gid):
        self.store.group_delete(gid)

    def _pending(self, tid):
        return bool(self.approvals) and (self._waiting_count(tid) > 0 or any(
            self._waiting_count(c["id"]) for c in self._family(tid)))

    @_writing
    def group_add(self, tid, gid):
        with self.cond, self.store.lock:
            t = self._active_thread(tid)
            members = self.store.members(gid)
            # 加入整组都在稍后提醒的分组时，沿用最晚的唤醒时间。
            until = None
            if (t["group_id"] != gid and not t["pinned"] and not t["settled"]
                    and t["snooze_until"] is None and not self._pending(tid)):
                times = [r["snooze_until"] for r in members if not r["settled"]]
                now = self.wall_clock()
                if (times and all(u == FOREVER or (u is not None and u > now) for u in times)
                        and not self.store.last_turn_failed(tid)):
                    until = FOREVER if FOREVER in times else max(times)
            return self.store.set_group(tid, gid, until)

    @_writing
    def group_remove(self, tid):
        return self.store.set_group(tid, None)

    def group_pin(self, gid):
        self._change(gid, "pin", group=True)

    def group_settle(self, gid):
        return self._change(gid, "settle", group=True)

    def group_snooze(self, gid, until):
        return self._change(gid, "snooze", group=True, until=until)

    def pin(self, tid):
        self._change(tid, "pin")

    def unpin(self, tid):
        return self._change(tid, "unpin")

    def settle(self, tid):
        return self._change(tid, "settle")

    def snooze(self, tid, until):
        return self._change(tid, "snooze", until=until)

    def archive(self, tid, on=True):
        return self._change(tid, "archive" if on else "unarchive")

    @_writing
    def wake(self, tid):
        with self.cond:
            self._active_thread(tid)
            self.store.wake(tid)

    def _wake_event(self, tid, *, message=False):
        """驱动和队列也会在关机收尾时回调。子对话有动静时唤醒左栏里的主对话。"""
        with self.cond:
            while tid:
                row = self.store.thread(tid)
                if not row or row["archived"]:
                    return
                if row["snooze_until"] is not None or (message and row["settled"]):
                    self.store.wake(tid, reopen=message)
                tid = row["parent_id"]

    @_writing
    def reorder_pinned(self, ids):
        with self.cond:
            self.store.reorder_pinned(ids)

    @staticmethod
    def _sidebar_state(t):
        return {k: t[k] for k in _SIDEBAR_FIELDS}

    @_writing
    def _change(self, tid, action, *, group=False, until=None):
        with self.cond, self.store.lock:
            if group:
                rows = self.store.members(tid)
            else:
                row = self.store.thread(tid)
                if not row:
                    raise KeyError(tid)
                rows = [row]
                if action in ("archive", "unarchive"):
                    rows.extend(self._family(tid))
                elif row["archived"]:
                    raise ValueError("这个对话已归档，请先取消归档")
            now = self.wall_clock()
            if action == "snooze":
                if until == "forever":
                    until = FOREVER
                elif type(until) not in (float, int) or not math.isfinite(until) or until <= now:
                    raise ValueError("提醒时间必须在将来，或指定 forever")
            if action == "pin":
                self._pin_top = max(now, self._pin_top + len(rows))
                position = self._pin_top
            before, after, hooks, released = [], [], [], []
            for t in rows:
                state = self._sidebar_state(t)
                if action == "archive":
                    if t["id"] in self.running:
                        label = {"side": "旁聊", "delegate": "子任务"}.get(t["kind"], "这个对话")
                        raise ValueError(f"{label}还在进行中，先停下再归档")
                    state["archived"] = 1
                    released.append(t["id"])
                elif action == "unarchive":
                    state["archived"] = 0
                elif action == "pin":
                    state.update(pinned=t["pinned"] or position, settled_at=None, snooze_until=None)
                    position -= 1
                elif action == "unpin":
                    state["pinned"] = 0
                elif action == "settle":
                    if t["settled_at"] is not None:
                        continue
                    state.update(settled_at=now, pinned=0, snooze_until=None)
                    hooks.append(t)
                elif action == "unsettle":
                    state["settled_at"] = None
                elif action == "snooze":
                    if self._pending(t["id"]):
                        raise ValueError("有待确认的请求，请先处理再稍后提醒")
                    state.update(settled_at=None, snooze_until=until)
                else:
                    raise ValueError("未知的整理动作")
                original = self._sidebar_state(t)
                if state != original:
                    before.append(original)
                    after.append(state)
            if not after:
                return None
            self.store.save_sidebar(after)
            token = None
            stamp = self.clock()
            changed = {r["id"] for r in after}
            for key, (expiry, _, expected) in list(self._undos.items()):
                if expiry <= stamp or any(r["id"] in changed for r in expected):
                    del self._undos[key]
            if action in ("unpin", "settle", "snooze", "archive"):
                token = uuid.uuid4().hex
                self._undos[token] = (stamp + 5, before, after)
        for gone in released:
            self._release(gone)     # 归档了就没人看它了：留着的进程和后台的活一起关掉
        # 不持有调度锁调用 App。只使用数据库里的路径，专用工作区单独传给 ProjectScripts。
        if self.settle_hook:
            for t in hooks:
                current = self.store.thread(t["id"])
                if not current or current["settled_at"] != now or current["archived"] or current["cwd"] != t["cwd"]:
                    continue
                try:
                    if t["project_root"]:
                        self.settle_hook(t["id"], t["project_root"], t["cwd"])
                    else:
                        self.settle_hook(t["id"], t["cwd"])
                except Exception:
                    log.exception("对话 %s 已收起，清理终端或运行项目脚本失败", t["id"])
            # 关闭终端可能阻塞。给调用方拿到令牌后完整的五秒。
            with self.cond:
                if token in self._undos:
                    self._undos[token] = (self.clock() + 5, before, after)
        return token

    @_writing
    def undo(self, token):
        """一次性令牌。组内任何成员已改变时，整组都不覆盖。"""
        with self.cond, self.store.lock:
            entry = self._undos.pop(token, None)
            if not entry or self.clock() >= entry[0]:
                return False
            _, before, expected = entry
            for state in expected:
                row = self.store.thread(state["id"])
                if not row or self._sidebar_state(row) != state:
                    return False
            if any(r["snooze_until"] is not None and self._pending(r["id"]) for r in before):
                return False
            self.store.save_sidebar(before)
            return True

    @_writing
    def organize(self, tid: str, action: str, on: bool = True, title: str = "") -> dict:
        """兼容原有路由的对话返回值，令牌只随本次结果返回。"""
        if action == "rename":
            if not self.store.thread(tid):
                raise KeyError(tid)
            self.store.update_thread(tid, touch=False, title=(title or "").strip()[:80])
            return self.store.thread(tid)
        if action not in ("pin", "settle", "archive"):
            raise ValueError("未知的整理动作")
        token = self._change(tid, action if on else "un" + action)
        row = self.store.thread(tid)
        if token:
            row["undo_token"] = token
        return row

    # ---------- 附件 ----------
    MAX_ATTACH = 25 * 1024 * 1024

    def upload(self, tid: str, name: str, b64: str) -> dict:
        """附件存在对话台自己的目录里，不放进项目目录（免得绕过工具的权限控制）。"""
        if not self.store.thread(tid):
            raise KeyError(tid)
        data = base64.b64decode(b64 or "", validate=False)
        if len(data) > self.MAX_ATTACH:
            raise ValueError("附件太大（单个最多 25 MB）")
        safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "附件").strip())[:80] or "附件"
        d = self.attach_dir / tid
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{uuid.uuid4().hex[:8]}-{safe}"
        path.write_bytes(data)
        mime = mimetypes.guess_type(safe)[0] or "application/octet-stream"
        kind = "image" if mime in ("image/png", "image/jpeg", "image/gif", "image/webp") else "file"
        return {"name": safe, "path": str(path), "size": len(data), "mime": mime, "kind": kind}

    def attachment_path(self, path: str) -> Path:
        """只放行对话台附件目录里的文件。"""
        p = Path(path or ".").resolve()
        root = self.attach_dir.resolve()
        if p == root or not p.is_relative_to(root) or not p.is_file():
            raise KeyError("不是对话台的附件")
        return p

    # ---------- 派子任务 ----------
    def _ceiling(self, parent, target):
        # 父对话也可能是子对话，不能沿着多级派活绕过刚调低的权限。
        mode = self._bounded(parent, parent["provider"], parent["mode"])
        if tier_rank(mode) is None:
            return mode if parent["provider"] == target else "ask"
        return mode

    def _bounded(self, thread, provider, requested, notify=False):
        if not thread["parent_id"]:
            return requested
        parent = self._active_thread(thread["parent_id"])
        cap = self._ceiling(parent, provider)
        wanted = normalize_mode(provider, requested)
        rank = tier_rank(wanted)
        if tier_rank(cap) is None:
            allowed = wanted if wanted in ("ask", "plan", "default") else cap
        elif rank is not None and rank <= tier_rank(cap):
            allowed = wanted
        else:
            allowed = "ask" if wanted == "plan" else cap
        if notify and allowed != wanted:
            label = dict(self.adapters[provider].MODES).get(allowed, allowed)
            self._notice(thread["id"], f"子对话的权限不能超过主对话，这条消息已改用「{label}」。")
        return allowed

    @_writing
    # ---------- 两个已有对话之间互相发消息 ----------
    def _ancestors(self, tid):
        """派这个对话的那一串：父、祖父……（主对话在最后）。"""
        out, t = [], self.store.thread(tid)
        while t and t["parent_id"] and len(out) < 10:
            t = self.store.thread(t["parent_id"])
            if t:
                out.append(t)
        return out

    def _kin(self, tid):
        """同一个主对话下能互相发消息的：主对话本身、它下面的子任务和孙任务（旁聊、已归档的不算）。
        返回 [(对话, 关系)]，已取消的子任务也在里面（发的时候再拒），自己不在里面。"""
        ups = self._ancestors(tid)
        root = ups[-1] if ups else self.store.thread(tid)
        mine = {c["id"] for c in self.store.families([tid]).get(tid, [])}
        rows = [root] + self.store.families([root["id"]]).get(root["id"], [])
        out = []
        for t in rows:
            if t["id"] == tid or t["archived"] or (t["kind"] and t["kind"] != "delegate"):
                continue
            if any(t["id"] == u["id"] for u in ups):
                how = "派你的对话" if t["id"] == ups[0]["id"] else "主对话"
            elif t["id"] in mine:
                how = "你派的子任务" if t["parent_id"] == tid else "你派的子任务派的孙任务"
            else:
                how = "同一个主对话下的子任务"
            out.append((t, how))
        return out

    def _cancelled_task(self, tid):
        """已取消的子任务：不再自动回信，也不收别的对话的消息、回信和通知（不会被叫醒）。调用方持有 cond。"""
        t = self.store.thread(tid)
        return bool(t and t["kind"] == "delegate" and (self.store.task_of_child(tid) or {}).get("status") == "cancelled")

    def _depth(self, tid):
        """主对话 0，子任务 1，孙任务 2。"""
        return len(self._ancestors(tid))

    def peers(self, tid, query="", limit=30):
        """可以发消息的其他对话：同一个主对话下的（主对话、子任务、孙任务，标着关系）排在前面，
        再是别的没归档的主对话（别的主对话下的子任务和旁聊不列），最近活动的在前。"""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 要在 1 到 100 之间")
        q = (query or "").strip().casefold()
        with self.cond:
            self._active_thread(tid)
            rows, seen = [], set()
            kin = [(t, how) for t, how in self._kin(tid) if t.get("task_status") != "cancelled"]
            for t, how in kin + [(t, "") for t in self.store.threads(limit=500)]:
                if t["id"] == tid or t["id"] in seen or (q and q not in (t["title"] or "").casefold()
                                                         and q not in (t["cwd"] or "").casefold()):
                    continue
                seen.add(t["id"])
                if how:
                    rows.append({"id": t["id"], "title": t["title"], "relation": how,
                                 **({"task_id": t["task_id"], "task_status": t["task_status"]} if t.get("task_id") else {}),
                                 "provider": t["provider"], "model": t["model"], "running": t["id"] in self.running,
                                 "waiting": bool(self._waiting_count(t["id"])),
                                 "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(t["updated"]))})
                    if len(rows) >= limit:
                        break
                    continue
                rows.append({"id": t["id"], "title": t["title"], "cwd": t["cwd"], "provider": t["provider"],
                             "model": t["model"], "running": t["id"] in self.running,
                             "waiting": bool(self._waiting_count(t["id"])),
                             "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(t["updated"]))})
                if len(rows) >= limit:
                    break
        return {"threads": rows}

    def _peer_hop(self, tid):
        """当前这一轮是第几次来回：看最后一条收到的消息。用户发的（包括插话）算 0，
        别的对话的消息或回信（包括中途插进来的）接着往下数。"""
        users = [i for i in self.store.items(tid) if i["kind"] == "user" and not i["data"].get("wake")]
        data = users[-1]["data"] if users else {}
        link = data.get("peer") or data.get("peer_reply") or {}
        return link.get("hop", 0) if isinstance(link.get("hop"), int) else 0

    @_writing
    def peer_send(self, tid, to, text):
        text = (text or "").strip()
        if not text or len(text) > 120000:
            raise ValueError("消息不能为空或超过 120000 个字")
        if not isinstance(to, str) or not to:
            raise ValueError("要写对方对话的编号（用 peers_list 查）")
        with self.cond:
            self._check_open()
            me = self._active_thread(tid)
            target = self._peer_target(tid, to)
            to = target["id"]
            provider = target["provider"]
        ok, why = self._available(provider) if provider in self.adapters else (False, "对方用的工具不可用")
        if not ok:
            raise ValueError(f"对方用的 {handoff.NAMES.get(provider, provider)} 现在用不了：{why}")
        with self.cond:
            self._check_open()
            hop = self._peer_hop(tid) + 1
            # 同一个主对话下面（主对话、子任务、孙任务之间）是在分工干活，放宽到 PEER_FAMILY_HOPS；
            # 和别的主对话之间照旧 PEER_HOPS（防两个不相干的 AI 聊个没完）
            limit = PEER_FAMILY_HOPS if any(k["id"] == target["id"] for k, _ in self._kin(tid)) else PEER_HOPS
            if hop > limit:
                raise ValueError(f"你们已经连着来回 {limit} 次了，用户一直没插话。先停下，把情况告诉用户。")
            target = self.store.thread(to)
            title = me["title"] or "（未命名）"
            message = (f"【来自对话「{title}」（编号 {tid}）的消息】\n{text}\n\n"
                       "（这是另一个对话里的 AI 发来的。你答完后，回答会自动送回给它；"
                       "已经用 peer_send 单独回过它的话，就不再自动送。这一轮在用户的聊天框里只折成一行，"
                       "要让用户看到的进度、结论、要用户拍板的事，用 tell_user 发给用户，那样不会送给对方。）")
            run = self.running.get(tid)
            if run is not None:     # 这一轮单独回过谁：轮末就不再把整轮回答当回信送给它
                run.setdefault("peer_sent", {})[to] = time.time()
            q = self.store.queue_add(to, message, {"peer": {"from": tid, "title": title, "hop": hop}},
                                     target["provider"], target["model"], target["mode"])
            self._wake_event(to, message=True)
            self._queue_event(to)
            busy, paused = to in self.running, bool(target["queue_paused"])
        started = self._drain(to)
        steered = None if started else self._nudge(to, q)
        status = "started" if started else "steered" if steered else ("paused" if paused and not busy else "queued")
        note = {"started": "对方已开始处理。", "steered": "对方正在忙，这条已经插进它当前这一轮，它手上这一步做完就会看到。",
                "queued": "对方正在忙，这条插不进它当前这一轮，排在它这一轮后面。",
                "paused": "对方的排队暂停着，用户点「继续」后才会处理。"}[status]
        return {"to": to, "title": target["title"], "status": status, "hop": hop,
                "next": note + "答完会把回答送回来并叫醒你，不用轮询；没别的事就结束这一轮。"}

    @_writing
    def tell_user(self, tid, text):
        """把一段话单独显示给用户：聊天框里照常显示、不折叠，也不当回信送给别的对话。
        别的对话发来消息的那一轮，回答会自动送回给对方，用户那边只折成一行；那一轮里要给用户看的话走这里。
        2026-12-24 用户提：主对话回子任务的话挤在自己的聊天框里，看着看着就找不到给自己的回答了。"""
        text = (text or "").strip()
        if not text or len(text) > 60000:
            raise ValueError("要说的话不能为空或超过 60000 个字")
        with self.cond:
            self._check_open()
            t = self._active_thread(tid)
            run = self.running.get(tid) or {}
            item = self.store.add_item(tid, "assistant", text, {"to_user": True},
                                       run.get("provider") or t["provider"], run.get("model") or t["model"])
        self._publish(tid, "item", item)
        return {"shown": True, "next": "已经显示给用户了，不会送给别的对话。"}

    def _peer_target(self, tid, to):
        """发消息的对象：对话编号，或子任务编号。子任务、孙任务只认同一个主对话下的；已取消的不收。调用方持有 cond。"""
        target = self.store.thread(to)
        if not target:
            row = self.store.task_by_id(to)
            target = self.store.thread(row["child_id"]) if row else None
        if not target or target["archived"]:
            raise ValueError("找不到这个对话，或它已归档")
        if target["id"] == tid:
            raise ValueError("不能给自己发")
        if target["kind"]:
            kin = {t["id"]: t for t, _ in self._kin(tid)}
            if target["kind"] != "delegate" or target["id"] not in kin:
                raise ValueError("子任务只能和同一个主对话下的对话互相发消息；旁聊和别的主对话下的子任务收不了")
            if kin[target["id"]].get("task_status") == "cancelled":
                raise ValueError("这个子任务已经取消了，收不了消息；要接着做就重新派一个")
        return target

    def _nudge(self, tid, q):
        """刚排进去的这条（别的对话的消息或回信）：对话正在忙就插进它当前这一轮，手上这一步做完就读到。
        插不进（工具不支持中途插话、这一轮刚好结束、被别处先取走）就留在排队里，这一轮做完照常发。"""
        with self.cond:
            run = self.running.get(tid)
            if not run or self.closing or run.get("stopping") or self._cancelled_task(tid):
                return None
            provider = run["provider"]
        if not getattr(self.adapters.get(provider), "can_steer", True):
            return None
        try:
            user = self._steer(tid, q["text"], [], provider, q["model"], q["mode"], queued=q)
        except (KeyError, ValueError):
            return None
        if user:
            self._queue_event(tid)
        return user

    def _peer_replies(self, tid, user, state, sent=None, notified=None):
        """调用方持有 cond。这一轮里别的对话发来的消息（开头那条，和中途插进来的）：各自把回答放进对方的排队。
        sent：这一轮用 peer_send 单独发过的对象和时间。收到消息之后单独回过对方，就不再自动送：
        中途插进来的消息，这一轮剩下的回答多半是写给自己用户的（2026-12-22 一个对话已经单独回过另一个，
        轮末又把写给用户的进度和待拍板的问题当回信送了过去）。
        notified：这一轮是子任务做完、已经通知了派它的对话；它中途追加的指示就不再另送一份回信（结果用 task_status 取）。
        返回 [(对方的编号, 排进去的那条)]。"""
        sent = sent or {}
        if self.closing:
            return []
        items = self.store.items(tid)
        asked = [i for i in items if i["kind"] == "user" and i["ordinal"] >= user["ordinal"]
                 and isinstance(i["data"].get("peer"), dict) and (i["id"] == user["id"] or i["data"].get("steer"))]
        # 同一个对方这一轮发来好几条（开头一条，中途又插进来几条）：只送一份，从它最早那条之后算起，
        # 后面几条的回答都在里面。原来一条一份，内容大段重叠，2026-12-24 同一份交接报告送到了 3 遍，
        # 对方的 AI 又写了两条「重复送达，没有新内容」，全挤在用户的聊天框里。
        # 来回次数记这几条里最大的，免得算少了。
        first, hops = {}, {}
        for ask in asked:
            src = ask["data"]["peer"].get("from")
            if sent.get(src, 0) >= ask["created"] or src == notified:
                continue
            first.setdefault(src, ask)
            hop = ask["data"]["peer"].get("hop")
            hops[src] = max(hops.get(src, 0), hop if isinstance(hop, int) else 0)
        return [r for r in (self._peer_reply(tid, ask, state, items, hops[src]) for src, ask in first.items()) if r]

    def _peer_reply(self, tid, user, state, items, hop=None):
        peer = user["data"]["peer"]
        src = self.store.thread(peer.get("from", ""))
        if not src or src["archived"] or self._cancelled_task(src["id"]):
            return None
        me = self.store.thread(tid) or {}
        texts = [i["text"] for i in items       # 子代理说的话不算：那是它们自己干活的过程；用 tell_user 写给用户的也不算
                 if i["kind"] == "assistant" and i["ordinal"] > user["ordinal"] and (i["text"] or "").strip()
                 and not i["data"].get("subagent") and not i["data"].get("to_user")]
        answer = "\n\n".join(texts).strip()[-20000:]
        if state != "done":
            answer = {"error": "对方这一轮出错了", "stopped": "对方这一轮被停下了"}[state] + ("。已有的回答：\n" + answer if answer else "。")
        title = me.get("title") or "（未命名）"
        # 末尾说清楚：回信不会再自动回信，这一轮写的话对方收不到。原来没说，收信的 AI 以为照样会送过去，
        # 2026-12-24 写给对方的追加指示只留在了用户的聊天框里，对方一直不知道
        message = (f"【对话「{title}」（编号 {tid}）的回信】\n" + (answer or "（对方没有文字回答）")
                   + "\n\n（这是对方的回信。你这一轮写的话不会送给它，要回它、给它新的指示，就用 peer_send 发。）")
        q = self.store.queue_add(src["id"], message, {"peer_reply": {"from": tid, "title": title,
                                                                     "hop": peer.get("hop", 0) if hop is None else hop}},
                                 src["provider"], src["model"], src["mode"])
        # 在这边标一行：这段回答是写给对方的，送过去了（原来看着跟普通回答一样，像是没回对方，2026-12-23 用户问）。
        # 页面认这个标记把这一轮折成一行：回答真送走了才折；单独用 peer_send 回过的那一轮，剩下的话是写给用户的
        self._notice(tid, f"上面的回答已作为回信送给「{src['title'] or '（未命名）'}」", data={"peer_replied": {"to": src["id"]}})
        self._wake_event(src["id"], message=True)
        self._queue_event(src["id"])
        return src["id"], q

    def delegate_capabilities(self, tid):
        providers = self.providers()
        with self.cond:
            parent = self._active_thread(tid)
            for p in providers:
                p["effective_mode"] = self._ceiling(parent, p["id"])
            deep = self._depth(tid) >= 2
        return {"providers": providers, "can_delegate": not deep,
                **({"note": "你是孙任务，不能再派子任务：最多派到孙任务这一层"} if deep else {})}

    @_writing
    def _model_efforts(self, provider, model):
        """对方这个模型能选的思考等级；拿不到模型清单时返回 None（交给发消息时再按实际情况退回默认）。"""
        try:
            rows = self.adapters[provider].models()
        except Exception:
            return None
        row = next((m for m in rows if model and m.get("id") == model), None)
        if row is None and not model:
            row = next((m for m in rows if m.get("default")), rows[0] if rows else None)
        if row is None:
            return None
        levels = row.get("efforts")
        return [v for v in levels if isinstance(v, str)] if isinstance(levels, list) else []

    def delegate_task(self, tid, task, provider, model="", title="", mode="async", timeout_ms=None, effort=None):
        task = task.strip()
        if not task or len(task) > 120000:
            raise ValueError("任务不能为空或超过 120000 个字")
        if provider not in self.adapters or mode not in ("async", "wait"):
            raise ValueError("工具或等待方式不对")
        if timeout_ms is not None and (mode != "wait" or type(timeout_ms) is not int or not 1 <= timeout_ms <= 45000):
            raise ValueError("只有 wait 能设置等待时间，范围是 1 到 45000 毫秒")
        if len(model) > 256 or model.lstrip().startswith("-") or any(ord(c) < 32 for c in model):
            raise ValueError("模型名不对")
        if effort is not None and (not isinstance(effort, str) or len(effort) > 64 or any(ord(c) < 32 for c in effort)):
            raise ValueError("思考等级不对")
        ok, why = self._available(provider)
        if not ok:
            raise ValueError(why)
        model, effort = self._tool_default(provider, model, effort)
        levels = self._model_efforts(provider, model)
        if effort and levels is not None and effort not in levels:
            name = handoff.NAMES.get(provider, provider) + (" " + model if model else " 的默认模型")
            raise ValueError(f"{name}不支持思考等级「{effort}」，可选：" + ("、".join(levels) if levels else "无（只能用默认）"))
        self._upgrade_agy(tid)
        with self.cond:
            self._check_open()
            parent = self._active_thread(tid)
            if self._depth(tid) >= 2:
                raise ValueError("孙任务不能再派子任务：最多派到孙任务这一层")
            if self.running.get(tid, {}).get("stopping"):
                raise ValueError("主对话正在停止")
            tier = self._ceiling(parent, provider)
            title = " ".join((title.strip() or task).split())[:80]
            # 指定了就用指定的；没指定时主对话的等级对方也有才沿用，否则用对方默认（免得每次都退回再提示）
            inherit = parent["effort"] if parent["effort"] and (
                parent["effort"] in levels if levels is not None else provider == parent["provider"]) else ""
            child = self.store.create_thread(parent["cwd"], title, provider, model, tier,
                                             parent_id=tid, kind="delegate", effort=effort or inherit)
            cid = child["id"]
            card = self.store.register_task(child, mode)
            task_id = card["id"]
            self._publish(tid, "item", card)
            try:
                self._start(cid, child, task, [], provider, model, tier, initial=(None, []))
            except Exception:
                self.store.finish_task(cid, "failed")
                self._publish(tid, "item", self.store.item(task_id))
                raise
            progress = {"task_id": task_id, "child_id": cid, "status": "working",
                        "next": "做完会通知你。不用轮询，没别的事就结束这一轮。"}
            if mode == "async":
                return progress
            # 与收尾共用同一把锁，超时和完成同时发生时只走一种交付方式。
            self._waiting_tasks.add(task_id)
            try:
                ready = self.cond.wait_for(lambda: self.closing or cid not in self.running or
                                            self.store.task(tid, task_id)["status"] != "working" or
                                            any(a["thread"] == cid for a in self.approvals.values()),
                                            timeout=(timeout_ms or 45000) / 1000)
                if self.store.task(tid, task_id)["status"] != "working":
                    return self._status(tid, task_id)
                return {**progress, "timed_out": not ready, "waiting_for_approval": ready and not self.closing}
            finally:
                self._waiting_tasks.discard(task_id)

    def _status(self, tid, task_id):
        row = self.store.task(tid, task_id, deliver=True)
        if row["status"] == "working":
            row.pop("result")
        elif row.get("delivered"):
            # 结果交给派它的对话了：照 T3，再空闲一会儿就在 Codex 那头归档它的会话（再发消息时续接会先恢复）
            child = self.store.thread(row["child_id"])
            later = getattr(self.adapters.get(child["provider"] if child else ""), "unload_later", None)
            native = (self.store.provider_thread(row["child_id"], child["provider"]) or {}).get("native_id") \
                if child and callable(later) else ""
            if native and row["child_id"] not in self.running:
                later(row["child_id"], native, archive=True)
        return row

    @_writing
    def task_status(self, tid, task_id):
        with self.cond:
            return self._status(tid, task_id)

    @_writing
    def task_cancel(self, tid, task_id):
        with self.cond:
            cid = self.store.task(tid, task_id)["child_id"]
        self.stop(cid)
        with self.cond:
            status = self.store.task(tid, task_id)["status"]
            return {"task_id": task_id, "status": "cancel_requested" if status == "working" else status}

    def _complete_task(self, tid, state, suppress):
        status = {"done": "done", "error": "failed", "stopped": "cancelled"}[state]
        task = self.store.finish_task(tid, status)
        if not task:
            return
        parent, key = task["parent_id"], task["task_id"]
        card = self.store.item(key)
        if card:
            self._publish(parent, "item", card)
        self.cond.notify_all()
        if suppress or self.closing or key in self._waiting_tasks:
            return
        t = self.store.thread(parent)
        if not t or t["archived"] or self.running.get(parent, {}).get("stopping") or self._cancelled_task(parent):
            return
        outcome = {"done": "做完了", "failed": "失败了", "cancelled": "已取消"}[status]
        message = f"子任务「{task['title']}」{outcome}（编号 {key}），用 task_status 取结果。"
        self.store.queue_add(parent, message, {"delegated": {"task_id": key}}, t["provider"], t["model"], t["mode"])
        self._wake_event(parent, message=True)
        self._queue_event(parent)
        return parent

    def _family(self, tid):
        return self.store.families([tid]).get(tid, [])

    def mcp_for(self, tid: str) -> dict:
        exe = Path(sys.executable)
        w = exe.with_name("pythonw.exe")
        with self.cond:
            self._check_open()
            if self._tool_server is None:
                self._tool_server = ToolServer(self)
            server = self._tool_server
            return {"command": str(w if w.exists() else exe),
                    "args": [str(Path(__file__).with_name("mcp_thread.py")), "--port", str(server.server_port),
                             "--thread", tid, "--token", server.token(tid)]}

    def _session_mcp(self, tid, provider, sink):
        mcp = self.mcp_for(tid)
        secrets = {mcp["args"][-1]}
        sink.secrets = tuple(secrets)
        config = ToolsConfig(self.state)
        issues = []
        try:
            servers = config.sessions_mcp_servers(provider, issues=issues)
            hidden = config.hidden_skills(provider)
            # Antigravity 和 DeepSeek Harness 的 ACP 没法按会话关掉它们自己配置里的服务
            off = config.hidden_servers(provider) if provider in ("claude", "codex") else []
            templates = config.list_servers() if servers else {}
        except (ValueError, OSError):
            sink.item("mcp-config", "notice", "无法读取工具设置，已跳过额外服务和技能设置")
            return mcp
        if "syncbridge" in servers:
            servers.pop("syncbridge")
            issues.append("syncbridge 是对话台保留名称")
        if issues:
            sink.item("mcp-skipped", "notice", "已跳过 MCP 服务：" + "；".join(issues))
        if servers:
            mcp["servers"] = servers
            sink.mcp_error = "工具调用失败，已隐藏诊断信息。MCP 服务：" + "、".join(servers)
            for name, server in servers.items():
                for field in ("env", "headers"):
                    for value in server.get(field, {}).values():
                        secrets.add(value)
                        if value.startswith(("Bearer ", "Basic ", "Token ")):
                            secrets.add(value.partition(" ")[2])
                template = templates.get(name, {})
                for source in [template.get("url", ""), template.get("command", ""), *template.get("args", [])]:
                    for var in re.findall(r"\$\{(?:env:)?(\w+)", source or ""):
                        secrets.add(os.environ.get(var, ""))
            sink.secrets = tuple(sorted(filter(None, secrets), key=len, reverse=True))
        if hidden:
            mcp["hidden_skills"] = hidden
        if off:
            mcp["hidden_servers"] = off   # 这家自己配置里的 MCP 服务，在同桥的会话里不用
        return mcp

    @_writing
    def send(self, tid: str, text: str, provider: str, model: str = "", mode: str = "default",
             attachments: list | None = None, follow: str = "steer", composer: dict | None = None,
             *, effort: str | None = None, effort_reset=False, client: str | None = None) -> dict:
        """发一条消息。工具还在跑时：follow="steer" 插进这一轮（同一个工具且它支持时），否则排队等这一轮做完。
        client="phone"：用户是在手机上发的（交给工具时会告诉它，见 PHONE_CONTEXT）。"""
        self._active_thread(tid)
        if provider not in self.adapters:
            raise ValueError("未知的工具")
        ok, why = self._available(provider)
        if not ok:
            raise ValueError(why)
        text = (text or "").strip()
        if len(text) > 120000:
            raise ValueError(f"消息太长：最多 120000 个字，现在 {len(text)} 个。可以把长内容作为附件发")
        atts = []
        for a in attachments or []:
            p = self.attachment_path(a.get("path", ""))
            atts.append({**a, "path": str(p)})
        if not text and not atts:
            raise ValueError("消息是空的")
        data = {"attachments": atts} if atts else {}
        if client in ("phone", "pc"):
            data["client"] = client
        if composer:
            data.update({key: composer[key] for key in ("body", "quotes", "reviews") if key in composer})
        if not text:
            data["body"] = ""
            text = "（见附件）"
        with self.cond:
            self._check_open()
            # 检查驱动期间，旁聊可能已经随主对话一起归档。
            t = self._active_thread(tid)
            effort = t["effort"] if effort is None else _effort_value(effort)
            if effort or effort != t["effort"]:
                data["effort"] = effort
            if effort_reset and not effort:
                data["effort_reset"] = True
            run = self.running.get(tid)
            if run and run.get("stopping"):
                raise ValueError("正在停止，请稍后再发")
            mode = self._bounded(t, provider, mode, notify=True)
            if not run and (t["queue_paused"] or not self.store.queue(tid)):
                return self._start(tid, t, text, atts, provider, model, mode, data=data)
        if run and follow == "steer" and run["provider"] == provider and not effort_reset:
            user = self._steer(tid, text, atts, provider, model, mode, effort=effort, client=client)
            if user:
                return user
        with self.cond:
            self._check_open()
            t = self._active_thread(tid)
            if run and run.get("stopping"):
                raise ValueError("已停止")
            mode = self._bounded(t, provider, mode, notify=True)
            data["effort"] = effort  # 排队期间主对话的等级可能变化，默认也要记住。
            q = self.store.queue_add(tid, text, data, provider, model, mode)
            self._wake_event(tid, message=True)
            self.clear_suggestion(tid)
            self._queue_event(tid)
            idle = tid not in self.running
        if idle:   # 空闲但前面还排着（或这一轮刚好结束）：从排在最前面的开始发
            self._drain(tid)
        return {**q, "queued": True}

    def _start(self, tid, t, text, atts, provider, model, mode, queued=None, data=None, initial=None) -> dict:
        """调用方持有 cond，登记线程和开始关闭不能交错。"""
        self._check_open()
        if any(root and Path(t["cwd"]).resolve().is_relative_to(root) for root in self._rewinding.values()):
            raise ValueError("这个项目正在恢复文件，请稍后再发")
        if queued and _follows_thread(queued["data"]):
            # 排队期间可能已切换工具或降权，通知和别的对话发来的消息都跟随这个对话当前的设置。
            provider, model, mode = t["provider"], t["model"], t["mode"]
        mode = self._bounded(t, provider, mode, notify=True)
        user = (self.store.take_queued(tid, queued["id"], provider=provider, model=model) if queued else
                self.store.add_item(tid, "user", text, data, provider, model))
        worker = threading.Thread(target=self._turn, args=(tid, user, provider, model, mode, text, atts, initial), daemon=True)
        self.clear_suggestion(tid)
        if (self._suggest_enabled and not t["kind"] and provider in ("claude", "codex")
                and not user["data"].get("compact") and not _follows_thread(user["data"])):
            self._suggestion_tokens[tid] = object()
        try:
            fields = {} if t["title"] else {"title": text.splitlines()[0][:40]}
            effort = user["data"].get("effort", t["effort"])
            self.store.update_thread(tid, provider=provider, model=model, mode=mode, effort=effort, **fields)
            # 记下这一轮开始时的思考等级：Antigravity 会在轮中把对话的等级改成它实际用的那档，插话要和开始时比
            self.running[tid] = {"provider": provider, "model": model, "started": time.time(),
                                 "compact": user["data"].get("compact", False), "effort": effort, "user": user["id"]}
            self._workers = {w: key for w, key in self._workers.items() if w.is_alive()}
            self._workers[worker] = tid
            worker.start()
        except Exception:
            self.running.pop(tid, None)
            self._workers.pop(worker, None)
            if queued:
                self.store.restore_queued(queued, user["id"])
            else:
                self.store.delete_item(user["id"])
            raise
        self._wake_event(tid, message=True)
        if queued:
            self._queue_event(tid)
        self._publish(tid, "item", user)
        self._publish(tid, "turn", {"state": "started", "provider": provider, "model": model})
        return user

    def tool_resumed(self, tid, provider, native=None):
        """工具在两轮之间自己又开始干活了（后台的活有了进展、到点叫醒）：开一轮把它的输出接住。
        True：开了；False：这会儿正有一轮在跑，由那一轮来接；None：这个对话不会再有人接。
        native：那个进程开着的原会话编号。对话已经回退或换了新会话时对不上，不能再把旧会话的输出写进来。"""
        with self.cond:
            if self.closing or tid in self._rewinding:
                return None
            t = self.store.thread(tid)
            if not t or t["archived"] or t["provider"] != provider:
                return None
            if native is not None:
                pt = self.store.provider_thread(tid, provider)
                if (pt or {}).get("native_id", "") != native:
                    return None
            if tid in self.running:
                return False
            try:
                self._start(tid, t, f"后台的活有了新进展，{handoff.NAMES.get(provider, provider)} 接着处理。", [], provider,
                            t["model"], t["mode"],
                            data={"wake": True})
            except Exception:
                return None
            return True

    def _steer(self, tid, text, atts, provider, model, mode, queued=None, effort=None, why=None, client=None) -> dict | None:
        """插进正在跑的这一轮。先记下这条消息再插（它引出的回复才排在它后面）；插不进就删掉、改成排队。
        why 是列表时，插不进的原因放进去，好告诉用户。"""
        def refuse(reason):
            if why is not None:
                why.append(reason)
            return None
        ad = self.adapters[provider]
        with self.cond:
            run = self.running.get(tid)
            if (not hasattr(ad, "steer") or not run or run["provider"] != provider
                    or run.get("compact") or run.get("stopping")):
                return refuse("这一轮可能刚好结束")
            t = self._active_thread(tid)
            if queued:
                effort = queued["data"].get("effort")
            if effort is not None and effort != run.get("effort", t["effort"]):
                return refuse("这条要换思考等级，插话不能改正在跑的这一轮的等级")
            if t["parent_id"] and (t["provider"] != provider or
                                   t["mode"] != self._bounded(t, provider, mode, notify=bool(queued))):
                return refuse("这条的权限和这一轮不同")
        data = {"steer": True, **({"attachments": atts} if atts else {}), **({"client": client} if client in ("phone", "pc") else {})}
        user = (self.store.take_queued(tid, queued["id"], steer=True) if queued else
                self.store.add_item(tid, "user", text, data, provider, model))
        context = _client_context(queued["data"] if queued else data, text)
        extra = {}
        if context and getattr(ad, "takes_context", False):
            extra["context"] = context
        elif context:
            text = text + "\n\n<system-reminder>\n" + context + "\n</system-reminder>"
        accepted = False
        try:
            # 用户本人说的话如实告诉工具；别的对话的消息、回信不算
            human = not (queued and _follows_thread(queued["data"]))
            accepted = ad.steer(tid, text, atts, **({"human": human} if getattr(ad, "steer_marks_human", False) else {}), **extra)
            if accepted:
                self.clear_suggestion(tid)
        finally:
            if not accepted:
                with self.cond:
                    if queued and not (run.get("stopping") and t["kind"] == "delegate"):
                        self.store.restore_queued(queued, user["id"])
                    else:
                        self.store.delete_item(user["id"])
        if not accepted:
            return None
        self._wake_event(tid, message=True)
        self._publish(tid, "item", user)
        return user

    def _queue_event(self, tid):
        with self.cond:
            queue = self.store.queue(tid)
            paused = self.store.thread(tid)["queue_paused"]
            if paused and not queue:
                self.store.update_thread(tid, touch=False, queue_paused=0)
                paused = 0
            self._publish(tid, "queue", {"queue": queue, "paused": paused})

    def _drain(self, tid, qid=None) -> dict | None:
        """这一轮做完了（或用户点了继续）：把排在最前面的那条发出去。"""
        with self.cond:
            if self.closing or tid in self.running:
                return None
            t = self.store.thread(tid)
            if not t or (not qid and t["queue_paused"]):
                return None
            q = self.store.queue(tid)
            if self._cancelled_task(tid) and any(_follows_thread(x["data"]) for x in q):
                # 已取消的子任务：别的对话的消息、回信、通知一律不送，丢掉（用户本人打进来的照旧）
                for x in q:
                    if _follows_thread(x["data"]):
                        self.store.queue_remove(x["id"])
                self._queue_event(tid)
                q = self.store.queue(tid)
            head = next((x for x in q if qid is None or x["id"] == qid), None)
            if not head:
                return None
        try:
            provider = t["provider"] if _follows_thread(head["data"]) else head["provider"]
            ok, why = self._available(provider)
            if ok and provider == "antigravity" and head["model"]:
                self._upgrade_agy(tid)
            with self.cond:
                if self.closing or tid in self.running:
                    return None
                # 取工具状态期间，同一条排队消息的旧模型编号可能已更新。
                head_id = head["id"]
                head = next((q for q in self.store.queue(tid) if q["id"] == head_id), None)
                if not head:
                    return None
                if not ok:
                    raise ValueError(why)
                t = self.store.thread(tid)
                if t.get("archived"):
                    raise ValueError("这个对话已归档")
                return self._start(tid, t, head["text"], head["data"].get("attachments") or [],
                                   head["provider"], head["model"], head["mode"], queued=head)
        except Exception as e:
            self._wake_event(tid)
            self._notice(tid, f"排队的消息没能发出去：{e}")
            return None

    @_writing
    def resume(self, tid: str) -> dict | None:
        """排队的消息停住了（之前停下了这一轮、或重启过）：接着发。"""
        with self.cond:
            if (self.store.thread(tid) or {}).get("queue_paused"):
                self.store.update_thread(tid, touch=False, queue_paused=0)
                self._queue_event(tid)
        return self._drain(tid)

    # ---------- 重启后接着做被打断的那一轮（照 T3 Code 的 RestartContinuation） ----------
    def _resume_enabled(self) -> bool:
        """设置 → 聊天里的开关。没存过按默认（开）；设置文件坏了读不出来就当关着，不替用户做主。"""
        try:
            saved = json.loads((self.state / "desk-preferences.json").read_text("utf-8"))
        except FileNotFoundError:
            return True
        except (OSError, ValueError, RecursionError):
            return False
        return isinstance(saved, dict) and saved.get("resume", "on") == "on"

    def resume_interrupted(self) -> list[dict]:
        """同桥启动、服务起来以后调一次：上次退出时还在跑、被退出打断的那一轮，自动发一条续跑消息接着做。
        每个被打断的轮次只判一次，结果记在它的用户消息上（data.resume），以后重启不再判。返回这次发出的续跑消息。"""
        enabled = self._resume_enabled()
        with self.cond:
            if self.closing:
                return []
            cut = self.store.cut_turns()
            depth = {}
            for src in cut:
                n, t = 0, self.store.thread(src["thread_id"])
                while t and t["parent_id"]:
                    n, t = n + 1, self.store.thread(t["parent_id"])
                depth[src["id"]] = n
        # 子任务排在派它的对话前面：主对话接着做的时候，子任务已经改回「进行中」。其余按被打断的先后。
        cut.sort(key=lambda src: -depth[src["id"]])
        return [user for user in (self._resume_one(src, enabled) for src in cut) if user]

    @staticmethod
    def _resume_crashes(data) -> int:
        """算上这一次，这一轮连着在意外退出时被打断了几次。正常退出（升级重启）不算。"""
        before = data.get("resume_crashes") if data.get("resumed") else 0
        return (before if type(before) is int else 0) + (data.get("cut") == "crash")

    def _resume_blocked(self, src, t, enabled):
        """调用方持有 cond。None：可以接着做；""：不接，也不用说；别的：不接，这句话留在对话里。"""
        tid = src["thread_id"]
        last = self.store.last_user(tid) if t else None
        if not last or last["id"] != src["id"] or tid in self.running:
            return ""   # 启动后用户已经先在这个对话里发了消息：不和用户抢
        data = last["data"]
        if not enabled or data.get("stop_requested"):
            return ""   # 设置关着；或者是用户（派活的主对话）先点了停止，同桥才没的
        if t["archived"]:
            return "同桥重启前这一轮被打断了；对话已归档，没有自动接着做。"
        asleep = t["snooze_until"]   # 到点的提醒要等读左栏时才清掉，这里自己比一下时间
        if t["settled"] or (asleep is not None and (asleep == FOREVER or asleep > self.wall_clock())):
            return "同桥重启前这一轮被打断了；对话已收起或设了稍后提醒，没有自动接着做。发一句「继续」就能接上。"
        if data.get("compact"):
            return "上次的压缩被同桥重启打断了，没有自动重做。"
        if data.get("cut") == "waiting":
            return "同桥重启前这一轮正等你确认，没有自动接着做。发一句「继续」就能接上。"
        if self._resume_crashes(data) > MAX_RESUME_CRASHES:
            return (f"这一轮已经连着 {self._resume_crashes(data)} 次在同桥意外退出时被打断，不再自动接着做。"
                    "发一句「继续」就能接上。")
        if last["provider"] != t["provider"] or t["provider"] not in self.adapters:
            return "同桥重启前这一轮被打断了；这个对话用的工具已经变了，没有自动接着做。"
        if not os.path.isdir(t["cwd"] or ""):
            return f"同桥重启前这一轮被打断了；项目目录不在了（{t['cwd']}），没有自动接着做。"
        if t["kind"] == "side" and not (self.store.provider_thread(tid, t["provider"]) or {}).get("native_id"):
            # 旁聊第一问带着的主对话内容只在当时那一轮里，没存下来
            return "同桥重启前这一问被打断了，没有自动接着做。请重新问一次。"
        return None

    def _resume_one(self, src, enabled):
        tid = src["thread_id"]

        def settle(state, note=""):
            # 调用方持有 cond。判过就落库：同一轮只判这一次，之后重启、开关再打开都不会翻出来重做
            self.store.settle_cut(src["id"], state)
            if note:
                self._notice(tid, note, src["provider"])

        with self.cond:
            if self.closing:
                return None
            t = self.store.thread(tid)
            why = self._resume_blocked(src, t, enabled)
            if why is not None:
                return settle("skipped" if enabled else "off", why)
            provider = t["provider"]
        # 问工具装没装、登没登录可能要等一会儿，不能占着调度锁
        try:
            ok, reason = self._available(provider)
            if ok and provider == "antigravity":
                self._upgrade_agy(tid)
        except Exception as e:
            ok, reason = False, f"{type(e).__name__}: {e}"
        with self.cond:
            if self.closing:
                return None
            t = self.store.thread(tid)
            why = self._resume_blocked(src, t, enabled)   # 查工具期间用户可能已经发了消息、归档了对话
            if why is None and not ok:
                why = f"同桥重启前这一轮被打断了，没有自动接着做：{reason}"
            if why is not None:
                return settle("skipped", why)
            source = self.store.last_user(tid)["data"]   # 上面刚核对过：就是被打断的这一轮
            data = {"resumed": True, "resume_of": src["id"]}
            if self._resume_crashes(source):
                data["resume_crashes"] = self._resume_crashes(source)
            if isinstance(source.get("peer"), dict):
                data["peer"] = source["peer"]   # 别的对话问的那一轮：接着做完，回答照常送回给它
            # 子任务在自己的对话里接着做，做完照常通知派它的对话
            task = self.store.reopen_task(tid) if t["kind"] == "delegate" else None
            try:
                user = self._start(tid, t, RESUME_TEXT, [], t["provider"], t["model"], t["mode"], data=data)
            except Exception as e:
                if task:
                    self.store.finish_task(tid, task["was"])
                    self._publish(task["parent_id"], "item", self.store.item(task["task_id"]))
                return settle("skipped", f"同桥重启前这一轮被打断了，没能自动接着做：{e}")
            if task:
                self._publish(task["parent_id"], "item", self.store.item(task["task_id"]))
            settle("sent")
            if not t["queue_paused"] and any(not _follows_thread(q["data"]) for q in self.store.queue(tid)):
                # 用户自己排着的消息先停住，等用户看过点「继续」；通知类的照常在这一轮做完后发（照 T3）
                self.store.update_thread(tid, touch=False, queue_paused=1)
                self._queue_event(tid)
            return user

    @_writing
    def queue_now(self, tid: str, qid: str) -> dict:
        """排队的某一条：工具在跑就插进这一轮，没在跑就马上发。"""
        q = next((x for x in self.store.queue(tid) if x["id"] == qid), None)
        if not q:
            raise KeyError("这条已经不在排队里了")
        with self.cond:
            run = self.running.get(tid)
        if run:
            if run["provider"] != q["provider"]:
                raise ValueError(f"现在是 {handoff.NAMES[run['provider']]} 在跑，换工具的消息要等这一轮做完")
            if not getattr(self.adapters.get(run["provider"]), "can_steer", True):
                raise ValueError(f"{handoff.NAMES[run['provider']]} 不支持在一轮进行中插话，这条会在这一轮做完后自动发出；"
                                 "等不及的话，先停下这一轮，再点「继续」")
            why = []
            user = self._steer(tid, q["text"], q["data"].get("attachments") or [], q["provider"], q["model"], q["mode"],
                               queued=q, why=why)
            if not user:
                raise ValueError(f"插不进去（{why[0] if why else '工具没接下这条'}），它还在排队里，这一轮做完会自动发出")
            self._queue_event(tid)
            return user
        return self._drain(tid, qid) or {}

    @_writing
    def queue_remove(self, tid: str, qid: str) -> dict:
        self._upgrade_agy(tid)
        q = self.store.queue_remove(qid)
        if not q or q["thread_id"] != tid:
            raise KeyError("这条已经不在排队里了")
        self._queue_event(tid)
        return q

    def stop(self, tid: str) -> bool:
        interrupts = []
        with self.cond:
            if not self.closing:
                children = [c for c in self._family(tid) if c["kind"] == "delegate"]
                for child in children:
                    cid = child["id"]
                    if cid in self.running:
                        self.running[cid]["suppress_wake"] = True
                    self._stop_one(cid, interrupts, clear=True)
                for q in self.store.queue(tid):
                    if q["data"].get("delegated"):
                        self.store.queue_remove(q["id"])
                        self._queue_event(tid)
            t = self.store.thread(tid)
            idle = tid not in self.running and not self.closing
            self._stop_one(tid, interrupts, clear=t and t["kind"] == "delegate")
        stopped = False
        for adapter, key in interrupts:
            stopped = adapter.interrupt(key) or stopped
        if idle and not interrupts and self.background(tid):
            stopped = self._release(tid)    # 没有一轮在跑：停的是后台还在跑的活（T3 Code 也是关进程清后台）
            if stopped:
                self._publish(tid, "background", {"tasks": []})
        return stopped

    def _stop_one(self, tid, interrupts, clear):
        if clear and self.store.clear_queue(tid):
            self._queue_event(tid)
        run = self.running.get(tid)
        if run:
            if self.closing and run.get("interrupt_sent"):
                return True
            if not self.closing and not run.get("stopping") and run.get("user"):
                # 用户（或派活的主对话）点的停止先落库：万一同桥紧接着没了，重启后不能把这一轮当成被退出打断的接着做
                try:
                    self.store.update_item(run["user"], data={"stop_requested": True})
                except KeyError:
                    pass
            run["stopping"] = True
            if sink := run.get("sink"):
                sink.cancelled.set()
            for slot in self.approvals.values():
                if slot["thread"] == tid:
                    slot["decision"] = "cancel"
                    slot["event"].set()
            adapter = self.adapters[run["provider"]]
            if self.closing:
                run["interrupt_sent"] = True
                # 有的驱动会等远端确认停止。不能让一个慢驱动拖住其他对话。
                def interrupt():
                    try:
                        adapter.interrupt(tid)
                    except Exception:
                        log.exception("停止对话失败：%s", tid)
                worker = threading.Thread(target=interrupt, daemon=True)
                self._workers[worker] = tid
                worker.start()
                return True
            interrupts.append((adapter, tid))

    def _shutdown_job(self, name, action, *args):
        """在 cond 内登记，在锁外执行。超时后再调 shutdown 仍可等待或重试。"""
        previous = self._shutdown_jobs.get(name)
        if previous and previous.is_alive():
            return previous

        def run():
            try:
                action(*args)
            except Exception:
                log.exception("关闭 %s 失败", name)
            else:
                with self.cond:
                    self._shutdown_jobs.pop(name)

        job = threading.Thread(target=run, daemon=True)
        self._shutdown_jobs[name] = job
        job.start()
        return job

    def _close_services(self):
        if self._tool_server:
            self._tool_server.shutdown()
            self._tool_server.server_close()
        self.store.close()
        self._closed = True

    def shutdown(self, timeout=15) -> dict:
        """驱动、对话和服务共用截止时间。对话或驱动超时则保留数据库，允许重试。"""
        timeout = min(15, max(0, timeout))
        deadline = self.clock() + timeout
        real_deadline = time.monotonic() + timeout
        with self.cond:
            if self._closed:
                return {"finished": [], "timed_out": []}
            first = not self.closing
            if first:
                self.closing = True
                self.cond.notify_all()
                waiting = {slot["thread"] for slot in self.approvals.values() if not slot["event"].is_set()}
                for slot in self.approvals.values():
                    slot["decision"] = "cancel"
                    slot["event"].set()
                for tid in list(self.running):
                    if not self.running[tid].get("stopping"):
                        # 是同桥退出打断的，不是用户点的停止：记在这一轮上，下次启动接着做（resume_interrupted）。
                        # 正等用户确认的那种另记，重启后不替用户接着做。
                        self.running[tid]["cut"] = "waiting" if tid in waiting else "shutdown"
                    self.stop(tid)
            # 不能先等对话线程：它们可能正等卡住的子进程回复。
            for name, adapter in self.adapters.items():
                if (first or name in self._shutdown_jobs) and hasattr(adapter, "shutdown"):
                    self._shutdown_job(name, adapter.shutdown, real_deadline)
            workers = self._workers.copy()
            active = set(workers.values()) | set(self._requests.values())
            jobs = [job for name, job in self._shutdown_jobs.items() if name != "desk"]
        for worker in [*workers, *jobs]:
            worker.join(max(0, deadline - self.clock()))
        with self.cond:
            self.cond.wait_for(lambda: not self._requests, timeout=max(0, deadline - self.clock()))
            self._workers = {w: tid for w, tid in workers.items() if w.is_alive()}
            pending = set(self._workers.values()) | set(self._requests.values()) | (self._shutdown_jobs.keys() - {"desk"})
            if pending:
                log.warning("关闭超时，以下对话或服务还没收完尾：%s", "、".join(sorted(pending)))
            elif not self._closed:
                job = self._shutdown_job("desk", self._close_services)
        if not pending and not self._closed:
            job.join(max(0, real_deadline - time.monotonic()))
            if not self._closed:
                pending.add("desk")
        return {"finished": sorted(active - pending), "timed_out": sorted(pending)}

    def decide(self, rid: str, decision: str, answers=None) -> None:
        with self.cond:
            slot = self.approvals.get(rid)
            if not slot or slot["event"].is_set():
                raise KeyError("这个确认请求已经结束了")
            if decision not in ("accept", "acceptForSession", "decline", "cancel"):
                raise ValueError("未知的选择")
            questions = slot["req"].get("questions")
            if questions and decision == "accept":
                # 提问框：每个问题都要有答案，答案只能对着工具问的那些问题
                asked = [q["question"] for q in questions]
                if (not isinstance(answers, dict) or set(answers) != set(asked)
                        or not all(isinstance(v, str) and v.strip() and len(v) <= 4000 for v in answers.values())):
                    raise ValueError("每个问题都要选一个答案或自己写一个")
                slot["answers"] = {q: answers[q].strip() for q in asked}
            elif isinstance(slot["req"].get("plan"), str) and slot["req"]["plan"] and decision == "decline" and answers:
                # 计划批准框：退回去接着改时可以带一段修改意见，别的决定都不带东西
                note = answers.get("feedback") if isinstance(answers, dict) and set(answers) == {"feedback"} else None
                if not isinstance(note, str) or len(note) > 4000:
                    raise ValueError("修改意见要是一段不超过 4000 字的文字")
                slot["answers"] = {"feedback": note.strip()} if note.strip() else {}
            elif answers:
                raise ValueError("这个确认不需要答案")
            slot["decision"] = decision
            slot["event"].set()

    def plan_approved(self, tid: str, tier: str) -> bool:
        """计划批准了，工具自己已经不在计划模式：这个对话记的权限档跟着改，免得进程空闲关掉后再打开又回到「先出计划」。
        只改本来是「先出计划」的对话；不动长期权限档（那是页面的总设置，各管各的）。"""
        with self.cond:
            t = self.store.thread(tid)
            if not t or t["mode"] != "plan" or tier not in ("ask", "edits"):
                return False
            tier = self._bounded(t, t["provider"], tier)     # 子对话的权限不能超过主对话
            self.store.update_thread(tid, touch=False, mode=tier)
            self._publish(tid, "mode", {"mode": tier})
            return True

    # ---------- 一轮 ----------
    def _history(self, tid, provider, before, pt):
        after = pt["covered"] if pt and pt.get("native_id") else 0
        items = self.store.items(tid, after=after, before=before)
        history = handoff.select([i for i in items if not i["data"].get("subagent")], handoff.budget_bytes())
        if not history["total"]:
            return None, []
        tools = {m["provider"] for m in history["messages"] if m["provider"]}
        return history, sorted(tools - {provider} or tools)

    def _turn(self, tid, user, provider, model, mode, text, atts=None, initial=None):
        ad = self.adapters[provider]
        sink = _Sink(self, tid, provider, model)
        with self.cond:
            self.running[tid]["sink"] = sink
            token = self._suggestion_tokens.get(tid)
            if self.running[tid].get("stopping"):
                sink.cancelled.set()
        error = None
        unread = []     # 插进去了、工具却没读到就停下的话
        root = before = None
        ref = f"{tid}/{user['ordinal']}"
        try:
            t = self.store.thread(tid)
            pt = self.store.provider_thread(tid, provider)
            native = pt["native_id"] if pt else ""
            if sink.cancelled.is_set():
                return
            if user["data"].get("compact"):
                r = ad.run_turn(thread_id=tid, cwd=t["cwd"], native_id=native, model=model, mode=mode,
                                history=None, tools_used=[], user_text="/compact", sink=sink,
                                mcp=self._session_mcp(tid, provider, sink), compact=True)
                error = r.get("error")
                if error == "resume_failed":
                    error = "原会话找不到了，无法压缩"
                if not sink.cancelled.is_set() and not error:
                    self._notice(tid, sink.clean(r.get("notice") or "没有收到压缩完成的确认"), provider)
                return
            sink.previous_effort = pt["effort"] if pt else ""
            effort = t["effort"]
            if user["data"].get("effort_reset"):
                sink.reset_effort("")
            if effort and not getattr(ad, "session_effort", False):
                # 只在指定等级时查询，避免默认消息依赖清单服务。不能占着调度锁等工具。
                try:
                    rows = ad.models()
                    row = next((m for m in rows if (m["id"] == model if model else m.get("default"))), {})
                except Exception:
                    row = {}
                if effort not in row.get("efforts", []):
                    sink.reset_effort(effort)
                    effort = ""
            options = {"effort": effort} if effort else {}
            if getattr(ad, "steer_marks_human", False) or getattr(ad, "turn_marks_human", False):
                # 别的对话的消息、回信、子任务通知不是用户本人说的
                options["human"] = not _follows_thread(user["data"])
            if user["data"].get("wake") and getattr(ad, "keeps_process", False):
                options["wake"] = True      # 这一轮不发消息，只把工具自己接着干的那段接住
            # Claude / ACP 用文字前缀交接，会遮住原生命令。延迟补交，不能把没发过的历史记为已读。
            # Codex 的历史通过独立 RPC 注入，不影响命令文本。
            raw_command = False
            if provider != "codex" and not initial and not atts and text.startswith("/") and not self.parse_command(text):
                name = text.split(None, 1)[0][1:].casefold()
                raw_command = any(c["name"].casefold() == name for c in self.provider_commands(provider))
            hist, tools = initial or self._history(tid, provider, user["ordinal"], pt)
            deferred = raw_command and bool(hist)
            if deferred:
                hist, tools = None, []
                self._notice(tid, "原样发送工具命令，历史留到下一轮交接", provider)
            if hist and native:
                self._notice(tid, f"把 {len(hist['messages'])} 条它没看过的记录交接给 {handoff.NAMES[provider]}", provider)
            elif hist:
                self._notice(tid, f"新开 {handoff.NAMES[provider]} 会话，交接 {len(hist['messages'])}/{hist['total']} 条历史", provider)
            try:
                root = checkpoints.repo_root(t["cwd"])
                if root:
                    before = checkpoints.capture(root, ref + "-before", "这一轮开始前")
                    if not before:
                        raise RuntimeError("找不到项目的 Git 仓库")
            except Exception as e:
                self._notice(tid, f"没拍成快照：{e}", provider)
            if sink.cancelled.is_set():
                return  # 拍照期间点了停止，别再启动工具。结束快照仍在 finally 里拍。
            if native and token is not None:
                sink.suggest = self._suggest_callback(tid, token, sink, text, atts)
            said = text     # 交给工具的话：手机上发的另外带一段说明（能单独传的工具单独传，不能的接在后面）
            context = "" if raw_command else _client_context(user["data"], text)
            if context and getattr(ad, "takes_context", False):
                options["context"] = context
            elif context:
                said = text + "\n\n<system-reminder>\n" + context + "\n</system-reminder>"
            try:
                r = ad.run_turn(thread_id=tid, cwd=t["cwd"], native_id=native, model=model, mode=mode,
                                history=hist, tools_used=tools, user_text=said, sink=sink,
                                mcp=self._session_mcp(tid, provider, sink), attachments=atts or [], **options)
            except Exception as e:  # 原会话找不到等：转成「新开会话 + 交接全部历史」再试一次
                if native and _looks_like_missing_session(e):
                    r = {"native_id": "", "error": "resume_failed"}
                else:
                    raise
            if r.get("error") == "resume_failed" and not sink.cancelled.is_set():
                sink.usage = {}
                sink.suggest = None
                # 驱动可以说明另开的原因（比如 DeepSeek Harness 的会话中途改不了权限）
                self._notice(tid, r.get("restart") or f"{handoff.NAMES[provider]} 的原会话找不到了，新开一个会话", provider)
                if raw_command:
                    deferred, pt = True, None
                else:
                    hist, tools = self._history(tid, provider, user["ordinal"], None)
                r = ad.run_turn(thread_id=tid, cwd=t["cwd"], native_id="", model=model, mode=mode,
                                history=hist, tools_used=tools, user_text=said, sink=sink,
                                mcp=self._session_mcp(tid, provider, sink), attachments=atts or [], **options)
            error = r.get("error")
            unread = [str(x) for x in r.get("unread") or []]
            if r.get("native_id") and r["native_id"] not in sink.secrets:
                last = self.store.items(tid)[-1]["ordinal"]
                if deferred:
                    last = pt["covered"] if pt else 0
                self.store.set_provider_thread(tid, provider, r["native_id"], last, sink.model,
                                               self.store.thread(tid)["effort"])
        except Exception as e:
            # 驱动自己抛的 RuntimeError / TimeoutError 已是写给用户看的话，不再挂内部类名；意料之外的错留着类名好查
            plain = isinstance(e, (RuntimeError, TimeoutError)) and str(e)
            error = sink.mcp_error or sink.clean(str(e) if plain else f"{type(e).__name__}: {e}")
        finally:
            turn = {}
            # 先保存最后一批片段，拍结束快照可能需要比较久。
            sink.finish_running(sink.cancelled.is_set())
            if sink.usage:
                turn["usage"] = sink.usage
            if root:
                try:
                    after = checkpoints.capture(root, ref + "-after", "这一轮结束后")
                    if not after:
                        raise RuntimeError("找不到项目的 Git 仓库")
                    if before:
                        stats = checkpoints.diff(root, before, after, patch=False)
                        turn["checkpoint"] = {"root": root, "before": before, "after": after, **stats}
                except Exception as e:
                    self._notice(tid, f"没拍成快照：{e}", provider)
            stopped = sink.cancelled.is_set() or bool(self.running.get(tid, {}).get("stopping"))
            if error and not (stopped and "interrupt" in str(error).lower()):
                self._wake_event(tid)
                cwd = (self.store.thread(tid) or {}).get("cwd") or ""
                if cwd and not os.path.isdir(cwd):
                    # 各家在不存在的目录里启动时报的错都不一样（例如 WinError 267「目录名称无效」），直接说清楚
                    gone = (f"这个对话的项目目录不在了：{cwd}\n它可能被移走、改名或删除了（删除的话先看看回收站）。"
                            "把它放回原处就能接着用，也可以给这个对话换一个文件夹。")
                else:
                    gone = ""
                it = self.store.add_item(tid, "error", gone or (sink.mcp_error or sink.clean(str(error)))[:4000],
                                         {"missing_cwd": cwd} if gone else None, provider, model)
                self._publish(tid, "item", it)
            state = "stopped" if stopped else ("error" if error else "done")
            turn.update(state=state, ended=time.time())
            cut = self.running.get(tid, {}).get("cut") if stopped else None   # 同桥退出时打断的（见 shutdown）
            try:   # 记在这一轮的用户消息上：界面据此显示「干了多久 / 你停下了」
                self._publish(tid, "item", self.store.update_item(user["id"], data={"turn": turn, **({"cut": cut} if cut else {})}))
            except KeyError:
                pass
            with self.cond:
                # 完成时间决定从「正在做」回到进行中的顺序，即使最后一条消息早已写入。
                self.store.touch_family(tid)
                run = self.running.pop(tid)
                if state != "done":
                    self.clear_suggestion(tid)
                wake = self._complete_task(tid, "stopped" if run.get("stopping") else state,
                                           run.get("suppress_wake")) if t["kind"] == "delegate" else None
                # 被取消的子任务停下时不回信：它这一轮里问过它的兄弟子任务刚被一起停掉，
                # 「对方这一轮被停下了」一送过去又把它们叫醒（2026-12-23 实测：一组停了 8 个，5 个又自己跑起来）
                replies = [] if self._cancelled_task(tid) else self._peer_replies(
                    tid, user, state, run.get("peer_sent") or {}, notified=wake)
                self._publish(tid, "turn", {"state": state})
            if wake:
                self._drain(wake)   # 子任务做完的通知照旧：主对话正在忙就等它这一轮做完
            for target, q in replies:   # 回信：对方空着就叫起来，正在忙就插进它当前这一轮
                if not self._drain(target):
                    self._nudge(target, q)
            for missed in unread:
                self._notice(tid, f"这句插话 {handoff.NAMES.get(provider, provider)} 还没读到就停下了，需要的话重发：{missed[:300]}",
                             provider)
            if state == "done" and (not user["data"].get("wake") or self._last_turn_done(tid, user)):
                # 停下或出错时不接着发，排队的停住，等用户点「继续」。
                # 工具自己接着干的那一轮结束时，要看上一轮是不是正常做完的：出过错停住的队列不能被它顺带发出去
                self._drain(tid)
            if tid not in self.running:
                self._publish(tid, "background", {"tasks": self.background(tid)})

    # ---------- 导入已有对话 ----------
    @_writing
    def import_session(self, s, title_prefix: str = "") -> dict:
        """把三家里已有的一个对话（xagent 读出的 CanonicalSession）导入成对话台的对话。
        Claude / Codex 可以续接。Antigravity 桌面版的编号在 agy 里用不了，只交接历史。"""
        title, created, updated = import_metadata(s)
        provider = s.source if s.source in self.adapters else "claude"
        store = self.store
        with store.lock:
            t = store.create_thread(s.cwd, (title_prefix + title)[:80], provider, source=s.key)
            tid = t["id"]
            for turn in s.turns:
                store.add_item(tid, "user", turn.user, {"imported": True}, s.source, "", "done", turn.ts)
                if turn.assistant and turn.assistant.strip():
                    store.add_item(tid, "assistant", turn.assistant, {"imported": True}, s.source, "", "done", turn.ts)
            if s.source in ("claude", "codex") and s.source in self.adapters and not s.marker:
                last = store.items(tid)[-1]["ordinal"] if s.turns else 0
                store.set_provider_thread(tid, s.source, s.source_id, last)
            # add_item 每次都会刷新最近活动，全部写完后再恢复原时间。
            with store.db:
                store.db.execute("UPDATE threads SET created=?, updated=? WHERE id=?", (created, updated, tid))
            return store.thread(tid)


PEER_HOPS = 6   # 两个对话之间连着来回几次（中间用户没说话）就停下，免得两个 AI 没完没了
PEER_FAMILY_HOPS = 20   # 同一个主对话下面（主对话、子任务、孙任务之间）放宽到这么多次（2026-12-23 用户同意）


# 用户在手机上发的消息，交给工具时另外带上这一段（不进记录、不进交接的历史）。没有它，工具以为用户
# 还坐在电脑前：做好的文件只报一个电脑上的路径、让用户「去某某文件夹看」，手机上打不开。
PHONE_CONTEXT = ("用户这条消息是在手机上的同桥里发的：用户此刻看不到电脑屏幕，也打不开电脑上的文件夹。"
                 "要把文件给用户（做好的成品、截图、日志、安装包等），在回复里把文件的完整路径写成 Markdown 链接，"
                 "例如 [报告.pdf](C:\\项目\\报告.pdf)：用户在手机上点一下就会下载到手机并打开。"
                 "图片可以用 ![说明](完整路径) 直接显示在对话里。不要让用户去电脑上的某个文件夹里找，也不用提起这段说明。")


REMOTE_PC_CONTEXT = ("用户这条消息是从另一台电脑上远程发来的（经同桥远程控制这台电脑）：用户此刻不在这台电脑前，"
                     "看不到这台电脑的屏幕，也打不开这台电脑上的文件夹。"
                     "要把文件给用户（做好的成品、截图、日志、安装包等），在回复里把文件的完整路径写成 Markdown 链接，"
                     "例如 [报告.pdf](C:\\项目\\报告.pdf)：用户点一下就会下载到他面前那台电脑并打开。"
                     "图片可以用 ![说明](完整路径) 直接显示在对话里。不要让用户到这台电脑的某个文件夹里找，也不用提起这段说明。")


def _client_context(data, text="") -> str:
    """这条消息要另外告诉工具的事：现在只有「是在手机上发的」。原样发给工具的命令（/开头）不带，免得命令变了样。"""
    client = (data or {}).get("client")
    if client not in ("phone", "pc") or str(text).lstrip().startswith("/"):
        return ""
    return PHONE_CONTEXT if client == "phone" else REMOTE_PC_CONTEXT


def _follows_thread(data) -> bool:
    """子任务通知、别的对话发来的消息和回信、重启后的续跑：不是用户本人说的，发出时跟随这个对话当前的工具设置。"""
    return bool(data.get("delegated") or data.get("peer") or data.get("peer_reply") or data.get("wake")
                or data.get("resumed"))


def _looks_like_missing_session(e: Exception) -> bool:
    s = str(e).lower()
    # Claude 的原话：「No conversation found with session ID: …」（2026-12-20 实测）。
    # 别的错（模型、文件、命令找不到等）照实报，不能当成会话丢了另开一个、把这条消息再发一遍。
    return any(k in s for k in ("no conversation found", "session not found", "no such session"))
