"""对话台的两个工具接入：Claude Code（官方 Claude Agent SDK）、Codex（它自带的本机服务 app-server）。

两边对上层是同一个样子：run_turn(...) 跑一轮，过程中通过 sink 报告
  文字片段 sink.text_delta(key, 文本)
  一条记录 sink.item(key, 种类, 文本, 附加数据, 状态)      同一个 key 再报一次就是更新
  命令输出 sink.output_delta(key, 文本)
  要确认   sink.approval(请求) → "accept" / "acceptForSession" / "decline" / "cancel"（会阻塞到用户点选）
跑完返回 {"native_id": 原生会话编号, "error": 出错说明或 None}。
权限不在这里模拟：工具自己要求确认的才转给用户，别的按工具本来的设置走。
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import get_args

from . import handoff, tool_prefs

# 派活和取消仍走用户确认，不能因服务名相同就放行所有操作。
# tell_user 只是在用户自己的聊天框里显示一段话，逐次确认反而要用户先点一下才看得到
_PASSIVE_TOOLS = ("thread_read", "thread_search", "delegate_capabilities", "task_status", "tell_user")
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}

_RANK = {"ask": 0, "edits": 1, "auto": 2, "full": 3}
_LABELS = {"ask": "每次都问", "edits": "自动改文件", "auto": "自动审查", "full": "完全放开", "plan": "先出计划"}
_LEGACY = {
    "claude": {"default": "ask", "acceptEdits": "edits", "bypassPermissions": "full", "plan": "plan"},
    "antigravity": {"default": "ask", "accept-edits": "edits", "auto": "auto", "plan": "plan"},
    # Codex 原来只有 default，实际权限取决于本机配置。
    "codex": {},
}


def tier_rank(tier: str) -> int | None:
    """只比较四档。计划只能单独继承，工具默认和未知值也不能当作可比较的上限。"""
    return _RANK.get(tier)


def normalize_mode(provider: str, mode: str, *, legacy=False) -> str:
    """旧值只在原工具内解释。新对话的 default 保留为沿用工具设置的标记。"""
    # 旧库里只有 Claude 的 bypassPermissions 表示放开，不能把旧的无效字符串 full 变成授权。
    if not legacy and (mode in _LABELS or mode == "default"):
        return mode
    return _LEGACY.get(provider, {}).get(mode, "default")


def _tier_rows(notes, unsupported):
    return [{"id": key, "label": label, "supported": key not in unsupported,
             "note": unsupported.get(key, notes.get(key, ""))} for key, label in _LABELS.items()]


def _claude_has_auto():
    # 各版本的 Python SDK 共用这个 Literal，不能根据另一台机器的 CLI 版本猜测。
    try:
        from claude_agent_sdk.types import PermissionMode
    except ImportError:
        return False
    return "auto" in get_args(PermissionMode)


_CLAUDE_MODES = {"ask": "default", "edits": "acceptEdits", "auto": "auto",
                 "full": "bypassPermissions", "plan": "plan"}
_NO_CLAUDE_AUTO = "当前 Claude SDK 未声明 auto，退回每次都问。"


def command_rows(entries):
    """各家可能只给名字，也可能带描述。清单只当数据，不执行其中的内容。"""
    rows = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        name = entry["name"].strip().lstrip("/")
        if not name or any(c.isspace() for c in name):
            continue
        desc = entry.get("description")
        rows[name] = {"name": name, "description": desc if isinstance(desc, str) else ""}
    return list(rows.values())


def _tokens(**fields):
    # 只接收前端可以精确表示的计数。缺失和实际报告的 0 有不同含义。
    return {k: v for k, v in fields.items()
            if type(v) is int and (1 if k == "window" else 0) <= v < 2**53}


def _claude_usage(result, snapshot, model):
    raw = getattr(result, "usage", None)
    raw = raw if isinstance(raw, dict) else {}
    usage = _tokens(input=raw.get("input_tokens"), output=raw.get("output_tokens"),
                    cached=raw.get("cache_read_input_tokens"), written=raw.get("cache_creation_input_tokens"))
    # 一轮可能有多次模型调用。只用最后一条主助手消息估算当前占用。
    if not snapshot and getattr(result, "num_turns", None) == 1:
        snapshot = raw
    # 一次响应内有多次迭代时，汇总值可能重复包含同一份上下文。
    if isinstance(snapshot.get("iterations"), list):
        snapshot = next((s for s in reversed(snapshot["iterations"])
                         if isinstance(s, dict) and s.get("type") == "message"), snapshot)
    if isinstance(snapshot, dict) and "input_tokens" in snapshot:
        counts = [snapshot.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                               "cache_read_input_tokens", "output_tokens")]
        if all(type(n) is int and n >= 0 for n in counts):
            usage.update(_tokens(used=sum(counts)))
    models = getattr(result, "model_usage", None)
    if isinstance(models, dict):
        entry = models.get(model) if isinstance(model, str) else None
        if entry is None and len(models) == 1:
            entry = next(iter(models.values()))
        if isinstance(entry, dict):
            usage.update(_tokens(window=entry.get("contextWindow")))
    return usage


_CJK = re.compile(r"[\u3000-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")


def _guess_tokens(text: str) -> float:
    """流着的时候按字估 token：中日韩文字约 1.3 个一个字，别的约 4 个字母一个。
    2026-12-22 实测 haiku 写 600 来字的中文报 859 个输出 token；按「3 个字一个」估只有 232，差太多。"""
    cjk = len(_CJK.findall(text))
    return cjk * 1.3 + (len(text) - cjk) / 4


def _report(sink, tokens):
    progress = getattr(sink, "progress", None)
    if callable(progress):
        progress(tokens)


def _count_stream(counted, parent, mid, t, ev, sink):
    """Claude 这一轮收到了多少 token：每条消息结束时（message_delta）有确数，流着的部分按字数估。
    子代理的也算：它们在干活，数字就该涨。counted = {"done": 已结束消息的确数之和, "flowing": {消息: 字数}}"""
    key = (parent, mid)
    flowing = counted.setdefault("flowing", {})
    if t == "content_block_delta":
        delta = ev.get("delta") or {}
        piece = delta.get("text") or delta.get("thinking") or delta.get("partial_json") or ""
        if not piece:
            return
        flowing[key] = flowing.get(key, 0) + _guess_tokens(piece)
    elif t == "message_delta" and isinstance((ev.get("usage") or {}).get("output_tokens"), int):
        flowing.pop(key, None)
        counted["done"] = counted.get("done", 0) + ev["usage"]["output_tokens"]
    else:
        return
    _report(sink, counted.get("done", 0) + sum(flowing.values()))


def _codex_usage(st, report):
    if not isinstance(report, dict) or not isinstance(report.get("last"), dict):
        return
    last, total = report["last"], report.get("total")
    # total 跨轮累计。首条和计数重置时只加 last，之后只加增量，重复通知不重计。
    previous = st.setdefault("usage_previous", {})
    counts = st.setdefault("usage_counts", {})
    for key, field in (("input", "inputTokens"), ("output", "outputTokens"), ("cached", "cachedInputTokens")):
        value = last.get(field)
        cumulative = total.get(field) if isinstance(total, dict) else None
        if type(value) is not int or value < 0:
            continue
        if type(cumulative) is int and cumulative >= value:
            delta = cumulative - previous[key] if key in previous and cumulative >= previous[key] else value
            counts[key] = counts.get(key, 0) + delta
            previous[key] = cumulative
        else:
            counts[key] = value
            previous.pop(key, None)
    st["sink"].usage = _tokens(**counts, used=last.get("totalTokens"), window=report.get("modelContextWindow"))


# Claude Code 每交出一条消息，开发包默认最多收 1 MB，超了这一轮就断（CLIJSONDecodeError）。
# 实测超的都是「读了一张图」的工具结果：图片 base64 在结果里一份、在 tool_use_result 里又一份，
# 一张手机截图就 1.1~1.3 MB（2026-12-21、12-23 实际用的时候各断过一次）。直接用 Claude Code 的终端没有这个上限，
# 三个月里一百多条超过 1 MB 的图片结果都没事。读 PDF 一次能带好几页图，留足 64 MB；只有真遇到大消息才占这么多内存。
_CLAUDE_MAX_MESSAGE = 64 * 1024 * 1024


def _agent_title(text):
    """子代理卡片的标题：一行，最长 72 个字（T3 也是这样取：先任务说明，没有就取派活那段话）。"""
    if not isinstance(text, str):
        return None
    line = next((x.strip() for x in text.splitlines() if x.strip()), "")
    return (line[:69] + "…") if len(line) > 72 else (line or None)


class _SubagentSink:
    """只写入主对话。原生子代理没有独立的发送、授权或会话入口。"""

    def __init__(self, sink, agent_id, name, title=None):
        self.sink = sink
        # title：派活时那句任务说明（Claude 的 Agent 工具的 description），卡片上用它当标题；name 是子代理的类型
        self.data = {"subagent": {"id": agent_id, "name": name or agent_id, **({"title": title} if title else {})}}
        self.prefix = f"sub:{agent_id}:"

    def item(self, key, kind, text=None, data=None, status="done"):
        self.sink.item(self.prefix + key, kind, text, {**(data or {}), **self.data}, status)

    def text_delta(self, key, text):
        self.sink.text_delta(self.prefix + key, text, self.data)

    def output_delta(self, key, text):
        self.sink.output_delta(self.prefix + key, text)

    def approval(self, req):
        return self.sink.approval({**req, "data": self.data})

    def ask(self, req):
        return self.sink.ask({**req, "data": self.data})


def _servers(mcp):
    if not mcp:
        return {}
    return {**mcp.get("servers", {}), "syncbridge": {
        "type": "stdio", "command": mcp["command"], "args": mcp["args"]}}


@lru_cache(maxsize=4)
def _claude_suggestions_supported(exe):
    try:
        help_text = subprocess.check_output([exe, "--help"], timeout=8, stderr=subprocess.DEVNULL,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return b"--prompt-suggestions" in help_text
    except (OSError, subprocess.SubprocessError):
        return False


_SUGGEST_TIMEOUT = 15
_EXIT_GRACE = 5


def _kill_at(deadline):
    # 给强制结束后的 wait 和线程收尾留出时间，即使调用方指定了较短的总超时。
    now = time.monotonic()
    return min(now + _EXIT_GRACE, deadline - min(1, max(0, deadline - now) / 4))


def _record_claude_quota(sink, info):
    """对话里报来的额度事件记下来（只记额度字段），主动查不到 /usage 时额度页还有东西可显示。"""
    state = getattr(getattr(sink, "desk", None), "state", None)
    if info is None or state is None:
        return
    try:
        from .. import quota
        quota.record_claude_rate_limit(info, state_dir=state)
    except Exception:
        pass   # 记不下来不影响这一轮对话


_CLAUDE_FRAME_TYPES = frozenset({
    "system", "assistant", "user", "result", "prompt_suggestion", "stream_event",
    "control_request", "control_response", "control_cancel_request", "keep_alive",
    "rate_limit_event", "tool_progress", "tool_use_summary", "auth_status", "status",
})


def _suggest_trace(sink, enabled, resume):
    if os.environ.get("SYNCBRIDGE_DEBUG_SUGGEST") != "1" or sys.stderr is None:
        return None
    start = time.monotonic()

    def trace(message):
        try:
            print(f"[claude-suggest +{time.monotonic() - start:.3f}s] {message}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # 诊断输出不可用不应影响对话。

    get_setting = getattr(getattr(sink, "desk", None), "suggestions_enabled", None)
    setting = bool(get_setting()) if callable(get_setting) else "unknown"
    trace(f"setting={setting} resume={bool(resume)} enabled={enabled}")
    return trace


def _unanswered(client) -> int:
    """SDK 自己记的「发进去、还没有被答完」的消息数。拿不到就当 0。"""
    try:
        return int(getattr(getattr(client, "_query", None), "unanswered_prompts", 0) or 0)
    except (TypeError, ValueError):
        return 0


async def _until_idle(client, stopped, done=lambda: None):
    """把这一轮读到 Claude 真正空下来为止。

    用了 wait_for_background_agents：主问题答完后，SDK 还会等后台子代理。这时再插进一条消息，
    SDK 会让这一次读取马上结束，把那条的回答留给「下一次读取」（见 SDK 的 _receive_until_idle）。
    不接着读、当成这一轮结束的话，输入一关，Claude Code 刚开始处理那条消息就被 SDK 在 5 秒后强行停掉，
    连同还在跑的子代理一起丢（2026-12-21 两个互相发消息的对话一晚上撞了 7 次）。
    done 在确定不再读的那一刻调用，之后的插话不再往里送。"""
    for _ in range(200):
        seen = False
        async for message in client.receive_response():
            seen = True
            yield message
        if not seen or stopped() or not _unanswered(client):
            break
    done()


def quiet_sdk():
    """Claude Agent SDK 启动 Claude Code 时没有声明「不要开窗口」。同桥的后台没有控制台，
    系统就给每个 Claude 进程新开一个控制台，用户每发一次消息就弹一个黑框（默认终端是 Windows 终端时是一个新的终端窗口）。
    这里让 SDK 的启动带上这个声明；调用方自己指定了的不动。只包一次。"""
    if os.name != "nt":
        return
    import anyio
    if getattr(anyio.open_process, "sb_quiet", False):
        return
    original = anyio.open_process

    async def open_process(*args, **kwargs):
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
        return await original(*args, **kwargs)

    open_process.sb_quiet = True
    anyio.open_process = open_process


def _claude_chrome(hidden=()):
    """Claude 自带的 Chrome 工具要加 --chrome 才有。只在用户给 Claude Code 装过 Chrome 扩展连接时加；
    Chrome 没开时工具会回「扩展没连上」，AI 再改用同桥的浏览器。"""
    host = Path.home() / ".claude" / "chrome" / "chrome-native-host.bat"
    return "claude-in-chrome" not in hidden and host.is_file()


def _claude_transport(options, suggest, received, trace):
    # 0.2.198 的 parse_message 跳过未知帧。使用 SDK 自己的传输和权限设置，
    # 只截取原始建议，其余消息仍由 SDK 处理，包括所有权限请求。
    try:
        from claude_agent_sdk._internal.permissions import configure_can_use_tool
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    except ImportError:
        if trace:
            trace("custom_transport=unavailable")
        return {}

    class SuggestionTransport(SubprocessCLITransport):
        enabled = False

        def _build_command(self):
            # connect 已解析并校验实际可执行文件。在这里检查，避免预查和启动用的路径不同。
            exe = self._cli_path
            if suggest and exe and os.path.isabs(exe) and _claude_suggestions_supported(exe):
                configured.extra_args["prompt-suggestions"] = "true"
            cmd = super()._build_command()
            self.enabled = "--prompt-suggestions" in cmd
            if self.enabled and "--print" not in cmd and "-p" not in cmd:
                cmd.append("--print")
            if trace:
                trace(f"cli={exe!r} --prompt-suggestions={self.enabled} print={'--print' in cmd or '-p' in cmd}")
            return cmd

        async def read_messages(self):
            seen = set()
            try:
                async for frame in super().read_messages():
                    kind = frame.get("type")
                    if trace:
                        # 只列协议类型，不打印完整命令行、任意未知字符串或消息内容。
                        label = kind if isinstance(kind, str) and kind in _CLAUDE_FRAME_TYPES else "other"
                        if label not in seen or label in ("result", "prompt_suggestion"):
                            trace(f"frame={label}")
                            seen.add(label)
                    if kind == "prompt_suggestion":
                        if self.enabled and suggest and not frame.get("parent_tool_use_id"):
                            suggest(frame.get("suggestion"))
                            received.set()
                        continue
                    yield frame
            finally:
                if trace:
                    trace("reader=closed")
                received.set()

    configured = configure_can_use_tool(options)
    transport = SuggestionTransport(prompt="", options=configured)
    return {"transport": transport}


# ======================================================================
# Claude Code
# ======================================================================
class _ClaudeSession:
    """停止和强杀都回到 SDK 所在的循环，不能在别的任务里拆它的上下文。"""

    def __init__(self, client):
        self.client = client
        self.loop = asyncio.get_running_loop()
        self.done = threading.Event()
        self.task = asyncio.current_task()
        self.process = None
        self.stopping = False

    def child(self):
        return getattr(getattr(self.client, "_transport", None), "_process", None)

    def stop(self, kill_at):
        if self.done.is_set():
            return
        self.stopping = True
        self.process = self.process or self.child()
        if self.task:
            self.task.cancel()
        self.loop.call_later(max(0, kill_at - time.monotonic()), self.kill)

    def kill(self):
        process = self.process or self.child()
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass


_KEEP_IDLE = 120            # 空闲多久关掉开着的 Claude Code 进程。T3 Code 是两分钟（DEFAULT_IDLE_TIMEOUT_MS）
_KEEP_MAX_PIN = 4 * 3600    # 只是「之后可能还有定时任务」时最多再留多久。T3 Code 是四小时（DEFAULT_MAX_IDLE_PIN_MS）
_KEEP_POLL = 0.1            # 两轮之间多久看一眼有没有新的一轮
_STOP_GRACE = 10            # 点了停止多久还没停就关进程。T3 Code 是十秒
_WAKE_QUIET = 1.0           # 它自己接着干的那一轮：Claude Code 报空闲、后台没有子代理、这么久没有新消息，就算这一轮结束
_STALL = 600                # 向模型发出请求后这么久没有任何回应就判这一轮失败。T3 Code 是十分钟（PROVIDER_RETRY_BUDGET_MS）
_TRANSCRIPT_TAIL = 512 * 1024
_KEEP_CONFIRM = 300         # 提醒过「换设置会停掉后台的活」之后，这段时间内再发一次就照办
_TASK_ENDED = frozenset({"completed", "failed", "killed", "stopped", "cancelled", "canceled"})
_CLAUDE_KEEPS_WORK = ("Claude 后台还有命令或子代理在跑。这次换了模型、权限或工具设置，要换一个进程才生效，会把它们一起停掉。"
                      "想等它们做完，就稍后再发；确定要停掉，把这条消息再发一次。这条消息已经留在对话里。")


class _Reopen(Exception):
    """这一轮没法交给开着的那个进程（它刚好没了，或者换模型没换成）：换一个进程再来。"""


def _kept_key(parts):
    """一个进程的启动设置：[目录, 权限档, MCP, 建议开关, 程序位置, 浏览器]。两轮的一样才能共用进程。
    模型和思考等级不在里面：在开着的进程上直接切（T3 Code 也是在线切），不用换进程。"""
    return json.dumps(parts, sort_keys=True, default=str)


_TIER_AT = 1    # 权限档在启动设置里的位置


class _Job:
    """交给 Claude Code 进程的一轮。"""

    def __init__(self, **fields):
        self.__dict__.update(fields)
        self.answer = Future()


class _Kept:
    """一个对话开着的 Claude Code 进程。

    照 T3 Code 的做法（ProviderSessionManager.ts、ClaudeAdapterV2.ts 的 openQuery）：一轮结束不关进程，后面的消息
    接着往同一个进程里送；空闲满两分钟、后台也没有活了才关，下一条消息来时按原会话重新打开。
    这样后台的命令和子代理不会因为「一轮结束」被杀掉，也不存在输入关早了的问题。"""

    def __init__(self, adapter, job):
        self.adapter, self.thread_id, self.key = adapter, job.thread_id, job.key
        self.native, self.dirs, self.model, self.effort = job.native_id, set(job.dirs), job.model, job.effort
        self.parts = list(job.parts)   # key 是由它算出来的
        self.lock = threading.Lock()
        self.jobs = queue.Queue()
        self.accepting = True       # 还接新的一轮
        self.retire = False         # 手上这一轮完了就关（点了停止、出错、这个 SDK 不支持常驻）
        self.abort = False          # 别再读了，马上收尾（点了停止它却不理）
        self.wanted = False         # 是我们要它关的（停止、换设置、退出），后台的活没了不用另外提示
        self.keepable = False
        self.stop = threading.Event()
        self.tasks = {}             # 还没结束的任务：编号 → {"type", "desc", "bg"}
        self.crons = False          # 这个进程里有定时任务（进程关了就没了）
        self.wake_until = 0.0       # 定了时要回来叫醒的，最晚到什么时候
        self.refused, self.refused_key = float("-inf"), None
        self.pre = []               # 两轮之间它自己又开始说话：先读到的消息
        self.orphan = False         # 没有人接它的输出了：读掉不要
        self.steers = {}            # 这一轮里插进去的话：编号 → 文字。结束时还没被读到的要告诉用户
        self.front = set()          # 主线程正等着的子代理（Agent 工具调用的编号）：插话前先把它们移到后台
        self.uuids = set()          # 这个进程收发过的消息编号，用来看原会话有没有被别处写过
        self.job, self.last, self.tail = None, job, None
        self.answered = False       # 手上这一轮出过结果了
        self.job_frames = 0         # 手上这一轮读到了几条消息
        self.names, self.parents, self.mcp_calls = {}, {}, {}
        self.titles = {}            # 子代理的任务说明（Agent 工具调用的编号 → description，没有就取派活那段话的开头）
        self.loop = self.client = self.received = self.trace = None
        self.suggest_on = lambda: False
        job.kept = self
        self.jobs.put(job)
        self.thread = threading.Thread(target=self._run, daemon=True, name="claude-" + str(job.thread_id)[:8])

    def _run(self):
        try:
            asyncio.run(self.adapter._serve(self))
        except BaseException as exc:
            self._fail(exc)
        finally:
            with self.lock:
                self.accepting = False
            self._fail(RuntimeError("Claude interrupted"))
            ad = self.adapter
            with ad._lock:
                if ad._kept.get(self.thread_id) is self:
                    del ad._kept[self.thread_id]
                if (ad._tails.get(self.thread_id) or (None,))[0] is self.stop:
                    del ad._tails[self.thread_id]
            if (ad._live.get(self.thread_id) or (None, None))[1] is self.client:
                ad._live.pop(self.thread_id, None)
            self._report_lost()

    def _report_lost(self):
        """进程不是我们要关的，却没了，后台的活跟着没了：留一条记录，下一轮也告诉 Claude（T3 Code：background_work.lost）。"""
        lost = self.lost()
        if not lost or self.wanted or self.adapter._shutdown:
            return
        text = "Claude Code 的进程意外退出了，当时后台还没做完的活跟着没了：" + "；".join(lost[:8])
        self.adapter._lost[self.thread_id] = text
        notice = getattr(getattr(self.last.sink, "desk", None), "_notice", None)
        if callable(notice):
            try:
                notice(self.thread_id, text + "。需要的话让它重新启动。", "claude")
            except Exception:
                pass

    def _fail(self, exc):
        jobs = [j for j in (self.job, self.last) if j is not None]   # 正在跑的那一轮可能刚被收尾代码摘下来
        while True:
            try:
                jobs.append(self.jobs.get_nowait())
            except queue.Empty:
                break
        for job in jobs:
            if not job.answer.done():
                job.answer.set_exception(exc)

    def retier(self, old, new):
        """Claude Code 自己换了权限档（计划批准后它就不在计划模式了）：这个进程算作按新档开的，
        后面同一档的消息接着用它，不用为此换进程。只在原来确实是 old 档时才改。"""
        with self.lock:
            if self.parts[_TIER_AT] != old:
                return False
            self.parts[_TIER_AT] = new
            self.key = _kept_key(self.parts)
            return True

    def offer(self, job):
        """把一轮交给这个进程。接下了返回 None；不接就说原因：closed（进程在关或已经关了）、settings（要换进程）。"""
        with self.lock:
            if not self.accepting:
                return "closed"
            if not job.wake:
                # 压缩不带思考等级，照这个进程现有的设置做，不算换设置
                same = job.compact or job.key == self.key
                # 思考等级换成另一档可以在线切；从指定的一档改回「按默认」要换进程，才会重新读用户自己的设置
                # （T3 Code：canApplyClaudeSelectionLive）
                cleared = not job.compact and not job.effort and bool(self.effort)
                if not same or cleared or job.native_id != self.native or not set(job.dirs) <= self.dirs:
                    return "settings"
            job.kept = self
            self.jobs.put(job)
            return None

    def take(self, closing=False):
        """取下一轮。closing：没有就此关门，和「刚好有一轮送来」不会交错。"""
        with self.lock:
            try:
                return self.jobs.get_nowait()
            except queue.Empty:
                if closing:
                    self.accepting = False
                return None

    def close(self):
        self.wanted = True
        self.retire = True
        self.abort = True
        self.stop.set()

    def open_for_more(self):
        return self.keepable and not self.retire and not self.adapter._shutdown

    def process(self):
        return getattr(getattr(self.client, "_transport", None), "_process", None)

    def track(self, frame):
        """记下消息编号，和后台任务的开始、结束（task_started / task_notification / task_updated / background_tasks_changed）。"""
        if not isinstance(frame, dict):
            return
        if isinstance(frame.get("uuid"), str) and frame.get("type") in ("user", "assistant"):
            self.uuids.add(frame["uuid"])
        if frame.get("type") != "system":
            return
        kind = frame.get("subtype")
        if kind == "background_tasks_changed" and isinstance(frame.get("tasks"), list):
            # 整张后台任务表：有的任务结束时不单独通知，靠它对账。前台的子代理不在表里，不能据此删。
            listed = {t.get("task_id"): t for t in frame["tasks"] if isinstance(t, dict) and t.get("task_id")}
            for task, row in list(self.tasks.items()):
                if row["bg"] and row["type"] != "local_agent" and task not in listed:
                    del self.tasks[task]
            for task, row in listed.items():
                self.tasks.setdefault(task, {"type": row.get("task_type") or row.get("type") or "",
                                             "desc": str(row.get("description") or "")[:120], "bg": True})
            return
        task = frame.get("task_id")
        if not task:
            return
        if kind == "task_started":
            self.tasks[task] = {"type": frame.get("task_type") or "", "desc": str(frame.get("description") or "")[:120],
                                "bg": frame.get("is_backgrounded") is not False}
        elif kind == "task_notification":
            self.tasks.pop(task, None)
        elif kind == "task_updated":
            patch = frame.get("patch")
            if isinstance(patch, dict):
                if patch.get("status") in _TASK_ENDED:
                    self.tasks.pop(task, None)
                elif patch.get("is_backgrounded") is True and task in self.tasks:
                    self.tasks[task]["bg"] = True

    def background(self):
        """后台还在跑的任务（前台的子代理和命令随这一轮走，不算）。"""
        return [row for row in self.tasks.values() if row["bg"]]

    def lost(self):
        return [row["desc"] or {"local_bash": "一个后台命令", "local_agent": "一个子代理"}.get(row["type"], "一个后台任务")
                for row in self.background()]

    def pending_work(self):
        """后台还有没有活。关掉进程会把它们一起杀掉（T3 Code：backgroundTasksEndWithProcess），所以有就不关。"""
        query = getattr(self.client, "_query", None)
        return bool(self.background() or self.crons or time.monotonic() < self.wake_until or self.pre
                    or getattr(query, "background_agents_running", False) is True
                    or getattr(query, "_session_state", None) == "running")

    def missed_transcript(self):
        """原会话有没有被别处写过（比如这段时间在终端里接着聊了又关掉）。这个进程不知道那几轮，接着用会写出分叉。
        做法照 T3 Code 的 claudeTranscriptHasUnseenMessages：从记录文件末尾找到这个进程收发过的最后一条，
        它后面还有别的对话内容就是被写过。读不到、对不上的一律当没有。"""
        if not self.native or not self.uuids:
            return False
        try:
            base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
            path = next(iter(base.glob("*/" + self.native + ".jsonl")), None)
            if path is None:
                return False
            with path.open("rb") as f:
                size = f.seek(0, 2)
                start = max(0, size - _TRANSCRIPT_TAIL)
                f.seek(start)
                lines = f.read().split(b"\n")
        except OSError:
            return False
        lines.pop()                 # 最后一段是空的，或者是它正在写的半行
        if start:
            lines = lines[1:]
        anchored, unseen = False, 0
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("type") not in ("user", "assistant") or not isinstance(row.get("uuid"), str):
                continue
            if row["uuid"] in self.uuids:
                anchored, unseen = True, 0
            elif not (row.get("isSidechain") or row.get("isMeta") or row.get("isCompactSummary")):
                unseen += 1
        return anchored and unseen > 0

    async def sink_now(self):
        """这一刻该把确认交给哪一轮的界面。它自己接着干、对话台还没来接时，等一等。"""
        for _ in range(600):
            if self.job is not None:
                return self.job.sink
            if not self.open_for_more():
                break
            await asyncio.sleep(0.1)
        return None

    def suggested(self, text):
        """「下一句建议」在一轮的结果之后才来。新的一轮已经开始、还没出结果时到的，是上一轮迟到的，不要。"""
        if self.job is not None and not self.answered:
            return
        job = self.job or self.last
        if job is not None and job.suggest:
            job.suggest(text)

    def ask_wake(self):
        """它自己又开始干活了（后台的活有了进展、到点叫醒）：请对话台开一轮来接。
        True：开了；False：这会儿正有别的一轮要开始，等它来接；None：没有人会来接。"""
        wake = getattr(getattr(self.last.sink, "desk", None), "tool_resumed", None)
        if not callable(wake):
            return None
        try:
            return wake(self.thread_id, "claude", self.native)
        except Exception:
            return None


_CLAUDE_BUSY = ("这个对话的 Claude Code 原会话正在别的窗口里开着（比如终端里的 Claude Code）。两边同时写，"
                "这里的消息会落到被丢下的分支上，那边和这里之后都看不到。请先在那边退出这个会话或关掉那个窗口，"
                "再在这里重发；这条消息已经留在对话里。")


def _process_started(pid: int) -> str:
    """Windows 上进程的创建时间（FILETIME 整数，和 Claude Code 记的 procStart 是同一个数）；进程不在了返回空。"""
    if os.name != "nt" or not isinstance(pid, int) or pid <= 0:
        return ""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION：只查，不能动它
    if not h:
        return ""
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # 259 = 还在运行
            return ""
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(h, *(ctypes.byref(x) for x in times)):
            return ""
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        k.CloseHandle(h)


def claude_session_open_elsewhere(session_id: str, base: Path | None = None) -> int | None:
    """Claude Code 每个进程在 ~/.claude/sessions/<pid>.json 里登记自己开着的会话（sessionId、procStart）。
    进程还活着、启动时间也对得上才算开着，免得进程号被别的程序复用时误判。返回那个进程号。"""
    if not session_id:
        return None
    if base is None:
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
    try:
        files = list(base.glob("*.json"))
    except OSError:
        return None
    for f in files:
        try:
            d = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or d.get("sessionId") != session_id:
            continue
        if str(d.get("entrypoint") or "").startswith("sdk"):
            continue   # 用 SDK 起的进程（包括对话台自己刚结束、还在退出的那个）也会登记；只认用户开着的窗口
        pid, start = d.get("pid"), str(d.get("procStart") or "")
        if isinstance(pid, int) and pid != os.getpid() and start and _process_started(pid) == start:
            return pid
    return None


class ClaudeAdapter:
    name = "claude"
    takes_context = True    # 「用户在手机上」这类说明单独成一块发，不混进用户的话里
    MODES = [("default", "按 Claude 的默认设置"), *_LABELS.items()]

    @staticmethod
    def tiers():
        return _tier_rows({"ask": "使用 Claude 默认审批规则，部分只读操作无需确认。",
                           "auto": "由 Claude 审查，能否使用还取决于模型和设置。",
                           "full": "跳过常规审批，仍受 Claude 自身限制。"},
                          {} if _claude_has_auto() else {"auto": _NO_CLAUDE_AUTO})

    def __init__(self):
        self._live: dict[str, tuple] = {}   # 对话编号 → (事件循环, 客户端)
        self._tails = {}  # 已答完、仅等建议的 SDK 客户端。新一轮续接前先关掉旧进程。（只在这个 SDK 不支持常驻时用）
        self._kept = {}   # 对话编号 → 这个对话开着的 Claude Code 进程
        self._lost = {}   # 对话编号 → 上一个进程意外退出时丢了哪些后台的活（下一轮告诉 Claude）
        self._lock = threading.Lock()
        self._sessions = set()
        self._shutdown = False
        self._commands = []
        self.commands_version = 0
        self._catalog_lock = threading.Lock()
        self._catalog = None

    def commands(self):
        return self._commands

    def supports_compact(self, native_id):
        return True

    @staticmethod
    def available() -> tuple[bool, str]:
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError:
            return False, "没装 Claude Agent SDK：运行 python -m pip install --user claude-agent-sdk"
        return True, ""

    async def _model_info(self):
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
        quiet_sdk()
        # 只取 initialize，不发 query，不加载工作区设置或挂接项目工具。
        with tempfile.TemporaryDirectory() as cwd:
            opts = ClaudeAgentOptions(cwd=cwd, setting_sources=[], cli_path=tool_prefs.exe("claude") or None,
                                      extra_args={"no-session-persistence": None, "strict-mcp-config": None},
                                      max_buffer_size=_CLAUDE_MAX_MESSAGE)
            async with self._connect(ClaudeSDKClient(options=opts)) as client:
                return (await client.get_server_info() or {}).get("models") or []

    @staticmethod
    def _model_rows(info, levels):
        rows = {name: {"id": name, "label": name.title()} for name in ("opus", "sonnet", "haiku")}
        default = ""
        for item in info:
            if not isinstance(item, dict):
                continue
            name = item.get("value")
            if not isinstance(name, str) or not name:
                continue
            if name == "default":
                default = item.get("resolvedModel")
                continue
            row = rows.setdefault(name, {"id": name, "label": item.get("displayName") or name})
            offered = item.get("supportedEffortLevels")
            if item.get("supportsEffort") and isinstance(offered, list):
                row["efforts"] = [v for v in levels if v in offered]
        if default:
            match = next((m.get("value") for m in info if isinstance(m, dict)
                          and m.get("value") in rows and default in (m.get("value"), m.get("resolvedModel"))), None)
            if match:
                rows[match]["default"] = True
        return list(rows.values())

    def models(self) -> list[dict]:
        with self._catalog_lock:
            if self._catalog and time.monotonic() < self._catalog[0]:
                return self._catalog[1]
            try:
                from claude_agent_sdk.types import EffortLevel
                info = asyncio.run(asyncio.wait_for(self._model_info(), 12))
                rows = self._model_rows(info, get_args(EffortLevel))
            except Exception:
                rows = self._model_rows([], ())
            self._catalog = time.monotonic() + 300, rows
            return rows

    keeps_process = True   # 调度器据此知道：这家会在两轮之间自己接着干，要它来开一轮接住（wake）

    def run_turn(self, *, thread_id, cwd, native_id, model, mode, history, tools_used, user_text, sink,
                 mcp=None, attachments=None, compact=False, effort="", human=True, wake=False, context="") -> dict:
        previous = self._tails.get(thread_id)
        if previous:
            stop, worker = previous
            stop.set()
            worker.join(timeout=25)  # SDK 自身的退出清理有约 20 秒的最坏上限。
            if worker.is_alive():
                raise RuntimeError("Claude 上一轮进程还在退出，请稍后重试")
        if native_id and claude_session_open_elsewhere(native_id):
            raise RuntimeError(_CLAUDE_BUSY)   # 和 Codex 的「active writer」一样：宁可停下说清楚，不让这一轮悄悄丢掉
        tier = normalize_mode(self.name, mode)
        if tier == "auto" and not _claude_has_auto():
            tier = "ask"
            sink.item("permission-mode", "notice", _NO_CLAUDE_AUTO)
        attachments = attachments or []
        asks = getattr(sink, "suggest", None)
        dirs = {str(Path(a["path"]).parent) for a in attachments}
        root = getattr(getattr(sink, "desk", None), "attach_dir", None)
        if isinstance(root, Path):
            own = root / str(thread_id)
            try:
                own.mkdir(parents=True, exist_ok=True)
                dirs.add(str(own))
            except OSError:
                pass
        job = _Job(thread_id=thread_id, cwd=cwd, native_id=native_id or "", model=model or "", tier=tier,
                   history=history, tools_used=tools_used, user_text=user_text, sink=sink, mcp=mcp,
                   attachments=attachments, compact=compact, effort=effort or "", human=human, wake=wake,
                   dirs=sorted(dirs), context=context or "",
                   # 建议只在续接已有会话的普通轮次里要；启动参数则看对话台的总开关，免得每轮一变就要换进程
                   suggest=asks if native_id and not compact else None,
                   launch_suggest=bool(asks) or getattr(getattr(sink, "desk", None), "_suggest_enabled", None) is True)
        job.parts = [cwd, tier, mcp, job.launch_suggest, tool_prefs.exe("claude") or "",
                     _claude_chrome((mcp or {}).get("hidden_servers") or ())]
        job.key = _kept_key(job.parts)
        for _ in range(3):
            self._attach(job)
            try:
                return self._await(job)
            except _Reopen:
                job.answer = Future()
        raise RuntimeError("Claude Code 进程没能接下这一轮，请重发")

    @staticmethod
    def _await(job):
        """等这一轮的结果。进程的线程没了、结果却没出来（不该发生的漏网情况），报错而不是一直等。"""
        while True:
            try:
                return job.answer.result(timeout=1)
            except TimeoutError:
                kept = getattr(job, "kept", None)
                if kept is not None and not kept.thread.is_alive() and not job.answer.done():
                    raise RuntimeError("Claude Code 进程意外结束了，这一轮没有结果，请重发") from None

    def fork_native(self, native_id, cwd, answer, latest) -> str:
        """把原会话抄成一个新会话，返回新会话的编号；找不准分叉点就返回空（由对话台改按历史交接）。
        照 T3 Code（ClaudeAdapterV2.ts 的 forkSession）：用 SDK 的 fork_session，抄到指定的那条消息为止。
        latest：原会话正好停在要分叉的地方，整个抄。否则在原会话记录里找这一轮最后那条回答，恰好找到一处才用。"""
        from claude_agent_sdk import fork_session, get_session_messages

        def attempt(directory):
            upto = None
            if not latest:
                want = (answer or "").strip()
                hits = [m.uuid for m in get_session_messages(native_id, directory=directory)
                        if m.type == "assistant" and not m.parent_tool_use_id and _claude_said(m.message) == want]
                if not want or len(hits) != 1:
                    return ""
                upto = hits[0]
            return fork_session(native_id, directory=directory, up_to_message_id=upto).session_id
        try:
            return attempt(cwd)
        except FileNotFoundError:
            return attempt(None)        # 不在这个目录名下：到所有项目里找这个会话

    def release(self, thread_id) -> bool:
        """关掉这个对话开着的进程（连后台的活）。回退、新会话、归档、用户要停后台时用。"""
        with self._lock:
            kept = self._kept.get(thread_id)
        if kept is None:
            return False
        kept.close()
        kept.thread.join(timeout=25)
        return True

    def background(self, thread_id) -> list:
        """这个对话后台还在跑的活（给界面看）。"""
        kept = self._kept.get(thread_id)
        return kept.lost() if kept is not None and kept.thread.is_alive() else []

    def _attach(self, job):
        """把这一轮交给这个对话开着的进程；没有，或者它给不了这一轮要的设置，就开一个新的。"""
        with self._lock:
            if self._shutdown:
                raise RuntimeError("Claude interrupted")
            kept = self._kept.get(job.thread_id)
        if kept is not None:
            # 原会话被别处写过（比如在终端里接着聊过）：这个进程不知道那几轮，要换进程，按「换设置」一样对待
            reason = "settings" if not job.wake and kept.missed_transcript() else kept.offer(job)
            if reason is None:
                return
            if reason == "settings" and kept.pending_work():
                # 「再发一次就照办」只认用户本人、同一组设置；别的对话发来的消息、子任务通知不算确认
                confirmed = (job.human and kept.refused_key == job.key
                             and time.monotonic() - kept.refused <= _KEEP_CONFIRM)
                if not confirmed:
                    if job.human:
                        kept.refused, kept.refused_key = time.monotonic(), job.key
                    raise RuntimeError(_CLAUDE_KEEPS_WORK)   # T3 Code：ClaudeBackgroundWorkBlocksQueryReplacementError
            kept.close()
            kept.thread.join(timeout=25)
            if kept.thread.is_alive():
                raise RuntimeError("Claude 上一轮进程还在退出，请稍后重试")
        if job.wake:
            # 要接的那个进程已经不在了，没有东西可接
            job.answer.set_result({"native_id": job.native_id, "error": None})
            return
        kept = _Kept(self, job)
        with self._lock:
            if self._shutdown:
                raise RuntimeError("Claude interrupted")
            self._kept[job.thread_id] = kept
            kept.thread.start()     # 在锁里启动：关闭时拿到的名单里不会有还没启动的线程

    steer_marks_human = True   # 调度器会告诉这里：这条消息（开头的或插进来的）是用户本人说的，还是别的对话里的 AI 发来的

    def steer(self, thread_id, text, attachments=None, human=False, context="") -> bool:
        """往正在跑的这一轮里插话：Claude Code 等手上这个工具调用做完就读到（priority=next，不打断工具）。
        human：用户本人说的话要如实标出来。经 SDK 发进去的消息默认没有来源，Claude Code 只把它夹在工具输出后面；
        标了「人」它才会像在终端里那样告诉模型「用户在你干活途中发来消息，请在继续的同时回应」（2026-12-21 实测）。"""
        live = self._live.get(thread_id)
        if not live:
            return False
        word = text.strip().split(None, 1)[0] if text.strip().startswith("/") else ""
        if word and any(c.get("name", "").casefold() == word[1:].casefold() for c in self._commands):
            return False    # 命令和技能插进一轮中间不会被当命令执行：留到这一轮做完再发（T3 Code 也是）
        loop, client = live
        atts = attachments or []
        files = [a for a in atts if a.get("kind") != "image"]
        if files:
            text += "\n\n用户附上了这些文件（需要时直接读取）：\n" + "\n".join(f"- {a['name']}：{a['path']}" for a in files)
        kept = self._kept.get(thread_id)
        uid = str(uuid.uuid4())

        async def send():
            # 和收尾在同一个循环里排着队：这一轮已经确定不再读了，就不往里送，让它照常排队
            if self._live.get(thread_id) is not live:
                raise RuntimeError("这一轮已经在收尾")
            if kept is not None and kept.client is client:
                await _to_background(client, list(kept.front))
            await client.query(_with_images(text, [a for a in atts if a.get("kind") == "image"], priority="next",
                                            human=human, uid=uid, context=context))
            if kept is not None and kept.client is client:
                kept.steers[uid] = text
                kept.uuids.add(uid)

        sending = asyncio.run_coroutine_threadsafe(send(), loop)
        try:
            sending.result(timeout=15)
            return True
        except Exception:
            sending.cancel()        # 没写进去就撤掉，免得改成排队之后又发出去一遍
            return False

    def interrupt(self, thread_id) -> bool:
        live = self._live.get(thread_id)
        if not live:
            return False
        loop, client = live
        asyncio.run_coroutine_threadsafe(client.interrupt(), loop)
        return True

    @asynccontextmanager
    async def _connect(self, client):
        session = _ClaudeSession(client)
        with self._lock:
            if self._shutdown:
                raise RuntimeError("Claude interrupted")
            self._sessions.add(session)
        try:
            try:
                async with client as connected:
                    # SDK 在 disconnect 时会清空 _transport，先保存它启动的进程对象。
                    session.process = session.child()
                    try:
                        yield connected
                    finally:
                        session.task = None  # __aexit__ 会 await disconnect()，不要再取消。
            except asyncio.CancelledError:
                if not session.stopping:
                    raise
                raise RuntimeError("Claude interrupted") from None
            finally:
                session.task = None
                process = session.process or session.child()
                if process is not None and process.returncode is None:
                    await process.wait()
        finally:
            with self._lock:
                self._sessions.remove(session)
                session.done.set()

    def shutdown(self, deadline):
        kill_at = _kill_at(deadline)
        with self._lock:
            self._shutdown = True
            sessions = list(self._sessions)
            tails = list(self._tails.values())
            kept = list(self._kept.values())
            for stop, _ in tails:
                stop.set()
            for one in kept:
                one.close()
            for session in sessions:
                session.loop.call_soon_threadsafe(session.stop, kill_at)
        for session in sessions:
            if not session.done.wait(max(0, deadline - time.monotonic())):
                raise TimeoutError("Claude 客户端还没退出")
        for _, worker in tails:
            worker.join(max(0, deadline - time.monotonic()))
            if worker.is_alive():
                raise TimeoutError("Claude 建议线程还没退出")
        for one in kept:
            one.thread.join(max(0, deadline - time.monotonic()))
            if one.thread.is_alive():
                raise TimeoutError("Claude 客户端还没退出")

    def _launch(self, kept, job):
        """这个进程的启动设置。确认和归属这些回调不绑在某一轮上：进程会跨好几轮。"""
        from claude_agent_sdk import ClaudeAgentOptions, PermissionResultAllow, PermissionResultDeny
        names, parents, titles = kept.names, kept.parents, kept.titles
        mcp, attachments = job.mcp, job.attachments

        async def can_use_tool(tool, args, context):
            sink = await kept.sink_now()
            if sink is None:
                return PermissionResultDeny(message="对话台没有在看这一轮", interrupt=False)

            def agent_sink(parent):
                return _SubagentSink(sink, parent, names.get(parent), titles.get(parent)) if parent else sink

            req = {"tool": tool, "title": getattr(context, "title", None) or tool,
                   "detail": _tool_detail(tool, args), "reason": getattr(context, "decision_reason", None) or ""}
            parent = (parents.get(getattr(context, "tool_use_id", None))
                      or getattr(context, "parent_tool_use_id", None) or getattr(context, "agent_id", None))
            questions = _questions(args) if tool == "AskUserQuestion" else []
            if questions:
                # 和 Claude Code 对话框里一样给一个能点选的提问框，把答案交回工具。
                # 原样放行而不带答案的话，工具只会得到「The user did not answer the questions.」
                decision, answers = await asyncio.to_thread(agent_sink(parent).ask, {**req, "questions": questions})
                if decision == "accept" and answers:
                    return PermissionResultAllow(updated_input={**args, "answers": answers})
                return PermissionResultDeny(message="用户没有回答这些问题", interrupt=decision == "cancel")
            plan = _plan_text(args) if tool == "ExitPlanMode" else ""
            if plan:
                # 和 Claude Code 对话框里一样把计划摆出来等批准；不批准时把用户写的修改意见交回去，它改完会再来问。
                decision, answers = await asyncio.to_thread(agent_sink(parent).ask, {**req, "plan": plan})
                allow, message, interrupt, tier = _plan_reply(decision, answers)
                if not allow:
                    return PermissionResultDeny(message=message, interrupt=interrupt)
                # 批准后 Claude Code 自己退出计划模式（2026-12-21 实测会来一条 permissionMode: default 的状态帧）。
                # 只有这个对话本来就是「先出计划」档、又是主对话自己的计划时，才把同桥记的档和进程的档跟着改：
                # 别的档下它自己进的计划模式，批准后回到原来那档，不该被改成「每次都问」。
                # 「改文件不用再问」：本来就不问（自动改文件、自动审查、完全放开）时不发，免得反而把权限改小了。
                ups = _plan_edits() if tier == "edits" and kept.parts[_TIER_AT] not in ("edits", "auto", "full") else None
                planned = not parent and kept.retier("plan", tier)
                approved = getattr(getattr(sink, "desk", None), "plan_approved", None) if planned else None
                if approved:
                    try:
                        await asyncio.to_thread(approved, kept.thread_id, tier)
                    except Exception:   # 记档没记上不该让已经批准的计划变成失败
                        pass
                return PermissionResultAllow(updated_input=args, updated_permissions=ups)
            decision = await asyncio.to_thread(agent_sink(parent).approval, req)
            if decision in ("accept", "acceptForSession"):
                ups = list(getattr(context, "suggestions", None) or []) if decision == "acceptForSession" else None
                return PermissionResultAllow(updated_input=args, updated_permissions=ups)
            return PermissionResultDeny(message="用户拒绝了这个操作", interrupt=decision == "cancel")

        extra = {}
        # 权限请求可能先于 AssistantMessage。PreToolUse 只记录归属，不返回任何权限决定。
        try:
            from claude_agent_sdk import HookMatcher
        except ImportError:
            pass
        else:
            async def remember_agent(event, tool_use_id, context):
                agent = event.get("agent_id")
                key = event.get("tool_use_id") or tool_use_id
                if agent and key:
                    parents.setdefault(key, agent)
                    names.setdefault(agent, event.get("agent_type"))
                return {}

            async def note_crons(event, tool_use_id, context):
                # 每轮结束时 Claude Code 报这个进程里的定时任务清单；有就不能关进程（T3 Code：sessionCronNativeThreads）
                crons = event.get("session_crons") if isinstance(event, dict) else None
                if isinstance(crons, list):
                    kept.crons = bool(crons)
                return {}

            extra["hooks"] = {"PreToolUse": [HookMatcher(hooks=[remember_agent])], "Stop": [HookMatcher(hooks=[note_crons])]}
        import warnings
        try:  # 查询工具放进白名单、不经确认回调，正是这里想要的；SDK 对此的提醒不用打出来
            from claude_agent_sdk import CanUseToolShadowedWarning
            warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)
        except ImportError:
            pass
        if mcp:
            # 查询和签收结果不用逐次确认
            extra["mcp_servers"] = _servers(mcp)
            extra["allowed_tools"] = ["mcp__syncbridge__" + name for name in _PASSIVE_TOOLS]
            if mcp.get("hidden_skills"):
                extra["settings"] = json.dumps({"skillOverrides": dict.fromkeys(mcp["hidden_skills"], "off")})
            if mcp.get("hidden_servers"):
                # 「mcp__服务名」会禁掉这个服务的全部工具；2026-12-20 实测：禁了之后 ToolSearch 也搜不到它
                extra["disallowed_tools"] = ["mcp__" + name for name in mcp["hidden_servers"]]
        if _claude_chrome((mcp or {}).get("hidden_servers") or ()):
            extra["extra_args"] = {"chrome": None}
        if job.dirs:
            extra["add_dirs"] = job.dirs
        if job.effort:
            extra["effort"] = job.effort
        return ClaudeAgentOptions(cwd=job.cwd, model=job.model or None, resume=job.native_id or None,
                                  cli_path=tool_prefs.exe("claude") or None,   # 工具接入页里指定了程序位置就用它
                                  max_buffer_size=_CLAUDE_MAX_MESSAGE,         # 一张截图的工具结果就超过默认的 1 MB
                                  permission_mode=_CLAUDE_MODES.get(job.tier, "default"), can_use_tool=can_use_tool,
                                  include_partial_messages=True, setting_sources=["user", "project", "local"],
                                  # Claude Code 自己的提示词（照 T3 Code：preset 加 append）。不给 append 时它第一句是
                                  # 「You are a Claude agent, built on Anthropic's Claude Agent SDK.」；给了才是
                                  # 「You are Claude Code, Anthropic's official CLI for Claude, running within the Claude
                                  # Agent SDK.」。终端里那句（没有后半句）只在交互式终端里出现，经 SDK 起的进程拿不到
                                  # （2026-12-22 截下三种启动方式发出的请求比对：别的段落一字不差）。
                                  system_prompt={"type": "preset", "preset": "claude_code",
                                                 "append": _SB_RUNTIME.format(harness="Claude Code")},
                                  # 主问题答完后接着等后台子代理；SDK 也靠它记着哪些消息还没答完
                                  wait_for_background_agents=True, **extra)

    async def _serve(self, kept):
        """一个 Claude Code 进程的一生：打开，一轮接一轮地干，空闲够久、后台也没活了才关。"""
        quiet_sdk()
        from claude_agent_sdk import ClaudeSDKClient
        kept.loop = asyncio.get_running_loop()
        kept.received = asyncio.Event()
        job = kept.take()
        opts = self._launch(kept, job)
        suggest = kept.suggested if job.launch_suggest else None
        kept.trace = trace = _suggest_trace(job.sink, bool(suggest), job.native_id)
        transport = _claude_transport(opts, suggest, kept.received, trace) if suggest or trace else {}
        kept.suggest_on = lambda: bool(transport) and transport["transport"].enabled
        async with self._connect(ClaudeSDKClient(options=opts, **transport)) as client:
            kept.client = client
            query = getattr(client, "_query", None)
            # 两轮之间要自己看着它的输出、知道哪些消息还没答完；这个 SDK 给不了就照旧一轮一关
            kept.keepable = (callable(getattr(query, "receive_frame", None)) and hasattr(query, "unanswered_prompts")
                             and _frame_tools() is not None)
            # 复用握手结果补齐描述，不另起会话，也不发探测消息。
            try:
                info = await client.get_server_info() or {}
                kept.details = {c["name"]: c for c in command_rows(info.get("commands"))}
            except Exception:
                kept.details = {}  # 旧版 SDK 可能不提供握手信息，仍可从 init 取名字。
            if kept.details:
                self._commands = list(kept.details.values())
                self.commands_version += 1
            try:
                while job is not None:
                    await self._one_turn(kept, client, job)
                    if not kept.open_for_more():
                        break
                    job = await self._between_turns(kept, client)
            finally:
                with kept.lock:
                    kept.accepting = False      # 一离开就关门：收尾要几秒，这期间送来的一轮不能收下又作废
            if kept.tail is not None:
                await self._wait_suggestion(kept, kept.tail)

    async def _between_turns(self, kept, client):
        """两轮之间：进程开着，看着它。有新的一轮就交回去；它自己又开始干活（后台的活有了进展、到点叫醒）就请对话台
        开一轮来接；空闲满两分钟、后台也没有活了就返回 None，关掉。"""
        import anyio
        parse_message, starts_turn = _frame_tools()
        query = client._query
        idle_at, ask_at, asked = time.monotonic(), 0.0, 0
        while True:
            if not kept.open_for_more():
                return None
            job = kept.take()
            if job is not None:
                return job
            if kept.pre and not kept.orphan:
                if time.monotonic() >= ask_at:
                    answer = await asyncio.to_thread(kept.ask_wake) if asked < 3 else None
                    if answer is None:
                        # 这个对话归档了、换了工具、换了会话，或者开了三次都没人来接：读掉不要。下一轮开始时复位。
                        kept.pre, kept.orphan = [], True
                    elif answer:
                        asked, ask_at = asked + 1, time.monotonic() + 10    # 开了一轮，等它来接
                    else:
                        ask_at = time.monotonic() + 1                       # 上一轮还在收尾：马上再问
                await asyncio.sleep(_KEEP_POLL)
                continue
            frame = await query.receive_frame(anyio.current_time() + _KEEP_POLL)
            if frame is None:
                process = kept.process()
                if process is None or process.returncode is not None:
                    # 进程自己没了。这一刻刚好送来的一轮不能交给它：让发的人换一个进程再来
                    late = kept.take(closing=True)
                    if late is not None and not late.answer.done():
                        late.answer.set_exception(_Reopen())
                    return None
                if time.monotonic() - idle_at >= _KEEP_IDLE:
                    if kept.pending_work():
                        idle_at = time.monotonic()      # 后台还有活：过一个周期再看（T3 Code：idle-release-deferred）
                        continue
                    late = kept.take(closing=True)
                    if late is None:
                        kept.wanted = True              # 空闲够久、后台没活：正常关
                    return late
                continue
            idle_at = time.monotonic()
            kept.track(frame)
            if kept.orphan:
                continue
            # 主线程开始了新的一轮，或者后台的子代理有了输出：都要有一轮来接
            if starts_turn(frame) or frame.get("type") in ("user", "assistant", "stream_event"):
                message = parse_message(frame)
                if message is not None:
                    if not kept.pre:
                        asked, ask_at = 0, 0.0
                        kept.wake_until = 0.0           # 约好的叫醒已经来了
                    kept.pre.append(message)

    async def _read(self, kept, client, job, stopped):
        """读一轮的消息。照 T3 Code：用户发起的一轮在结果处结束（还有没读到的插话就接着等），后台的子代理接着跑，
        它们之后的输出由「它自己接着干」的那一轮来接；那种轮读到 Claude Code 空闲、后台没有子代理为止。"""
        import anyio
        parse_message, _ = _frame_tools()
        from claude_agent_sdk._internal.query import queued_turn_count
        query = client._query
        last = time.monotonic()
        seen_result = asking = False
        while not kept.abort:
            frame = await query.receive_frame(anyio.current_time() + _KEEP_POLL)
            now = time.monotonic()
            if frame is None:
                process = kept.process()
                if process is None or process.returncode is not None:
                    return                          # 进程没了
                state, quiet = query.consumed_session_state, now - last
                calm = (state in (None, "idle") and not query.background_agents_running
                        and not query.unanswered_prompts)
                if job.wake:
                    if calm and quiet >= _WAKE_QUIET and (state == "idle" or seen_result or not kept.job_frames):
                        return
                elif stopped() and state in (None, "idle") and quiet >= 1.0:
                    return                          # 停下了，Claude Code 没再给结果就空闲了
                elif seen_result and calm and quiet >= 5:
                    return                          # 结果早出过了，剩下那条消息 Claude Code 自己丢掉了
                elif calm and state == "idle" and quiet >= 15:
                    return                          # 发进去的消息被它丢了（比如被钩子拦下），也没给结果：不能一直等
                if asking and quiet >= _STALL and state != "requires_action":
                    raise RuntimeError(f"Claude 十分钟没有任何回应，这一轮先停下。请重发，或者换个模型再试。")
                continue
            last = now
            kept.track(frame)
            if frame.get("sdk_host_only"):
                continue
            # 向模型发了请求之后一直没有下文才算「没回应」；工具自己跑得久不算
            asking = frame.get("type") == "system" and frame.get("subtype") == "status" and frame.get("status") == "requesting"
            message = parse_message(frame)
            if message is None:
                continue
            kept.job_frames += 1
            yield message
            if frame.get("type") == "result":
                seen_result = True
                if not job.wake and (stopped() or (not query.unanswered_prompts and not queued_turn_count(frame))):
                    return

    async def _wait_suggestion(self, kept, job):
        """不支持常驻时的老办法：回答已经交回去了，只为等一句「下一句建议」再留一会儿。"""
        trace, sink = kept.trace, job.sink
        deadline = time.monotonic() + _SUGGEST_TIMEOUT
        cancelled = getattr(sink, "cancelled", None)
        desk = getattr(sink, "desk", None)
        while not kept.received.is_set():
            if (kept.stop.is_set() or (isinstance(cancelled, threading.Event) and cancelled.is_set())
                    or getattr(desk, "closing", False) is True):
                if trace:
                    trace("wait=cancelled")
                break
            if time.monotonic() >= deadline:
                if trace:
                    trace("wait=timeout")
                break
            try:
                await asyncio.wait_for(kept.received.wait(), timeout=0.1)
            except asyncio.TimeoutError:
                continue

    async def _one_turn(self, kept, client, job):
        from claude_agent_sdk import (AssistantMessage, ResultMessage, StreamEvent, SystemMessage, TextBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)
        try:
            from claude_agent_sdk import RateLimitEvent
        except ImportError:   # 旧版 SDK 没有额度事件
            RateLimitEvent = ()
        thread_id, sink, attachments, compact = job.thread_id, job.sink, job.attachments, job.compact
        kept.job = job              # 第一件事就登记：后面任何一步出错，这一轮都有人给它一个结果
        kept.answered, kept.orphan, kept.job_frames = False, False, 0
        kept.steers.clear()
        kept.front.clear()
        kept.received.clear()
        names, parents, mcp_calls, titles = kept.names, kept.parents, kept.mcp_calls, kept.titles
        if not job.wake and job.model != kept.model:
            try:    # 换模型：在开着的进程上直接切，后台的活不受影响
                await client.set_model(job.model or None)
                kept.model = job.model
            except Exception:
                kept.job, kept.retire = None, True
                with kept.lock:
                    kept.accepting = False
                job.answer.set_exception(_Reopen())
                return
        if not job.wake and not compact and job.effort and job.effort != kept.effort:
            try:    # 换思考等级：也在开着的进程上直接切
                await _set_effort(client, job.effort)
                kept.effort = job.effort
            except Exception:
                kept.job, kept.retire = None, True
                with kept.lock:
                    kept.accepting = False
                job.answer.set_exception(_Reopen())
                return
        prompt = job.user_text
        ctx = handoff.as_text(job.history, job.tools_used) if job.history else ""
        if ctx:
            prompt = f"{ctx}\n\n[用户这一次的消息]\n{job.user_text}"
        files = [a for a in attachments if a.get("kind") != "image"]
        if files:
            prompt += "\n\n用户附上了这些文件（需要时直接读取）：\n" + "\n".join(f"- {a['name']}：{a['path']}" for a in files)
        lost = None if job.wake else self._lost.pop(thread_id, None)
        if lost:
            prompt = f"[同桥提示：{lost}。需要的话重新启动它们。]\n\n{prompt}"

        def agent_sink(parent):
            return _SubagentSink(sink, parent, names.get(parent), titles.get(parent)) if parent else sink

        session = kept.native or ""
        error = None
        boundary = None
        result_text = ""
        text_seq: dict[tuple, int] = {}      # 每条助手消息里第几段文字（流式片段与最终消息对上号）
        stream_block: dict[tuple, str] = {}
        final_seq: dict[tuple, int] = {}
        completed = False
        live = self._live[thread_id] = (kept.loop, client)
        pre, kept.pre = kept.pre, []      # 两轮之间它自己先说的，算进这一轮

        def stopped():
            cancelled = getattr(sink, "cancelled", None)
            return isinstance(cancelled, threading.Event) and cancelled.is_set()

        def done():
            if self._live.get(thread_id) is live:
                del self._live[thread_id]

        async def messages():
            for message in pre:
                yield message
            if job.wake:
                if any(isinstance(m, ResultMessage) for m in pre):
                    done()      # 它那一轮已经整个读到了
                    return
            else:
                if stopped():
                    done()      # 进程还在启动时就点了停止：这条不发了
                    return
                images = [a for a in attachments if a.get("kind") == "image"]
                uid = str(uuid.uuid4())
                kept.uuids.add(uid)
                # 和在 Claude Code 对话框里打字一样：用户本人发的消息带「人」的来源标记
                await client.query(_with_images(prompt, images, human=job.human, uid=uid,
                                                context=getattr(job, "context", "")))
            if kept.keepable:
                async for message in self._read(kept, client, job, stopped):
                    yield message
                done()
            else:
                async for message in _until_idle(client, stopped, done):
                    yield message

        async def give_up():
            """点了停止，Claude Code 十秒还没停下来：不等了，收尾关进程，免得一直卡在「正在停止」。"""
            while not stopped():
                await asyncio.sleep(0.2)
            await asyncio.sleep(_STOP_GRACE)
            kept.abort = True           # 读消息的循环看到就停；之后照常走 SDK 的关闭（关输入、等、再强行结束）
            if not kept.keepable:       # 老路没有可打断的读取，只能直接结束进程
                process = kept.process()
                if process is not None and process.returncode is None:
                    try:
                        process.kill()
                    except (ProcessLookupError, OSError):
                        pass

        guard = asyncio.ensure_future(give_up())
        try:
            currents, counted = {}, {}
            snapshot, snapshot_id, snapshot_model = {}, None, None
            async for msg in self._guarded(messages(), stopped):
                parent = getattr(msg, "parent_tool_use_id", None)
                target = agent_sink(parent)
                current = currents.get(parent, "")
                if isinstance(msg, SystemMessage):
                    kept.track(msg.data)
                    if msg.subtype == "task_started":
                        tool_id = msg.data.get("tool_use_id")
                        if tool_id and msg.data.get("task_id"):
                            names[msg.data["task_id"]] = names.get(tool_id) or msg.data.get("description")
                            titles[msg.data["task_id"]] = titles.get(tool_id) or _agent_title(msg.data.get("description"))
                    session = (msg.data or {}).get("session_id") or session
                    if msg.subtype == "init" and "slash_commands" in msg.data:
                        rows = command_rows(msg.data["slash_commands"])
                        self._commands = [kept.details.get(c["name"], c) for c in rows]
                        self.commands_version += 1
                    elif msg.subtype == "compact_boundary":
                        boundary = msg.data.get("compact_metadata") or {}
                elif isinstance(msg, StreamEvent):
                    ev = msg.event or {}
                    t = ev.get("type")
                    _count_stream(counted, parent, currents.get(parent) or current, t, ev, job.sink)
                    if t == "message_start":
                        message = ev.get("message") or {}
                        currents[parent] = message.get("id") or current
                        if not parent:
                            snapshot_id, snapshot_model = currents[parent], message.get("model")
                            snapshot = dict(message["usage"]) if isinstance(message.get("usage"), dict) else {}
                    elif not parent and t == "message_delta" and isinstance(ev.get("usage"), dict):
                        snapshot.update({k: v for k, v in ev["usage"].items() if v is not None})
                    elif t == "content_block_start" and (ev.get("content_block") or {}).get("type") == "tool_use":
                        if parent:
                            parents[ev["content_block"]["id"]] = parent
                    elif t == "content_block_start" and (ev.get("content_block") or {}).get("type") == "text":
                        n = text_seq.get((parent, current), 0)
                        text_seq[parent, current] = n + 1
                        stream_block[parent, current, ev.get("index")] = f"text:{current}:{n}"
                    elif t == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                        key = stream_block.get((parent, current, ev.get("index")))
                        if key:
                            target.text_delta(key, ev["delta"].get("text", ""))
                elif isinstance(msg, AssistantMessage):
                    mid = msg.message_id or current
                    if not parent:
                        if snapshot_id != mid:
                            snapshot, snapshot_id, snapshot_model = {}, mid, None
                        snapshot_model = getattr(msg, "model", None) or snapshot_model
                        if isinstance(getattr(msg, "usage", None), dict):
                            snapshot.update({k: v for k, v in msg.usage.items() if v is not None})
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text.strip():
                            # Claude Code 会把一条助手消息拆成几次推送：序号按消息累计，才和流式片段对得上
                            n = final_seq.get((parent, mid), 0)
                            final_seq[parent, mid] = n + 1
                            target.item(f"text:{mid}:{n}", "assistant", block.text, status="done")
                        elif isinstance(block, ToolUseBlock):
                            if parent:
                                parents[block.id] = parent
                            if block.name.startswith("mcp__"):
                                mcp_calls[block.id] = block.name.split("__", 2)[1]
                            if block.name in ("Agent", "Task"):
                                names[block.id] = (block.input.get("name") or block.input.get("subagent_type")
                                                   or block.input.get("description") or block.name)
                                title = _agent_title(block.input.get("description")) or _agent_title(block.input.get("prompt"))
                                if title:
                                    titles[block.id] = title
                                if not parent and not block.input.get("run_in_background"):
                                    kept.front.add(block.id)
                            if block.name == "ScheduleWakeup":      # 最长一小时后回来；进程关了就没人叫它了
                                kept.wake_until = max(kept.wake_until, time.monotonic() + 3700)
                            elif block.name == "CronCreate":
                                kept.wake_until = max(kept.wake_until, time.monotonic() + _KEEP_MAX_PIN)
                            if block.name == "TodoWrite" and isinstance(block.input.get("todos"), list):
                                # 有任务清单工具的 Claude Code 版本（照 T3 Code）：主线程的清单画成一张卡片
                                task_list(target, "plan:todo" if not parent else f"plan:todo:{parent}",
                                          [{"text": t.get("content"), "status": {"completed": "completed", "in_progress": "running"}.get(t.get("status"), "pending")}
                                           for t in block.input["todos"] if isinstance(t, dict)])
                            kind = "file_change" if block.name in FILE_TOOLS else "command"
                            data = {"tool": block.name}
                            if kind == "file_change":
                                p = block.input.get("file_path") or block.input.get("notebook_path") or ""
                                data["paths"] = [p] if p else []
                            else:
                                data["command"] = _tool_detail(block.name, block.input)
                            target.item(f"tool:{block.id}", kind, _tool_detail(block.name, block.input), data, "running")
                elif isinstance(msg, UserMessage):
                    if not isinstance(msg.content, list):
                        continue
                    for block in msg.content:
                        if isinstance(block, ToolResultBlock):
                            out = block.content if isinstance(block.content, str) else "\n".join(
                                c.get("text", "") for c in (block.content or []) if isinstance(c, dict))
                            if block.is_error and block.tool_use_id in mcp_calls:
                                out = "MCP 服务调用失败：" + mcp_calls[block.tool_use_id]
                            kept.front.discard(block.tool_use_id)
                            owner = agent_sink(parent or parents.get(block.tool_use_id))
                            owner.item(f"tool:{block.tool_use_id}", None, None,
                                       {"output": (out or "")[-20_000:], "exit_code": 1 if block.is_error else 0},
                                       "error" if block.is_error else "done")
                elif isinstance(msg, RateLimitEvent):
                    _record_claude_quota(sink, getattr(msg, "rate_limit_info", None))
                elif isinstance(msg, ResultMessage):
                    sink.usage = _claude_usage(msg, snapshot, snapshot_model)
                    completed = True
                    kept.answered = True
                    session = msg.session_id or session
                    result_text = msg.result or ""
                    # 以最后一个结果为准（插话时前面一段可能被切断）
                    error = (msg.result or "; ".join(map(str, msg.errors or [])) or (msg.subtype or "出错")) if msg.is_error else None
                    cancelled = getattr(sink, "cancelled", None)
                    if (error and msg.subtype == "error_during_execution" and isinstance(cancelled, threading.Event)
                            and cancelled.is_set()):
                        # 是用户点了停止：Claude Code 停下后回「执行中断」加内部诊断（[ede_diagnostic] …），不算出错
                        error = None
        finally:
            guard.cancel()
            done()
            kept.last, kept.job = job, None
        kept.native = session
        query = getattr(client, "_query", None)
        waiting = getattr(query, "_pending_prompts", None) or {}
        unread = [text for uid, text in kept.steers.items() if uid in waiting]      # 插进去了但 Claude 还没读到
        kept.steers.clear()
        if not completed and not error and not stopped() and not job.wake:
            # 进程没给结果就结束了（多半是它自己退出了），不能当成正常做完
            error = "Claude Code 没有给出结果就结束了，这一轮可能没做完。请重发。"
        if stopped():
            kept.retire = kept.wanted = True    # 点了停止就连后台的活一起停
        elif (error or compact) and not kept.pending_work():
            kept.retire = kept.wanted = True    # 出错和压缩之后换一个干净的进程，但后台还有活时不换（T3 Code 也留着）
        if not kept.open_for_more():
            with kept.lock:
                kept.accepting = False
            if job.suggest and kept.suggest_on() and completed and not error and not kept.received.is_set():
                with self._lock:
                    if self._shutdown:
                        raise RuntimeError("Claude interrupted")
                    self._tails[thread_id] = (kept.stop, threading.current_thread())
                kept.tail = job
                if kept.trace:
                    kept.trace("answer=complete waiting_for_suggestion")
        result = self._turn_result(compact, error, boundary, result_text, session)
        if unread and stopped():
            result["unread"] = unread
        job.answer.set_result(result)

    @staticmethod
    async def _guarded(messages, stopped):
        """点了停止之后读取出的错（进程被结束、管道断了）不算这一轮的错：用户要的就是停下。"""
        try:
            async for message in messages:
                yield message
        except Exception:
            if not stopped():
                raise

    @staticmethod
    def _turn_result(compact, error, boundary, result_text, session):
        if compact and not error:
            # 消息太少时 SDK 也可能返回 success，只有手动压缩边界能证明执行过。
            if boundary is None or boundary.get("trigger") == "auto":
                return {"notice": "未确认压缩完成：" + (result_text[:500] or "没有收到 compact_boundary")}
            tokens = boundary.get("pre_tokens")
            detail = f"，压缩前 {tokens} tokens" if isinstance(tokens, int) else ""
            return {"notice": f"Claude Code 已压缩上下文（compact_boundary{detail}）"}
        return {"native_id": session, "error": error}


async def _set_effort(client, level):
    """在开着的进程上换思考等级（Claude Code 的 apply_flag_settings 控制请求，T3 Code 的 applyFlagSettings）。
    2026-12-22 实测：发出后 get_settings 里实际生效的等级立刻跟着变。没换成就抛错，由调用方换进程。"""
    request = getattr(getattr(client, "_query", None), "_send_control_request", None)
    if not callable(request):
        raise RuntimeError("这个版本的 SDK 不能在线换思考等级")
    await asyncio.wait_for(request({"subtype": "apply_flag_settings", "settings": {"effortLevel": level}}), timeout=10)
    seen = await asyncio.wait_for(request({"subtype": "get_settings"}), timeout=10)
    applied = (seen.get("applied") or {}).get("effort") if isinstance(seen, dict) else None
    if applied is not None and applied != level:
        raise RuntimeError("思考等级没换成")


async def _to_background(client, tool_use_ids):
    """把主线程正等着的子代理移到后台，这样插进去的话马上就能被读到，不用等它们做完
    （T3 Code：backgroundForegroundSubagents；Claude Code 的 background_tasks 控制请求，相当于按 Ctrl+B）。
    这个版本不支持、或者它没在两秒内答复，就照旧：话等子代理做完再被读到。"""
    request = getattr(getattr(client, "_query", None), "_send_control_request", None)
    if not callable(request):
        return
    for tool_use_id in tool_use_ids:
        try:
            await asyncio.wait_for(request({"subtype": "background_tasks", "tool_use_id": tool_use_id}), timeout=2)
        except Exception:
            pass


def _frame_tools():
    """两轮之间读原始消息要用的两个 SDK 内部函数；这个版本的 SDK 没有就返回 None（不常驻）。"""
    try:
        from claude_agent_sdk._internal.message_parser import parse_message
        from claude_agent_sdk._internal.query import starts_main_turn
    except ImportError:
        return None
    return parse_message, starts_main_turn


async def _with_images(prompt: str, images: list[dict], priority: str | None = None, human: bool = False,
                       uid: str | None = None, context: str = ""):
    """把图片作为图片内容块和文字一起发给 Claude（流式输入）。priority="next" 表示插进正在跑的这一轮；
    human 表示这是用户本人说的（SDK 只认 human 这一种来源标记）。"""
    import base64
    content = []
    for a in images:
        data = base64.b64encode(Path(a["path"]).read_bytes()).decode("ascii")
        content.append({"type": "image", "source": {"type": "base64", "media_type": a.get("mime") or "image/png", "data": data}})
    content.append({"type": "text", "text": prompt})
    if context:     # 同桥另外要告诉它的（比如用户在手机上）：单独一块，和 Claude Code 自己加说明的样子一样
        content.append({"type": "text", "text": _reminder(context)})
    msg = {"type": "user", "message": {"role": "user", "content": content if images or context else prompt},
           "parent_tool_use_id": None}
    if priority:
        msg["priority"] = priority
    if human:
        msg["origin"] = {"kind": "human"}
    if uid:
        msg["uuid"] = uid       # 自己定编号：之后好查这条有没有被读到
    yield msg


# 照 T3 Code 的 runtime_info（packages/provider-core/src/server/runtimeInstructions.ts）：告诉工具它在同桥里，
# 提到、做出来的文件用完整路径写成链接，同桥才能让用户点开（在手机上就是下载到手机）。
_SB_RUNTIME = ("<runtime_info>被问到时可以说：你是在同桥（SyncBridge）里、经由 {harness} 运行的；平时不用提。"
               "提到或做出来的文件，用完整路径写成 Markdown 链接，例如 [http.py](C:\\项目\\src\\http.py)："
               "用户在同桥里点一下就能打开，在手机上点一下就会下载到手机。图片可以用 ![说明](完整路径) 直接显示在对话里。"
               "</runtime_info>")


def task_list(sink, key, steps, explanation=""):
    """工具自己列的任务清单（Codex 的 turn/plan/updated、ACP 的 plan、Claude 的 TodoWrite）：每次都是整张，
    同一个 key 原地更新成一张卡片。照 T3 Code 的 todo_list：步骤 + 状态（还没做 / 正在做 / 做完了）。"""
    rows = [{"text": str(s.get("text") or "").strip()[:500] or f"第 {n + 1} 步",
             "status": s.get("status") if s.get("status") in ("pending", "running", "completed") else "pending"}
            for n, s in enumerate(steps or []) if isinstance(s, dict)][:100]
    if not rows:
        return
    done = sum(1 for r in rows if r["status"] == "completed")
    sink.item(key, "notice", f"任务清单 {done}/{len(rows)}",
              {"tasks": {"steps": rows, **({"explanation": str(explanation)[:2000]} if explanation else {})}}, "done")


def _reminder(context: str) -> str:
    """Claude Code 自己往用户消息里加的说明就是这个样子（<system-reminder> 单独一块）。"""
    return "<system-reminder>\n" + context + "\n</system-reminder>"


def _codex_context(context: str = "") -> dict:
    """Codex 的 turn/start、turn/steer 带的 additionalContext（照 T3 Code 的 buildCodexAdditionalContext）。
    每次都给全：给了就整组替换，所以从手机换回电脑发时，「在手机上」那段会被去掉。"""
    out = {"syncbridge_runtime": {"kind": "application", "value": _SB_RUNTIME.format(harness="Codex")}}
    if context:
        out["syncbridge_client"] = {"kind": "application", "value": context}
    return out


def _codex_inputs(text: str, attachments) -> list[dict]:
    inputs = [{"type": "text", "text": text, "text_elements": []}]
    for a in attachments or []:
        if a.get("kind") == "image":
            inputs.append({"type": "localImage", "path": a["path"]})
        else:
            inputs.append({"type": "mention", "name": a["name"], "path": a["path"]})
    return inputs


def _questions(args) -> list[dict]:
    """「向用户提问」工具带来的问题，整理成界面要的样子。格式不对就返回空，按普通确认处理。"""
    out = []
    for q in args.get("questions") if isinstance(args, dict) and isinstance(args.get("questions"), list) else []:
        if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q["question"].strip():
            return []
        options = [{"label": o["label"][:200], "description": str(o.get("description") or "")[:500]}
                   for o in q.get("options") or [] if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"].strip()]
        out.append({"question": q["question"], "header": str(q.get("header") or "")[:40],
                    "options": options[:8], "multiSelect": q.get("multiSelect") is True})
    return out[:6] if len({q["question"] for q in out}) == len(out) else []


PLAN_LIMIT = 60000
_PLAN_AGAIN = "用户想继续完善计划，先不要动手"


def _plan_text(args) -> str:
    """「退出计划模式」工具带来的计划正文。不是字符串或是空的就返回空，按普通确认处理。"""
    plan = args.get("plan") if isinstance(args, dict) else None
    return plan[:PLAN_LIMIT] if isinstance(plan, str) and plan.strip() else ""


def _plan_reply(decision, answers):
    """用户对计划的决定 → 怎么回给工具：（是否放行, 不放行时说的话, 是否就此停下, 放行后同桥该记的权限档）。"""
    if decision == "accept":
        return True, "", False, "ask"
    if decision == "acceptForSession":      # 界面上是「批准，改文件不用再问」
        return True, "", False, "edits"
    feedback = answers.get("feedback") if isinstance(answers, dict) else None
    feedback = feedback.strip() if isinstance(feedback, str) else ""
    if decision == "decline":
        return False, ("用户想先改一下计划：" + feedback) if feedback else _PLAN_AGAIN, False, ""
    return False, "用户没有批准这个计划，先停下", True, ""


def _plan_edits():
    """批准计划时顺带让这个会话之后改文件不再逐次确认。这个版本的 SDK 没有这个类型或拼不出来就返回 None，按普通放行。"""
    try:
        from claude_agent_sdk import PermissionUpdate
        update = PermissionUpdate(type="setMode", mode="acceptEdits", destination="session")
        update.to_dict()     # 缺字段时这里就报错；带着一条发不出去的更新，SDK 会把整批都丢掉
        return [update]
    except Exception:
        return None


def _tool_detail(tool: str, args: dict) -> str:
    if tool == "AskUserQuestion" and isinstance(args.get("questions"), list):
        return "\n".join(q["question"] for q in args["questions"]
                         if isinstance(q, dict) and isinstance(q.get("question"), str))[:2000] or tool
    if tool == "mcp__syncbridge__delegate_task":
        target = args.get("provider") or "未指定工具"
        model = args.get("model") or "默认模型"
        return f"派给 {target}（{model}），共用当前项目目录。\n{args.get('task', '')}"
    if tool == "mcp__syncbridge__task_cancel":
        return f"停下子任务 {args.get('task_id', '')}"
    if tool in SHELL_TOOLS:
        return str(args.get("command") or "")
    if tool in FILE_TOOLS:
        return f"{tool} {args.get('file_path') or args.get('notebook_path') or ''}".strip()
    for k in ("file_path", "path", "pattern", "url", "query", "description", "prompt"):
        if isinstance(args.get(k), str):
            return f"{tool} {args[k][:200]}"
    return tool


# ======================================================================
# Codex
# ======================================================================
_CODEX_BUSY = ("这个对话的 Codex 原会话正在别的程序里打开（比如 Codex 桌面版），同一个会话同一时间只能由一个程序写。"
               "请先在那边关掉这个会话，再在这里重发；这条消息已经留在对话里。")


def _exe_gone(rpc) -> bool:
    exe = getattr(rpc, "exe", None)
    return isinstance(exe, str) and not os.path.exists(exe)


_CODEX_IDLE_UNLOAD = 120     # 空闲多久从共用的 Codex 进程里卸下。T3 Code 也是两分钟（DEFAULT_IDLE_TIMEOUT_MS）


class _RpcError(RuntimeError):
    def __init__(self, name, error):
        self.code = error.get("code")
        super().__init__(f"{name}：{error.get('message', error)}")


class _Rpc:
    """按行收发 JSON-RPC。先登记子进程，再由驱动做初始化握手。"""

    def __init__(self, exe: str | list[str], name="Codex", env=None):
        self.name = name
        self.exe = exe
        cmd = exe if isinstance(exe, list) else [exe, "app-server", "--listen", "stdio://"]
        # env 为 None 时照旧继承同桥自己的环境；DeepSeek Harness 靠环境变量定权限档和关遥测。
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                  creationflags=0x08000000 if os.name == "nt" else 0)
        self.lock = threading.Lock()
        self.n = 0
        self.waiting: dict[int, queue.Queue] = {}
        self.on_notify = None    # (method, params) → None
        self.on_request = None   # (id, method, params) → None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def initialize_codex(self):
        r = self.call("initialize", {"clientInfo": {"name": "syncbridge-desk", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
        if r is None:
            raise RuntimeError("Codex 本机服务没有回应初始化")
        self.notify("initialized")

    def alive(self) -> bool:
        return self.p.poll() is None

    def _read(self):
        for line in self.p.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if "id" in m and ("result" in m or "error" in m) and "method" not in m:
                q = self.waiting.pop(m["id"], None)
                if q:
                    q.put(m)
            elif "method" in m and "id" in m:
                if self.on_request:
                    threading.Thread(target=self.on_request, args=(m["id"], m["method"], m.get("params") or {}),
                                     daemon=True).start()
            elif "method" in m and self.on_notify:
                try:
                    self.on_notify(m["method"], m.get("params") or {})
                except Exception:
                    pass
        for q in list(self.waiting.values()):
            q.put({"error": {"message": f"{self.name} 本机服务已退出"}})

    def _send(self, msg):
        with self.lock:
            self.p.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            self.p.stdin.flush()

    def call(self, method, params=None, timeout=120):
        with self.lock:
            self.n += 1
            i = self.n
        q: queue.Queue = queue.Queue()
        self.waiting[i] = q
        try:
            self._send({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}})
            m = q.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"{self.name} 本机服务 {timeout} 秒没回应 {method}")
        finally:
            self.waiting.pop(i, None)
        if "error" in m:
            raise _RpcError(self.name, m["error"])
        return m.get("result")

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def respond(self, rid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": rid}
        if error:
            msg["error"] = error
        else:
            msg["result"] = result or {}
        self._send(msg)

    def _end_input(self):
        try:
            with self.lock:
                self.p.stdin.close()
        except (OSError, ValueError):
            pass

    def close(self, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + _EXIT_GRACE + 1
        self.close_all([self], deadline)

    @staticmethod
    def close_all(rpcs, deadline):
        # 满管道可能让写线程持锁卡住，不能在负责超时强杀的线程里关 stdin。
        kill_at = _kill_at(deadline)
        for rpc in rpcs:
            if rpc.alive():
                threading.Thread(target=rpc._end_input, daemon=True).start()
        for rpc in rpcs:
            try:
                rpc.p.wait(timeout=max(0, kill_at - time.monotonic()))
            except subprocess.TimeoutExpired:
                rpc.p.kill()
        for rpc in rpcs:
            rpc.p.wait(timeout=max(0, deadline - time.monotonic()))
            rpc.reader.join(timeout=min(1, max(0, deadline - time.monotonic())))
            if not rpc.reader.is_alive():
                rpc.p.stdout.close()


class _RpcAdapter:
    """同时跟踪常驻、握手中和临时探测的进程。关闭不用等握手锁。"""

    def __init__(self):
        self._rpc = None
        self._process_lock = threading.Lock()
        self._processes = set()
        self._shutdown = False

    def _open_rpc(self, cmd, name, *, explicit=False, env=None):
        with self._process_lock:
            if self._shutdown and not explicit:
                raise RuntimeError("对话台正在关闭")
            self._processes = {rpc for rpc in self._processes if rpc.alive()}
            rpc = _Rpc(cmd, name, env=env)
            self._processes.add(rpc)
            return rpc

    def shutdown(self, deadline):
        with self._process_lock:
            self._shutdown = True
            rpcs = self._processes.copy()
            if isinstance(self._rpc, _Rpc):
                rpcs.add(self._rpc)
        _Rpc.close_all(rpcs, deadline)
        with self._process_lock:
            self._processes.difference_update(rpcs)
            if isinstance(self._rpc, _Rpc) and self._rpc in rpcs:
                self._rpc = None

    def close(self):
        with self._lock:
            if self._rpc:
                self._rpc.close()
                self._rpc = None


# thread/start、thread/resume 用 sandbox 字符串，turn/start 用 sandboxPolicy 对象。
# 显式指定审批人，避免账号默认的自动审查接走 ask 和 edits 的审批。
_CODEX_MODES = {
    "ask": ("untrusted", "user", "read-only", "readOnly"),
    "edits": ("on-request", "user", "workspace-write", "workspaceWrite"),
    "auto": ("on-request", "auto_review", "workspace-write", "workspaceWrite"),
    "full": ("never", "user", "danger-full-access", "dangerFullAccess"),
}
_NO_CODEX_PLAN = "当前 Codex 非实验协议不能指定计划模式，退回每次都问。"


def _codex_permissions(tier):
    if tier == "default":
        return {}, {}
    policy, reviewer, sandbox, kind = _CODEX_MODES[tier]
    common = {"approvalPolicy": policy, "approvalsReviewer": reviewer}
    return ({**common, "sandbox": sandbox}, {**common, "sandboxPolicy": {"type": kind}})


def _codex_config(mcp):
    config = {}
    for name, server in _servers(mcp).items():
        entry = {k: v for k, v in server.items() if k != "type"}
        if "headers" in entry:
            entry["http_headers"] = entry.pop("headers")
        config["mcp_servers." + name] = entry
    if mcp and mcp.get("hidden_skills"):
        config["skills"] = {"config": [{"name": name, "enabled": False} for name in mcp["hidden_skills"]]}
    for name in (mcp or {}).get("hidden_servers", []):
        # 只关这一个会话里的；2026-12-20 实测：关掉 node_repl 后 Codex 自己说看不到它的工具了
        config["mcp_servers." + name + ".enabled"] = False
    return config


def _codex_sample(rpc, thread, turn, receive):
    try:
        result = rpc.call("thread/sample", {
            "threadId": thread, "expectedTurnId": turn, "effort": "low", "disableMcp": True,
            "prompt": "Write a likely next user message in the user's language, at most 20 words. "
                      "Output only that text or nothing if uncertain. Never call tools.",
        }, timeout=20)
        if result.get("sourceTurnId", turn) == turn:
            receive(result.get("text"))
    except Exception:
        pass  # 旧版、已开始下一轮、服务关闭或无额度时均不影响已完成的回复。


_CODEX_KEEPS_WORK = ("Codex 后台还有命令或子代理在跑。这次换了思考等级，或者 Codex 更新了、改了程序位置，要重新加载会话才生效，"
                     "会把它们一起停掉。想等它们做完，就稍后再发；确定要停掉，把这条消息再发一次。这条消息已经留在对话里。")
_CODEX_REQUEST_WAIT = 60    # 两轮之间来的审批：请对话台开一轮来接，最多等这么久
_CODEX_WAKE_WAIT = 10       # 请对话台开了一轮之后，等它来接多久再问一次
_CODEX_START_WAIT = 10      # 点停止时这一轮还没开始：等它开始再中断。T3 Code 是十秒
_CODEX_BUFFER = 2000        # 两轮之间最多先记下多少条通知
# 两轮之间到了这几种条目，就是它自己又在干活，或者后台的活有了结果
_CODEX_SHOWN = frozenset({"agentMessage", "commandExecution", "mcpToolCall", "fileChange"})
_CODEX_KEPT = frozenset({"turn/started", "turn/completed", "error", "thread/tokenUsage/updated", "thread/compacted",
                         "turn/plan/updated", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
                         "item/started", "item/completed", "item/agentMessage/delta",
                         "item/commandExecution/outputDelta"})
_CODEX_DELTAS = ("item/agentMessage/delta", "item/commandExecution/outputDelta")


def _alive(rpc) -> bool:
    alive = getattr(rpc, "alive", None)
    return rpc is not None and bool(alive() if callable(alive) else True)


def _cancelled(sink) -> bool:
    cancelled = getattr(sink, "cancelled", None)
    return isinstance(cancelled, threading.Event) and cancelled.is_set()


def _codex_terminals(rpc, thread):
    """这个会话里还活着的后台终端的进程编号（thread/backgroundTerminals/list）。
    查不了返回 None：旧版 Codex 没有这个方法。"""
    live, params = set(), {"threadId": thread}
    try:
        for _ in range(50):
            page = rpc.call("thread/backgroundTerminals/list", params, timeout=10) or {}
            live.update(t.get("processId") for t in page.get("data") or [] if isinstance(t, dict))
            cursor = page.get("nextCursor")
            if not cursor:
                return live
            params = {"threadId": thread, "cursor": cursor}
    except _RpcError as exc:
        if exc.code == -32600 and "thread not found" in str(exc).lower():
            return set()    # 会话已经卸载，后台终端跟着没了（T3 Code 也这样算）
    except Exception:
        pass
    return None


def _codex_said(turn) -> str:
    """Codex 一轮里最后说的那句话。"""
    said = [i.get("text") or "" for i in (turn.get("items") or []) if isinstance(i, dict) and i.get("type") == "agentMessage"]
    return said[-1].strip() if said else ""


def _claude_said(message) -> str:
    """Claude 会话记录里一条消息的文字部分。"""
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.strip()
    return "".join(b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") == "text").strip()


def _codex_text(text) -> str:
    # 落单的代理字符发不出去；T3 Code 注明 Codex 遇到它会拒收 turn/start 而且不回话
    return str(text).encode("utf-8", "replace").decode("utf-8")


def _codex_command_wake(item) -> str:
    """后台命令结束后告诉 Codex 的那段话。照 T3 Code 的 codexBackgroundCommandDetail：
    「Background command completed (exit N): 命令」加「Output tail:」；命令最多 200 字，输出只带末尾 1000 字。"""
    command = str(item.get("command") or "")
    if len(command) > 200:
        command = command[:200] + "..."
    code = item.get("exitCode")
    head = f"后台命令做完了（退出码 {code}）：{command}" if code is not None else f"后台命令做完了：{command}"
    output = str(item.get("aggregatedOutput") or "").rstrip()
    if len(output) > 1000:
        output = "..." + output[-1000:]
    return _codex_text(f"{head}\n\n输出末尾：\n{output}" if output else head)


def _codex_subagent_wake(status, label, result) -> str:
    """子代理结束后告诉 Codex 的那段话。照 T3 Code 的 codexNativeSubagentDetail：
    「Subagent completed / failed: 标题或派活时的话」加「Result:」。"""
    head = f"子代理{'做完了' if status == 'completed' else '失败了'}：{label}"
    return _codex_text(f"{head}\n\n结果：\n{result}" if result else head)


class _CodexThread:
    """一个对话在 Codex 本机服务里的登记。

    照 T3 Code 的做法（CodexAdapterV2.ts 的 settledTurns、runningCommandItemsByTurn、subagentThreads）：一轮结束不
    把对话忘掉。后台终端、子代理都活在本机服务的进程里，一轮结束后还会接着干、接着报；这里记着哪些还在跑，
    两轮之间到的通知先存着，等对话台开一轮来接。"""

    def __init__(self, native, rpc):
        self.native, self.rpc = native, rpc
        self.app_thread = self.desk = None
        self.agents = {}        # 子代理的会话编号 → 名字。各轮共用，上一轮开的子代理这一轮还认得
        self.turns = {}         # 正在跑的轮次：会话编号（自己的或子代理的）→ 轮次编号
        # 开始了还没结束的命令：条目编号 → (会话编号, 终端的进程编号, 轮次编号, 它那一轮是不是正常结束了)
        # 最后一项：None 是那一轮还没完；True 是那一轮正常结束、命令留在后台；False 是那一轮被停掉或失败了
        self.commands = {}
        self.direct = set()     # 主会话直接派出的子代理。孙辈向自己的上级交代，不叫醒主会话
        self.prompts = {}       # 子代理 → 派活时说的话
        self.results = {}       # 子代理 → 它这一轮最后的回答
        self.parents = {}       # 子代理 → 它这一轮开始时主会话正在跑的轮次
        self.broken = set()     # 主会话被停掉、失败的轮次
        self.owed = []          # 后台的活结束了，还没告诉 Codex 的话
        self.told = {}          # 已经为它欠过一次话的结束事件：同一件事只叫醒一次
        self.pending = []       # 两轮之间到的通知：[会话编号, 是不是子代理的, 方法, 参数]
        self.wanted = False     # 它自己又开始干活了：要请对话台开一轮来接
        self.orphan = False     # 没有人接：到的通知不要了。下一轮开始时复位
        self.asked = 0          # 请对话台开过几轮了还没人来接
        self.requests = 0       # 正等用户回答的请求（审批等）
        self.stopping = set()   # 用户点了停止的那些轮次。它们迟到的通知不再叫人来接（T3 Code：interruptingNativeTurns）
        self.waker = None
        self.attached = threading.Event()   # 这会儿有一轮接着


class CodexAdapter(_RpcAdapter):
    session_effort = True  # 默认模型要等 thread/start 或 resume 返回才能确定。
    keeps_process = True   # 两轮之间它自己接着干时，调度器开一轮来接（wake）
    turn_marks_human = True    # 「再发一次就照办」只认用户本人：要调度器说明这条是不是本人发的
    takes_context = True       # 「用户在手机上」这类说明放进 additionalContext，不混进用户的话里
    name = "codex"
    MODES = [("default", "按你的 Codex 设置")] + [(k, _LABELS[k]) for k in _CODEX_MODES]

    @staticmethod
    def tiers():
        return _tier_rows({"ask": "只读沙箱，可信的只读命令可能直接运行。",
                           "edits": "允许工作区写入，沙箱内的命令也可能直接运行。",
                           "auto": "允许工作区写入，由 Codex 自动审查权限请求，可批准或拒绝。",
                           "full": "不限沙箱，不再询问，需要额外批准的请求可能被拒绝。"},
                          {"plan": _NO_CODEX_PLAN})

    def __init__(self, exe_finder=None):
        super().__init__()
        self._exe_finder = exe_finder
        self._no_context = False    # 这版 Codex 不认 additionalContext（旧版）：之后都不带
        self._rpc_custom = ""   # 现在开着的 app-server 是不是用工具接入页指定的程序起的
        self._lock = threading.Lock()
        self._turns: dict[str, dict] = {}   # Codex 会话编号 → 当前这一轮的状态
        self._runs: dict[str, dict] = {}    # 对话编号 → 当前这一轮的状态。这一轮一进来就有，停止靠它找
        self._held: dict[str, _CodexThread] = {}    # Codex 会话编号 → 登记。一轮结束后还留着
        self._hold = threading.RLock()      # 护着各个登记，以及「这条通知是先记下还是直接交」的判断
        self._loose: dict[str, str] = {}    # 还不知道是谁的子代理就先开始了一轮：会话编号 → 轮次编号
        self._refused: dict[str, tuple] = {}    # 对话编号 → (什么时候提醒过后台有活, 当时的那组设置)
        self._swap_ok = False               # 用户确认过了：后台有活也换进程
        self.commands_version = 0
        self._idle: dict[str, tuple] = {}   # 对话编号 → (计时器, Codex 会话编号, 到点时归档还是只卸下)
        self._idle_lock = threading.Lock()

    def commands(self):
        result = self._desk_rpc().call("skills/list", {"cwds": []}, timeout=30) or {}
        return command_rows([skill for group in result.get("data") or [] for skill in group.get("skills") or []
                             if skill.get("enabled")])

    def supports_compact(self, native_id):
        return True

    def available(self) -> tuple[bool, str]:
        return (True, "") if self._exe() else (False, "找不到 Codex（应用商店版要先打开过一次 Codex）")

    def _exe(self):
        if self._exe_finder:
            return self._exe_finder()
        from ..context import codex_exe
        return tool_prefs.exe("codex") or codex_exe()

    def _desk_rpc(self):
        if self._shutdown:
            raise RuntimeError("对话台正在关闭")
        return self.rpc()

    def _stale(self, custom) -> bool:
        """开着的进程该换了，这会儿也没有正在跑的一轮。调用方持有 _lock。"""
        return _alive(self._rpc) and not self._turns and (_exe_gone(self._rpc) or custom != self._rpc_custom)

    def rpc(self) -> _Rpc:
        # 调用方仍可在 Desk 退出后显式重连归档会话，自己负责 close。
        explicit = self._shutdown
        with self._lock:
            custom = "" if self._exe_finder else tool_prefs.exe("codex")
            if self._stale(custom):
                # Codex 桌面版自动更新后会删掉旧版本目录，还开着的旧进程找不到它自带的组件
                # （例如读文件用的 codex-code-mode-host.exe）。没有正在跑的一轮时换成现在安装的那份。
                # 工具接入页里改了程序位置，也在空下来时换。
                # 后台终端和子代理都活在这个进程里，换掉就全停了：后台还有活时先不换
                # （T3 Code：backgroundTasksEndWithProcess，有活不释放），用户确认过才换。
                confirmed, self._swap_ok = self._swap_ok, False
                if confirmed or not self._work():
                    self._rpc.close()
                    self._rpc = None
            if self._rpc is None or not self._rpc.alive():
                exe = self._exe()
                if not exe:
                    raise RuntimeError("找不到 Codex")
                rpc = self._open_rpc(exe, "Codex", explicit=explicit)
                try:
                    if not isinstance(exe, list):
                        rpc.initialize_codex()
                except Exception:
                    rpc.close()
                    raise
                self._rpc = rpc
                self._rpc_custom = custom
                with self._hold:        # 旧进程里的登记作废
                    self._held.clear()
                    self._loose.clear()
                self._rpc.on_notify = self._notify
                self._rpc.on_request = self._request
            return self._rpc

    def models(self) -> list[dict]:
        rows, seen = [], set()
        params = {}
        try:
            while True:
                result = self._desk_rpc().call("model/list", params, timeout=30) or {}
                for m in result.get("data") or []:
                    if m.get("hidden"):
                        continue
                    levels = dict.fromkeys(v for o in m.get("supportedReasoningEfforts") or []
                                           if isinstance(o, dict) and isinstance(v := o.get("reasoningEffort"), str) and v)
                    rows.append({"id": m.get("model") or m.get("id"), "label": m.get("displayName") or m.get("model"),
                                 "default": bool(m.get("isDefault")), "efforts": list(levels),
                                 "default_effort": m.get("defaultReasoningEffort")})
                cursor = result.get("nextCursor")
                if not cursor or cursor in seen:
                    break
                seen.add(cursor)
                params = {"cursor": cursor}
        except Exception:
            pass
        return rows

    # ---------- 通知与请求 ----------
    def _route(self, tid):
        st = self._turns.get(tid)
        if st:
            return st, st["sink"]
        for st in list(self._turns.values()):
            if tid in st.get("agents", {}):
                return st, _SubagentSink(st["sink"], tid, st["agents"][tid])
        return None, None

    def _find(self, tid):
        """这条通知归哪个对话：(登记, 正在接的这一轮, 是不是子代理的)。调用方持有 _hold。"""
        st = self._turns.get(tid)
        if st:
            return st.get("held"), st, False
        for st in list(self._turns.values()):
            if tid in st.get("agents", {}):
                return st.get("held"), st, True
        held = self._held.get(tid)
        if held is not None:
            return held, None, False
        for held in self._held.values():
            if tid in held.agents:
                return held, None, True
        return None, None, False

    def _keep(self, native, rpc, thread_id, sink):
        with self._hold:
            held = self._held.get(native)
            if held is None or held.rpc is not rpc:
                held = self._held[native] = _CodexThread(native, rpc)
            held.app_thread, held.desk = thread_id, getattr(sink, "desk", None)
            return held

    def _track(self, held, tid, method, p, st=None, child=False):
        """不管这会儿有没有一轮在接，都记着哪些轮次在跑、哪些命令开始了还没结束（T3 Code：activeTurns、
        runningCommandItemsByTurn）。判断后台有没有活、点停止时要用。
        后台的活结束了要不要告诉 Codex，也在这里定（条件照 T3 Code，见 _owe）。调用方持有 _hold。"""
        native = held.native
        ours = st if st is not None and not st.get("wake") else None    # 正有一轮自己发了消息、在等它答完
        if method == "turn/started":
            held.turns[tid] = (p.get("turn") or {}).get("id") or ""
            if tid != native:
                held.results.pop(tid, None)     # 子代理又开了一轮：上一轮的结果不算数了
                parent = held.turns.get(native) or (ours.get("turn_id") if ours else None)
                if parent:
                    held.parents[tid] = parent
        elif method == "thread/closed":
            held.turns.pop(tid, None)
            for item in [i for i, row in held.commands.items() if row[0] == tid]:
                del held.commands[item]     # 会话卸载了，它的后台终端跟着没了
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            ended = turn.get("id") or held.turns.get(tid)
            held.turns.pop(tid, None)
            if tid == native:
                ok = turn.get("status") == "completed"
                if not ok and ended:
                    if len(held.broken) > 64:
                        held.broken.clear()
                    held.broken.add(ended)
                # 这一轮正常结束时还没完的命令留在后台，之后它结束了要告诉 Codex；被停掉、失败的轮次留下的不算
                for item, row in held.commands.items():
                    if row[0] == native and row[3] is None and (not row[2] or not turn.get("id") or row[2] == turn["id"]):
                        held.commands[item] = (*row[:3], ok)
            elif (tid in held.direct and turn.get("status") in ("completed", "failed")
                  and native not in held.turns and ours is None      # 主会话有轮次在跑时，结果它自己收得到
                  and ended not in held.stopping
                  and not {held.parents.get(tid)} & (held.broken | held.stopping)):
                self._owe(held, ("subagent", tid, ended), _codex_subagent_wake(
                    turn["status"], held.prompts.get(tid) or held.agents.get(tid) or tid, held.results.get(tid)))
        elif method in ("item/started", "item/completed"):
            it = p.get("item") or {}
            kind = it.get("type")
            if kind == "commandExecution" and it.get("id"):
                if method == "item/completed":
                    row = held.commands.pop(it["id"], None)
                    # 只有主会话自己的、那一轮正常结束后留在后台的命令才叫醒；用户停掉的不叫
                    if row and row[0] == native and row[3] and row[2] not in held.stopping:
                        self._owe(held, ("command", it["id"]), _codex_command_wake(it))
                elif it.get("status") not in ("completed", "failed", "declined"):
                    pid = it.get("processId")
                    held.commands[it["id"]] = (tid, pid if isinstance(pid, str) and pid else None,
                                               p.get("turnId") or held.turns.get(tid)
                                               or (ours.get("turn_id") if ours and not child else None), None)
            elif kind == "agentMessage" and child and method == "item/completed":
                if it.get("phase") in (None, "final_answer") and it.get("text"):
                    held.results[tid] = it["text"]
            elif kind == "collabAgentToolCall":
                if it.get("tool") == "spawnAgent":
                    for target in it.get("receiverThreadIds") or []:
                        if it.get("prompt"):
                            held.prompts[target] = it["prompt"]
                        if not child:
                            held.direct.add(target)
                for target, state in (it.get("agentsStates") or {}).items():
                    if isinstance(state, dict) and state.get("message"):
                        held.results[target] = state["message"]
            elif kind == "subAgentActivity" and not child and it.get("agentThreadId"):
                held.direct.add(it["agentThreadId"])

    def _owe(self, held, key, text):
        """后台的活结束了，欠 Codex 一句话。照 T3 Code（CodexAdapterV2.ts 的 continuationRequests.offer）：Codex 不会
        自己回头看结束了的后台命令和子代理，要另开一轮把结果当消息告诉它。同一个结束事件只欠一次。
        调用方持有 _hold。"""
        if held.orphan or key in held.told:
            return
        held.told[key] = True
        while len(held.told) > 256:
            del held.told[next(iter(held.told))]
        held.owed.append(text)
        held.wanted = True
        if held.native not in self._turns:
            self._stir(held)    # 正有一轮接着时，等它完了再说（见 _detach）

    def _joined(self, held, st, child):
        """认下一个子代理：算在这一轮名下（点停止时一起停）；它先到的「一轮开始」补记上
        （T3 Code：pendingSubagentTurns）。"""
        with self._hold:
            if st is not None:
                st.setdefault("spawned", set()).add(child)
            turn = self._loose.pop(child, None)
            if held is not None and turn is not None:
                held.turns[child] = turn
                if st is None and not held.orphan:
                    held.wanted = True
                    self._stir(held)

    def _buffer(self, held, tid, child, method, p):
        """两轮之间到的通知：先记下。是它自己又开始干活了，就请对话台开一轮来接。调用方持有 _hold。"""
        if held.orphan:
            return
        kind = (p.get("item") or {}).get("type") if method in ("item/started", "item/completed") else None
        # 后台终端自己往外吐输出不算：它可能一直吐下去（比如开着的开发服务器），等它结束再说
        stirs = (method in ("turn/started", "item/agentMessage/delta") or kind in _CODEX_SHOWN
                 or (method == "item/commandExecution/outputDelta" and tid in held.turns))
        # 子代理那边只有条目要显示；它的轮次开始、结束已经在 _track 里记了
        if method in _CODEX_KEPT and (not child or method.startswith("item/")):
            last = held.pending[-1] if held.pending else None
            if (method in _CODEX_DELTAS and last and last[0] == tid and last[2] == method
                    and last[3].get("itemId") == p.get("itemId")):
                last[3]["delta"] = ((last[3].get("delta") or "") + (p.get("delta") or ""))[-200_000:]
            else:
                held.pending.append([tid, child, method, dict(p)])
                if len(held.pending) > _CODEX_BUFFER:
                    del held.pending[0]
        if stirs:
            held.wanted = True
            self._stir(held)

    def _stir(self, held):
        """请对话台开一轮来接。问一次可能要等，不能占着读通知的线程。调用方持有 _hold。"""
        if held.waker is None or not held.waker.is_alive():
            held.waker = threading.Thread(target=self._wake, args=(held,), daemon=True, name="codex-wake")
            held.waker.start()

    def _wake(self, held):
        while True:
            with self._hold:
                if (not held.wanted or held.orphan or self._shutdown or held.native in self._turns
                        or self._held.get(held.native) is not held):
                    held.waker = None
                    return
                asked = held.asked
            wake = getattr(held.desk, "tool_resumed", None)
            answer = None
            if asked < 3 and callable(wake) and _alive(held.rpc):
                try:
                    answer = wake(held.app_thread, self.name)
                except Exception:
                    answer = None
            with self._hold:
                if answer is not True and answer is not False:
                    # 这个对话归档了、换了工具，或者开了三次都没人来接：先记下的、欠 Codex 的话都不要了。
                    # 下一轮开始时复位。
                    held.pending, held.owed, held.wanted, held.orphan, held.waker = [], [], False, True, None
                    return
                if answer:
                    held.asked += 1     # 开了一轮，等它来接
            # 回 False 是上一轮还在收尾、或者正有一轮要开始：很快再问
            held.attached.wait(_CODEX_WAKE_WAIT if answer else 1)

    def _attach(self, held, st):
        """把这一轮接到对话上：两轮之间先记下的通知按原来的次序先交给它，之后到的直接交。"""
        with self._hold:
            held.orphan, held.asked = False, 0
        while True:
            with self._hold:
                if not held.pending:
                    self._turns[held.native] = st
                    held.wanted = False
                    held.attached.set()
                    return
                batch, held.pending = held.pending, []
            for tid, child, method, p in batch:
                # 自己发消息的一轮只要条目：先记下的「一轮开始 / 结束」是前面那一轮的，不能算到这一轮头上
                if st.get("wake") or method.startswith("item/"):
                    try:
                        self._apply(st, tid, child, method, p)
                    except Exception:
                        pass    # 和读线程一样：一条通知出错不耽误后面的

    def _detach(self, held, st):
        with self._hold:
            if self._turns.get(held.native) is st:
                del self._turns[held.native]
                held.attached.clear()
            if not st.get("wake"):
                held.turns.pop(held.native, None)   # 这一轮完了（或者根本没发出去）
            if not _alive(held.rpc) and self._held.get(held.native) is held:
                del self._held[held.native]         # 进程没了，后台的活也跟着没了
            elif held.owed and not held.orphan and self._held.get(held.native) is held:
                # 还欠 Codex 话：排在刚完的这一轮后面，再请对话台开一轮（T3 Code：queue_after_active）
                held.wanted = True
                self._stir(held)

    def _busy(self, held) -> bool:
        """这个对话后台还有没有活：子代理还在跑，或者有命令开始了还没结束（后台终端）。
        T3 Code 的 hasPendingBackgroundWorkForThread 看的也是这两样。卸载会话、换进程都会把它们停掉。"""
        if not _alive(held.rpc):
            return False
        with self._hold:
            if any(thread != held.native for thread in held.turns):
                return True
            rows = dict(held.commands)
        # Codex 有时不报命令结束（T3 Code 注明 openai/codex#53488）：后台终端还活着的才算。
        for thread in {row[0] for row in rows.values()}:
            live = _codex_terminals(held.rpc, thread)
            if live is None:
                continue    # 查不了：照登记的算
            mine = {item: row for item, row in rows.items() if row[0] == thread}
            spare = bool(live - {row[1] for row in mine.values()})  # 没人认的终端，可能是没报进程编号的那条命令的
            with self._hold:
                for item, row in mine.items():
                    if (row[1] not in live) if row[1] else not spare:
                        held.commands.pop(item, None)
        with self._hold:
            return bool(held.commands)

    def _held_for(self, thread_id):
        with self._hold:
            return next((h for h in self._held.values() if h.app_thread == thread_id), None)

    def background(self, thread_id) -> list:
        """这个对话后台还在跑的活（给界面看）：子代理、后台命令。只看登记，不去问本机服务：
        界面拿着锁来问，不能在这里等。Codex 偶尔漏报命令结束，多亮一会儿停止按钮无妨，点了会核实并清掉。"""
        held = self._held_for(thread_id)
        if held is None or not _alive(held.rpc):
            return []
        with self._hold:
            agents = [held.agents.get(child) or "子代理" for child in held.turns if child != held.native]
            commands = len(held.commands)
        return [f"子代理 {name}" for name in agents] + ([f"{commands} 个后台命令"] if commands else [])

    def fork_native(self, native_id, cwd, answer, latest) -> str:
        """照 T3 Code（CodexAdapterV2.ts 的 forkThread）：thread/fork，到指定的那一轮为止（lastTurnId，含这一轮）。
        latest：原会话正好停在要分叉的地方，整个分叉。否则读原会话的各轮，找最后一句回答对得上的那一轮，恰好一处才用。"""
        rpc = self.rpc()
        params = {"threadId": native_id, "excludeTurns": True}
        if not latest:
            want = (answer or "").strip()
            turns = ((rpc.call("thread/read", {"threadId": native_id, "includeTurns": True}, timeout=60) or {})
                     .get("thread") or {}).get("turns") or []
            hits = [turn.get("id") for turn in turns if _codex_said(turn) == want]
            if not want or len(hits) != 1 or not hits[0]:
                return ""
            params["lastTurnId"] = hits[0]
        forked = rpc.call("thread/fork", params, timeout=60) or {}
        return (forked.get("thread") or {}).get("id") or ""

    def release(self, thread_id) -> bool:
        """没有一轮在跑时停掉这个对话后台的活：子代理逐个中断，后台终端逐个结束。回退、新会话、归档时也用。"""
        held = self._held_for(thread_id)
        if held is None or not _alive(held.rpc):
            return False
        with self._hold:
            children = [(child, turn) for child, turn in held.turns.items() if child != held.native and turn]
            terminals = [(row[0], row[1]) for row in held.commands.values() if row[1]]
            if len(held.stopping) > 64:
                held.stopping.clear()
            # 是用户要停的：这些子代理的轮次、这些命令所在的轮次，迟到的通知不再叫人来接，也不去告诉 Codex
            held.stopping.update(turn for _, turn in children)
            held.stopping.update(row[2] for row in held.commands.values() if row[2])
            held.owed.clear()
        for child, turn in children:
            try:
                held.rpc.call("turn/interrupt", {"threadId": child, "turnId": turn}, timeout=10)
            except Exception:
                pass    # 它刚好自己结束了
        for thread, pid in terminals:
            self._terminate(held, held.rpc, thread, pid)
        with self._hold:
            for child, _ in children:
                held.turns.pop(child, None)
            # 没报进程编号的命令结束不了，也查不到：既然用户说停，就不再把它算作后台的活
            for item, row in list(held.commands.items()):
                if not row[1]:
                    del held.commands[item]
        return bool(children or terminals)

    def _work(self) -> bool:
        with self._hold:
            held = list(self._held.values())
        return any(self._busy(h) for h in held)

    def _confirm(self, thread_id, key, human):
        """后台有活时要卸载会话或换进程：第一次先说清楚，用户本人用同一组设置再发一次才照办。"""
        last = self._refused.get(thread_id)
        if human and last and last[1] == key and time.monotonic() - last[0] <= _KEEP_CONFIRM:
            del self._refused[thread_id]
            return
        if human:   # 别的对话发来的消息、子任务通知不算确认
            self._refused[thread_id] = (time.monotonic(), key)
        raise RuntimeError(_CODEX_KEEPS_WORK)

    def _notify(self, method, p):
        if method == "skills/changed":
            self.commands_version += 1
            return
        if method == "thread/started":
            thread = p.get("thread") or {}
            source = thread.get("source")
            sub = source.get("subAgent") if isinstance(source, dict) else None
            spawn = sub.get("thread_spawn", {}) if isinstance(sub, dict) else {}
            parent = thread.get("parentThreadId") or spawn.get("parent_thread_id")
            with self._hold:
                held, st, nested = self._find(parent)
                if thread.get("id") and (st or held is not None):
                    if held is not None and not nested:
                        held.direct.add(thread["id"])
                    agents = st["agents"] if st else held.agents
                    agents[thread["id"]] = (thread.get("agentNickname") or spawn.get("agent_nickname")
                                            or thread.get("agentRole") or spawn.get("agent_role"))
                    self._joined(held, st, thread["id"])
            return
        tid = p.get("threadId")
        with self._hold:
            held, st, child = self._find(tid)
            if held is not None:
                self._track(held, tid, method, p, st, child)
            elif st is None and tid:
                if method == "turn/started":
                    self._loose[tid] = (p.get("turn") or {}).get("id") or ""
                    while len(self._loose) > 256:
                        del self._loose[next(iter(self._loose))]
                elif method in ("turn/completed", "thread/closed"):
                    self._loose.pop(tid, None)
            if st is None:
                # 一轮结束之后到的：后台子代理的后续输出、后台命令的结果、Codex 自己开的轮次
                turn = p.get("turnId") or (p.get("turn") or {}).get("id")
                if held is not None and turn not in held.stopping:
                    self._buffer(held, tid, child, method, p)
                return
        self._apply(st, tid, child, method, p)

    def _apply(self, st, tid, child, method, p):
        """把一条通知交给正在接的这一轮。"""
        sink = _SubagentSink(st["sink"], tid, st["agents"][tid]) if child else st["sink"]
        # 子线程的结束、错误和轮次编号不得改变主线程的生命周期。
        if child and not method.startswith("item/"):
            return
        if method == "thread/tokenUsage/updated":
            if p.get("turnId") and p["turnId"] == st.get("turn_id"):
                _codex_usage(st, p.get("tokenUsage"))
                total = ((p.get("tokenUsage") or {}).get("total") or {}).get("outputTokens")
                last = ((p.get("tokenUsage") or {}).get("last") or {}).get("outputTokens")
                if type(total) is int and type(last) is int:
                    base = st.setdefault("out_base", total - last)    # 这一轮开始前已经有的
                    st["out_done"], st["out_est"] = total - base, 0.0
                    _report(sink, st["out_done"])
        elif method == "thread/compacted":
            st["compacted"] = True
        elif method == "turn/plan/updated":      # Codex 的 update_plan：它自己列的任务清单（照 T3 Code）
            task_list(sink, "plan:" + str(p.get("turnId") or st.get("turn_id") or ""),
                      [{"text": s.get("step"), "status": {"completed": "completed", "inProgress": "running"}.get(s.get("status"), "pending")}
                       for s in p.get("plan") or [] if isinstance(s, dict)], p.get("explanation") or "")
        elif method == "turn/started":
            st["turn_id"] = (p.get("turn") or {}).get("id") or st.get("turn_id")
        elif method in ("item/started", "item/completed"):
            it = p.get("item") or {}
            t, key, done = it.get("type"), it.get("id"), method == "item/completed"
            if t == "subAgentActivity":
                target = it.get("agentThreadId")
                if target and target not in self._turns and not st["agents"].get(target):
                    st["agents"][target] = (it.get("agentPath") or "").rsplit("/", 1)[-1]
                    self._joined(st.get("held"), st, target)
            elif t == "collabAgentToolCall":
                if it.get("tool") == "spawnAgent":
                    for target in it.get("receiverThreadIds") or []:
                        st["agents"].setdefault(target, None)
                        self._joined(st.get("held"), st, target)
                for target, state in (it.get("agentsStates") or {}).items():
                    # 有的版本只在父线程报告最终消息。等结束再补，避免与子线程推送重复。
                    if target in st["agents"] and state.get("message"):
                        st["summaries"][target] = state["message"]
            elif t == "contextCompaction" and done and not child:
                st["compacted"] = True
            elif t == "agentMessage":
                if child:
                    st["replies"].add(p["threadId"])
                sink.item(key, "assistant", it.get("text") or "", None, "done" if done else "running")
            elif t == "commandExecution":
                status = it.get("status")
                data = {"command": it.get("command"), "cwd": it.get("cwd")}
                if done:
                    data.update(output=(it.get("aggregatedOutput") or "")[-20_000:], exit_code=it.get("exitCode"))
                sink.item(key, "command", it.get("command") or "", data,
                          "running" if not done else ("error" if status in ("failed", "declined") else "done"))
            elif t == "mcpToolCall":
                name = f"{it.get('server')}.{it.get('tool')}"
                data = {"tool": name, "command": f"{name} {json.dumps(it.get('arguments') or {}, ensure_ascii=False)[:300]}"}
                if done:
                    res = it.get("result") or {}
                    txt = "\n".join(c.get("text", "") for c in (res.get("content") or []) if isinstance(c, dict)) if isinstance(res, dict) else str(res)
                    failed = it.get("status") == "failed" or it.get("error") or (
                        isinstance(res, dict) and res.get("isError"))
                    data["output"] = f"MCP 服务调用失败：{it.get('server')}" if failed else txt[-20_000:]
                    data["exit_code"] = 1 if failed else 0
                sink.item(key, "command", data["command"], data,
                          "running" if not done else ("error" if failed else "done"))
            elif t == "fileChange":
                paths = [c.get("path") for c in it.get("changes") or [] if c.get("path")]
                failed = it.get("status") in ("failed", "declined")
                sink.item(key, "file_change", "改动文件：" + "、".join(paths), {"paths": paths},
                          ("error" if failed else "done") if done else "running")
        elif method == "item/agentMessage/delta":
            if child:
                st["replies"].add(p["threadId"])
            sink.text_delta(p.get("itemId"), p.get("delta") or "")
            st["out_est"] = st.get("out_est", 0.0) + _guess_tokens(p.get("delta") or "")
            _report(st["sink"], st.get("out_done", 0) + st["out_est"])
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            # 在想：不显示，但算进「这一轮收到了多少」，也说明它没卡住（gpt 先想几十秒是常事）
            st["out_est"] = st.get("out_est", 0.0) + _guess_tokens(p.get("delta") or "")
            _report(st["sink"], st.get("out_done", 0) + st["out_est"])
        elif method == "item/commandExecution/outputDelta":
            sink.output_delta(p.get("itemId"), p.get("delta") or "")
        elif method == "error":
            err = p.get("error") or {}
            if not p.get("willRetry"):
                st["error"] = err.get("message") if isinstance(err, dict) else str(err)
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            st["turn_id"] = turn.get("id") or st["turn_id"]
            st["completed"] = turn.get("status") == "completed"
            if turn.get("status") == "failed" and not st.get("error"):
                e = turn.get("error") or {}
                st["error"] = (e.get("message") if isinstance(e, dict) else str(e)) or "这一轮失败了"
            if st.get("wake"):
                st["turn_id"] = None    # 它自己开的那一轮完了。来接的这一轮什么时候收，看还有没有别的在跑
            else:
                st["done"].set()

    def _await_turn(self, tid):
        """一轮结束之后来的请求（比如后台子代理要确认）：请对话台开一轮来接，等到有人接手。
        没人接返回 (None, None)。"""
        with self._hold:
            held, st, _ = self._find(tid)
            if held is None or st is not None:
                return self._route(tid)
            held.orphan, held.asked, held.wanted = False, 0, True
            self._stir(held)
        deadline = time.monotonic() + _CODEX_REQUEST_WAIT
        while time.monotonic() < deadline:
            held.attached.wait(0.1)
            st, sink = self._route(tid)
            if st:
                return st, sink
            with self._hold:
                if held.orphan or self._shutdown or self._held.get(held.native) is not held:
                    break
        return None, None

    def _request(self, rid, method, p):
        with self._hold:
            held = self._find(p.get("threadId"))[0]
            if held is not None:
                held.requests += 1      # 等用户回答期间，来接的那一轮不能收
        try:
            self._answer(rid, method, p)
        finally:
            if held is not None:
                with self._hold:
                    held.requests -= 1

    def _answer(self, rid, method, p):
        st, sink = self._route(p.get("threadId"))
        rpc = self._rpc
        if not st and rpc is not None:
            st, sink = self._await_turn(p.get("threadId"))
        if not st or rpc is None:
            if rpc:
                rpc.respond(rid, error={"code": -32000, "message": "没有正在进行的对话"})
            return
        if method == "item/commandExecution/requestApproval":
            req = {"tool": "命令", "title": "Codex 要执行命令", "detail": p.get("command") or "",
                   "reason": p.get("reason") or "", "cwd": p.get("cwd") or ""}
        elif method == "item/fileChange/requestApproval":
            req = {"tool": "改文件", "title": "Codex 要改文件", "detail": p.get("grantRoot") or "",
                   "reason": p.get("reason") or ""}
        elif method == "item/tool/requestUserInput":
            detail = _tool_detail("AskUserQuestion", p)
            sink.item(f"question:{rid}", "question", f"{detail}\n暂不支持在这里填表，请在对话里回复。")
            rpc.respond(rid, error={"code": -32601, "message": "对话台暂不支持填写问卷"})
            return
        elif method == "mcpServer/elicitation/request":
            meta = p.get("_meta") or {}
            if (meta.get("codex_approval_kind") == "mcp_tool_call" and p.get("serverName") == "syncbridge"
                    and meta.get("tool_name") in _PASSIVE_TOOLS):
                # 只放行已知的查询工具
                rpc.respond(rid, {"action": "accept", "content": {}})
                return
            if meta.get("codex_approval_kind") != "mcp_tool_call":
                # 要用户填表的请求对话台还不支持：如实拒绝
                sink.item(f"question:{rid}", "question", str(p.get("message") or "工具请求填写表单")[:2000] +
                          "\n暂不支持在这里填表，已拒绝。")
                rpc.respond(rid, {"action": "decline"})
                return
            req = {"tool": "工具", "title": f"Codex 要调用 {p.get('serverName')} 的工具 {meta.get('tool_name') or ''}",
                   "detail": p.get("message") or "", "reason": str(meta.get("tool_description") or "")[:300]}
            decision = sink.approval(req)
            rpc.respond(rid, {"action": "accept" if decision in ("accept", "acceptForSession") else
                              ("cancel" if decision == "cancel" else "decline"), "content": {}})
            return
        else:
            # 不认识的请求：如实拒绝，不替用户同意
            rpc.respond(rid, error={"code": -32601, "message": f"对话台不支持 {method}"})
            return
        decision = sink.approval(req)
        if decision not in ("accept", "acceptForSession", "decline", "cancel"):
            decision = "decline"
        rpc.respond(rid, {"decision": decision})

    @staticmethod
    def _reload(rpc, params):
        # 对已经加载的原生会话，resume 会忽略新的配置。只卸载自己刚续接的这一条。
        try:
            rpc.call("thread/unsubscribe", {"threadId": params["threadId"]})
        except _RpcError as exc:
            if exc.code == -32601:
                return  # 老版本仍可用 turn/start
            raise
        for attempt in range(11):
            try:
                rpc.call("thread/resume", params)
                return
            except _RpcError as exc:
                if attempt == 10 or "is closing" not in str(exc).lower():
                    raise
                time.sleep(.1)

    # ---------- 跑一轮 ----------
    def run_turn(self, *, thread_id, cwd, native_id, model, mode, history, tools_used, user_text, sink,
                 mcp=None, attachments=None, compact=False, effort="", human=True, wake=False, context="") -> dict:
        st = {"sink": sink, "done": threading.Event(), "error": None, "turn_id": None, "app_thread": thread_id,
              "agents": {}, "summaries": {}, "replies": set(), "spawned": set(), "wake": wake}
        self._runs[thread_id] = st      # 从这里起，点停止就找得到这一轮
        self._cancel_unload(thread_id)  # 又有一轮了：不卸
        result = None
        try:
            if wake:
                result = self._wake_turn(st, native_id, mode)
            else:
                result = self._send_turn(st, thread_id=thread_id, cwd=cwd, native_id=native_id, model=model, mode=mode,
                                         history=history, tools_used=tools_used, user_text=user_text, sink=sink, mcp=mcp,
                                         attachments=attachments, compact=compact, effort=effort, human=human,
                                         context=context)
            return result
        finally:
            if self._runs.get(thread_id) is st:
                del self._runs[thread_id]
            native = (result or {}).get("native_id") or native_id
            if native:
                self.unload_later(thread_id, native)

    # ---------- 空闲的会话从共用进程里卸下（照 T3 Code 的 ProviderSessionManager.unloadIdleThread） ----------
    # 所有 Codex 对话共用一个 app-server。原来一个会话加载进去就一直挂着，到同桥重启才卸；
    # T3 是空闲 2 分钟（DEFAULT_IDLE_TIMEOUT_MS）就卸，还在跑、有后台命令或子代理的不卸；
    # 子任务的结果交给主对话以后，到点时在 Codex 那头归档（再发消息时续接会先恢复）。
    def unload_later(self, thread_id, native_id=None, archive=False, delay=None):
        with self._idle_lock:
            old = self._idle.pop(thread_id, None)
            if old:
                old[0].cancel()
            native = native_id or (old[1] if old else None)
            if not native or self._shutdown:
                return
            archive = archive or bool(old and old[2] and old[1] == native)
            timer = threading.Timer(_CODEX_IDLE_UNLOAD if delay is None else delay, self._unload_idle,
                                    args=(thread_id, native, archive))
            timer.daemon = True
            self._idle[thread_id] = (timer, native, archive)
            timer.start()

    def _cancel_unload(self, thread_id):
        with self._idle_lock:
            old = self._idle.pop(thread_id, None)
            if old:
                old[0].cancel()

    def _still_working(self, thread_id):
        """还在跑，或者后台还有命令、子代理：不卸（卸了会把后台的命令一起停掉）。"""
        if thread_id in self._runs or any(st.get("app_thread") == thread_id for st in list(self._turns.values())):
            return True
        held = self._held_for(thread_id)
        if held is None or not _alive(held.rpc):
            return False
        with self._hold:
            return bool(held.commands) or any(child != held.native and turn for child, turn in held.turns.items())

    def _unload_idle(self, thread_id, native, archive):
        with self._idle_lock:
            now = self._idle.get(thread_id)
            if not now or now[1] != native or now[2] != archive:
                return      # 被新的一轮或新的安排换掉了
            del self._idle[thread_id]
        if self._still_working(thread_id):
            self.unload_later(thread_id, native, archive)
            return
        rpc = self._rpc
        if self._shutdown or rpc is None or not _alive(rpc):
            return
        try:
            rpc.call("thread/archive" if archive else "thread/unsubscribe", {"threadId": native}, timeout=10)
        except Exception:
            pass    # 老版本没有这个方法、会话已经不在：都不用管

    def _resume(self, rpc, params):
        """续接。照 T3（CodexAdapterV2.resumeNativeThread）：归档过的先 thread/unarchive；
        正在卸下（「thread … is closing」）就稍等再续接，最多等 3 秒。"""
        unarchived = False
        for attempt in range(31):
            try:
                return rpc.call("thread/resume", params) or {}
            except RuntimeError as exc:
                text = str(exc).lower()
                if not unarchived and re.search(r"session \S+ is archived|codex unarchive", text):
                    unarchived = True
                    rpc.call("thread/unarchive", {"threadId": params["threadId"]})
                    continue
                if "is closing" in text and attempt < 30:
                    time.sleep(0.1)
                    continue
                raise

    def _wake_turn(self, st, native_id, mode):
        """调度器开来接的一轮（它自己又开始干活了，或者后台的活有了结果）：不发用户的消息，把两轮之间先记下的和
        接下来到的交给界面，到它和它的子代理都停下来、也没有等着回答的请求为止。
        后台命令、子代理结束了，Codex 不会自己回头看：主会话空着时照 T3 Code 补一轮把结果告诉它，它的回答也接在这一轮里。"""
        with self._hold:
            held = self._held.get(native_id)
        if held is None or held.app_thread != st["app_thread"] or not _alive(held.rpc):
            return {"native_id": native_id, "error": None}      # 要接的那个进程已经不在了，没有东西可接
        tier = normalize_mode(self.name, mode)
        with self._hold:
            st.update(held=held, agents=held.agents, rpc=held.rpc, turn_id=held.turns.get(native_id) or None,
                      turn_params=_codex_permissions("ask" if tier == "plan" else tier)[1])
        self._attach(held, st)
        told = False    # 一轮只告诉一件事；还有欠着的，这一轮完了再开一轮（T3 Code 也是一件事一轮）
        try:
            while True:
                text = None
                with self._hold:
                    stop_at = st.get("stop_at")
                    if held.owed and not told and (st.get("stop") or native_id not in held.turns):
                        text, told = held.owed.pop(0), True
                        if st.get("stop"):
                            text = None     # 用户停了这一轮：这句不发了，也不补发
                        else:
                            held.turns[native_id] = ""      # 先占着，免得回执到之前这一轮被当成「没事了」收掉
                    elif (not held.turns and not held.requests) or (stop_at is not None and time.monotonic() >= stop_at):
                        self._detach(held, st)      # 和「插话另开一轮」不会交错
                        break
                if text is not None:
                    self._tell(held, st, text)
                    continue
                if not _alive(held.rpc):
                    if not st.get("stop"):
                        st["error"] = "Codex 本机服务意外退出"
                    break
                time.sleep(_KEEP_POLL)
        finally:
            self._detach(held, st)
        self._summaries(st)
        return {"native_id": native_id, "error": st["error"]}

    def _tell(self, held, st, text):
        """把后台的结果当一条消息发给 Codex（turn/start）。它由此开的那一轮记在来接的这一轮名下。"""
        native = held.native
        st["sink"].item("wake-told", "notice", "把后台的结果告诉 Codex：" + text.split("\n", 1)[0][:300])
        try:
            r = held.rpc.call("turn/start", {"threadId": native, "input": _codex_inputs(text, None),
                                             **st.get("turn_params", {})}) or {}
        except Exception as exc:
            with self._hold:
                if held.turns.get(native) == "":
                    del held.turns[native]
            st["error"] = str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else f"{type(exc).__name__}: {exc}"
            return
        with self._hold:
            if native in held.turns:
                st["turn_id"] = (r.get("turn") or {}).get("id") or st.get("turn_id")

    @staticmethod
    def _summaries(st):
        for agent, message in st["summaries"].items():
            if agent not in st["replies"]:
                _SubagentSink(st["sink"], agent, st["agents"][agent]).item("summary", "assistant", message)

    def _send_turn(self, st, *, thread_id, cwd, native_id, model, mode, history, tools_used, user_text, sink,
                   mcp, attachments, compact, effort, human, context="") -> dict:
        tier = normalize_mode(self.name, mode)
        custom = "" if self._exe_finder else tool_prefs.exe("codex")
        # 「再发一次就照办」要对得上的那组设置
        key = json.dumps([native_id or "", cwd, model or "", tier, effort or "", custom or ""], default=str)
        with self._lock:
            swap = self._stale(custom) and not self._swap_ok
        if swap and self._work():
            # Codex 更新了或改了程序位置，这一轮要换进程，后台的活会跟着停：先说清楚
            self._confirm(thread_id, key, human)
            self._swap_ok = True
        rpc = self._desk_rpc()
        if tier == "plan":
            tier = "ask"
            sink.item("permission-mode", "notice", _NO_CODEX_PLAN)
        thread_permissions, turn_permissions = _codex_permissions(tier)
        config = _codex_config(mcp)
        suggest = getattr(sink, "suggest", None) if native_id and not compact else None
        resumed = {}
        if native_id:
            try:
                params = {"threadId": native_id, "excludeTurns": True, **thread_permissions}
                if config:
                    params["config"] = config
                resumed = self._resume(rpc, params)
            except RuntimeError as e:
                if "active writer" in str(e).lower():
                    # 会话还在，只是别的程序（比如 Codex 桌面版）正开着写它。另开会话会把对话分成两份，宁可停下说清楚。
                    raise RuntimeError(_CODEX_BUSY) from e
                if not any(k in str(e).lower() for k in ("no rollout found", "thread not found")):
                    raise   # 登录、网络、配置等别的错：照实报，不另开会话
                native_id = ""   # 原会话找不到了（Codex 原话「no rollout found for thread id …」）：新开并交接全部历史
                return {"native_id": "", "error": "resume_failed"}
        # 默认模型可能和列表里的默认项不同，续接时优先用实际返回的模型。
        active = model or resumed.get("model")
        if effort:
            catalog = self.models()
            row = next((m for m in catalog if (m["id"] == active if active else m["default"])), {})
            if effort not in row.get("efforts", []):
                sink.reset_effort(effort)
                effort = ""
        if not native_id:
            params = {"cwd": cwd, **thread_permissions}
            if model:
                params["model"] = model
            if effort and model:
                # 部分版本在加载时限制最高等级。仅覆盖本次会话，不写配置文件。
                config["model_reasoning_effort"] = effort
            if config:
                params["config"] = config
            try:
                r = rpc.call("thread/start", params)
            except _RpcError as exc:
                if "model_reasoning_effort" not in config or exc.code != -32602 or "effort" not in str(exc).lower():
                    raise
                sink.reset_effort(effort)
                effort = ""
                config.pop("model_reasoning_effort")
                r = rpc.call("thread/start", params)
            native_id = (r.get("thread") or {}).get("id")
            if effort and not model and r.get("model") and r["model"] != row["id"]:
                if not any(m["id"] == r["model"] and effort in m["efforts"] for m in catalog):
                    sink.reset_effort(effort)
                    effort = ""
        elif not compact and active:
            previous = getattr(sink, "previous_effort", "")
            clearing = not effort and isinstance(previous, str) and previous
            if (effort and resumed.get("reasoningEffort") != effort) or clearing:
                # config 里只指定模型可清除上一轮的覆盖，重新读取工具默认等级。
                overrides = {**config, "model": active}
                if effort:
                    overrides["model_reasoning_effort"] = effort
                with self._hold:
                    held = self._held.get(native_id)
                if held is not None and held.rpc is rpc and self._busy(held):
                    # 卸载会话会把它的后台终端一起停掉（T3 Code：后台有活的会话不卸载）
                    self._confirm(thread_id, key, human)
                try:
                    self._reload(rpc, {**params, "config": overrides})
                except _RpcError as exc:
                    if not effort or exc.code != -32602 or "effort" not in str(exc).lower():
                        raise
                    sink.reset_effort(effort)
                    effort = ""
                    rpc.call("thread/resume", {**params, "config": {**config, "model": active}})
        items = handoff.as_response_items(history, tools_used) if history else []
        if items:
            rpc.call("thread/inject_items", {"threadId": native_id, "items": items})
        held = self._keep(native_id, rpc, thread_id, sink)
        st.update(held=held, agents=held.agents, rpc=rpc)
        self._attach(held, st)
        try:
            if st.get("stop") or _cancelled(sink):
                # 还没发出去就点了停止：这条不发了
                st["skipped"] = True
                st["done"].set()
                return {"native_id": native_id, "error": None}
            if compact:
                try:
                    rpc.call("thread/compact/start", {"threadId": native_id})
                except _RpcError as e:
                    if e.code == -32601:
                        return {"error": "这个工具不支持压缩"}
                    raise
            else:
                params = {"threadId": native_id, "input": _codex_inputs(user_text, attachments), **turn_permissions,
                          "additionalContext": _codex_context(context)}
                if model:
                    params["model"] = model
                if effort:
                    params["effort"] = effort
                try:
                    r = self._call_turn(rpc, "turn/start", params)
                except _RpcError as exc:
                    # 只重试明确被拒绝的参数，不重发执行中断或超时的请求。
                    if "effort" not in params or exc.code != -32602 or "effort" not in str(exc).lower():
                        raise
                    sink.reset_effort(effort)
                    r = self._call_turn(rpc, "turn/start", {k: v for k, v in params.items() if k != "effort"})
                st["turn_id"] = (r.get("turn") or {}).get("id") or st["turn_id"]
            while not st["done"].wait(1):
                if not rpc.alive():
                    st["error"] = "Codex 本机服务意外退出"
                    break
        finally:
            self._detach(held, st)
        self._summaries(st)
        if suggest and st.get("completed") and not st["error"] and st["turn_id"]:
            threading.Thread(target=_codex_sample, args=(rpc, native_id, st["turn_id"], suggest), daemon=True).start()
        if compact and not st["error"]:
            if st.get("completed") and st.get("compacted"):
                return {"notice": "Codex 已压缩上下文（contextCompaction）"}
            return {"notice": "未收到 Codex 压缩完成的确认"}
        return {"native_id": native_id, "error": st["error"]}

    def _call_turn(self, rpc, method, params, **kw):
        """发 turn/start、turn/steer。旧版 Codex 不认 additionalContext 就去掉再发一次，以后都不带。"""
        if self._no_context:
            params = {k: v for k, v in params.items() if k != "additionalContext"}
        try:
            return rpc.call(method, params, **kw)
        except _RpcError as exc:
            if "additionalContext" not in params or "additionalcontext" not in str(exc).lower():
                raise
            self._no_context = True
            return rpc.call(method, {k: v for k, v in params.items() if k != "additionalContext"}, **kw)

    def steer(self, thread_id, text, attachments=None, context="") -> bool:
        """往正在跑的这一轮里插话（Codex 的 turn/steer）。这一轮已经结束、或这种轮次不能插话时返回 False。"""
        for nid, st in list(self._turns.items()):
            rpc = st.get("rpc") or self._rpc
            if st.get("app_thread") != thread_id or not rpc:
                continue
            if st.get("turn_id"):
                try:
                    self._call_turn(rpc, "turn/steer", {"threadId": nid, "expectedTurnId": st["turn_id"],
                                                        "input": _codex_inputs(text, attachments),
                                                        "additionalContext": _codex_context(context)}, timeout=30)
                    return True
                except Exception:
                    return False
            held = st.get("held")
            if st.get("wake") and held is not None:
                # 来接后台子代理的这一轮里，Codex 自己并没有在跑：用户这时说话，就照常另开一轮，由这一轮接着
                with self._hold:
                    if self._turns.get(nid) is not st or st.get("stop") or nid in held.turns:
                        return False
                    held.turns[nid] = ""    # 先占着，免得回执到之前这一轮被当成「没事了」收掉
                try:
                    r = self._call_turn(rpc, "turn/start", {"threadId": nid, "input": _codex_inputs(text, attachments),
                                                            **st.get("turn_params", {}),
                                                            "additionalContext": _codex_context(context)}, timeout=30) or {}
                except Exception:
                    with self._hold:
                        if held.turns.get(nid) == "":
                            del held.turns[nid]
                    return False
                with self._hold:
                    if nid in held.turns:
                        st["turn_id"] = (r.get("turn") or {}).get("id") or st.get("turn_id")
                return True
        return False

    def _terminate(self, held, rpc, thread, pid):
        """结束一个后台终端（thread/backgroundTerminals/terminate）。旧版 Codex 没有这个方法、会话已经卸载、
        进程已经退出，都不用再管：停止本身已经送到了。"""
        try:
            result = rpc.call("thread/backgroundTerminals/terminate", {"threadId": thread, "processId": pid},
                              timeout=10)
        except Exception:
            return
        if isinstance(result, dict) and result.get("terminated") is True:
            with self._hold:
                for item, row in list(held.commands.items()):
                    if row[0] == thread and row[1] == pid:
                        del held.commands[item]

    def interrupt(self, thread_id) -> bool:
        """停下这一轮。照 T3 Code（CodexAdapterV2.ts 的 interruptTurn）：这一轮还没开始，就等它开始再中断；
        这一轮名下的子代理一起中断，它开的后台终端一起结束（Codex 中断一轮之后，命令还会接着跑）。"""
        st = self._runs.get(thread_id)
        if st is None:
            return False
        st["stop"] = True       # 还没发出去的这一轮不发了
        held, wake = st.get("held"), st.get("wake")
        deadline = time.monotonic() + _CODEX_START_WAIT
        while not wake and not st.get("turn_id") and not st["done"].is_set():
            if time.monotonic() >= deadline or self._runs.get(thread_id) is not st:
                return False    # 十秒还没开始：停止送不到
            time.sleep(0.02)
        if st.get("skipped"):
            return True
        held = st.get("held")
        rpc = st.get("rpc") or self._rpc
        native = held.native if held is not None else next((n for n, s in list(self._turns.items()) if s is st), None)
        if not rpc or not native:
            return False
        root, children, terminals = st.get("turn_id"), [], []
        with self._hold:
            if held is not None:
                root = root or (held.turns.get(native) if wake else None)
                # 来接的一轮没有自己开的子代理：这个对话还在跑的子代理都归它管
                kids = set(held.agents) if wake else set(st.get("spawned") or ())
                children = [(child, turn) for child, turn in held.turns.items() if child in kids and turn]
                # 只结束这一轮和它的子代理开的终端；更早的轮次留下的（比如开着的开发服务器）不动
                terminals = [(row[0], row[1]) for row in held.commands.values()
                             if row[1] and (row[0] in kids or (root and row[0] == native and row[2] == root))]
                if len(held.stopping) > 64:
                    held.stopping.clear()
                held.stopping.update(turn for turn in (root, *(turn for _, turn in children)) if turn)
        stopped = False
        if root:
            try:
                rpc.call("turn/interrupt", {"threadId": native, "turnId": root}, timeout=30)
                stopped = True
            except Exception:
                if not wake:
                    return False
        for child, turn in children:
            try:
                rpc.call("turn/interrupt", {"threadId": child, "turnId": turn}, timeout=10)
                stopped = True
            except Exception:
                pass    # 它刚好自己结束了，Codex 会拒绝
        for thread, pid in terminals:
            self._terminate(held, rpc, thread, pid)
        if wake:
            # 子代理迟迟不报结束也不能一直卡在「正在停止」
            st["stop_at"] = time.monotonic() + (_STOP_GRACE if stopped else 0)
            return True
        return stopped
