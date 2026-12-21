"""DeepSeek Harness（dsh）的驱动：走它自带的标准 ACP（`dsh --profile acp`），协议记账和 Antigravity 共用 acp.py。

和 Antigravity 不一样的地方（2026-12-21 用 dsh 0.3.0-rc.4 逐条实测过）：
- 权限档只能在启动时用环境变量 DSH_PERMISSION_MODE 定，而且只在新开会话时写进会话日志
  （permission/preset、sandbox/mode、approval/policy 三条），续接时按日志里的来，进程的设置管不着。
  实测：「自动改文件」开的会话拿到「每次都问」的进程里续接，照样不问就改文件（3 次 3 次）。
  所以每档各开一个进程，同桥记下每个 dsh 会话开的时候是哪一档；换了档就不续接，另开一个会话并交接历史。
  每轮开头 session/resume、结尾 session/close（两步都在 0.1 秒内），换 MCP 也不会串。
- 续接只有 session/resume，没有 load。原会话不在了回 -32602「session is not resumable」，目录不对回「session cwd does not match」。
- 一个会话同时只跑一个提示词，不能插话；没有 /compact 这类命令，也没有计划模式和自动审查。
- 新开会话（哪怕一句没说）也会存进 dsh 的历史，ACP 又删不掉。所以查模型清单时另起一个进程，
  用 --patch 把会话和缓存的存放位置改到同桥自己的临时目录，查完连目录一起删掉。
- dsh 默认在用户给「反馈」时上传会话记录（session-telemetry-otel 的 FEEDBACK_ONLY）。同桥没有反馈入口，
  启动时一律设 DSH_TELEMETRY_MODE=DISABLED，不构造上传通道。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import acp, tool_prefs
from .providers import _LABELS, _RpcAdapter, _RpcError, _tier_rows, _tokens, normalize_mode

NAME = "DeepSeek Harness"
_MISSING = "没装 DeepSeek Harness（dsh）"
_MODEL_TTL = 10 * 60          # 用户在 dsh 里加了模型，十分钟内就能在同桥看到
_MODEL_VERSION = 1
_PROBE_BUDGET = 8             # 查清单时逐个模型问思考等级，最多花这么多秒
_log = logging.getLogger(__name__)

# 同桥的档 → dsh 的文件沙箱模式。default 不设，沿用用户自己的 DSH_PERMISSION_MODE 或 dsh 的默认（workspace-write）。
_SANDBOX = {"ask": "read-only", "edits": "workspace-write", "full": "danger-full-access"}
_UNSUPPORTED = {"auto": "DeepSeek Harness 没有自动审查，退回每次都问。",
                "plan": "DeepSeek Harness 的 ACP 不支持计划模式，退回每次都问。"}
_EDIT_TOOLS = {"write", "edit", "apply_patch"}
_SHELL_TOOLS = {"pwsh", "bash"}
_PATCH_FILES = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.M)


def _command() -> list[str]:
    """测试用 SB_DSH_EXE；其次是工具接入页里指定的程序位置；最后找 PATH 上的 dsh（npm 全局装的是 dsh.cmd）。"""
    override = os.environ.get("SB_DSH_EXE", "").strip()
    if override:
        if Path(override).is_file():
            return [override]
        if os.name == "nt":
            return [s[1:-1] if s.startswith(('"', "'")) else s for s in shlex.split(override, posix=False)]
        return shlex.split(override)
    custom = tool_prefs.exe("dsh")
    if custom:
        return [custom]
    found = shutil.which("dsh")
    return [found] if found else []


def _env(tier):
    env = {**os.environ, "DSH_TELEMETRY_MODE": "DISABLED"}
    sandbox = _SANDBOX.get(tier)
    if sandbox:
        env["DSH_PERMISSION_MODE"] = sandbox
    return env


def _tier_label(key):
    return _LABELS.get(key, "工具默认")


def _restart(why, key):
    return why + f"按「{_tier_label(key)}」另开了一个会话，前面的对话已交接过去"


def _yaml_path(path: Path) -> str:
    # YAML 单引号里反斜杠原样保留，单引号本身要写两遍。
    return "'" + str(path).replace("'", "''") + "'"


class _DshTurn(acp._Turn):
    label = NAME
    launch = staticmethod(lambda call: None)   # dsh 的子代理步骤不经 ACP 发出来，没有可归组的卡片

    def __init__(self, *args, cwd, **kwargs):
        super().__init__(*args, **kwargs)
        self.cwd = Path(cwd)

    def tool_info(self, call):
        """dsh 的工具一律报 kind=other，靠工具名分：写文件的算改动，pwsh/bash 算命令。路径按会话目录补全。"""
        name = call.get("title") or ""
        raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        if name in _SHELL_TOOLS:
            call["kind"] = "execute"
        elif name in _EDIT_TOOLS or (name == "str_replace_editor" and raw.get("command") not in (None, "view")):
            call["kind"] = "edit"
        edit, paths, command = acp._tool_info(call)
        if name == "apply_patch" and isinstance(raw.get("input"), str):
            paths = [*paths, *_PATCH_FILES.findall(raw["input"])]
        paths = list(dict.fromkeys(p if Path(p).is_absolute() else str(self.cwd / p) for p in paths))
        return edit, paths, command


def _model_rows(config, efforts):
    """把 session/new 返回的 model 选项摊平。值是 dsh 自己的不透明字符串（形如 ["provider","model-id"]），原样当编号。"""
    picker = acp._select(config, "model")
    groups = [g for g in picker.get("options") or [] if isinstance(g, dict)]
    many = len(groups) > 1
    rows = []
    for group in groups:
        for c in group.get("options", [group]):
            if not isinstance(c, dict) or not isinstance(c.get("value"), str) or not c["value"]:
                continue
            label = c.get("name") or c["value"]
            if many and group.get("name"):
                label = f"{group['name']} · {label}"
            row = {"id": c["value"], "label": label, "default": c["value"] == picker.get("currentValue")}
            if efforts.get(c["value"]):
                row["efforts"] = efforts[c["value"]]
            rows.append(row)
    return rows


def _levels(config):
    return list(dict.fromkeys(c["value"] for c in acp._choices(acp._select(config, "reasoning_effort"))))


class DshAdapter(_RpcAdapter):
    name = "dsh"
    session_effort = True     # 思考等级按会话的 reasoning_effort 选项设，由驱动自己核对
    can_steer = False
    MODES = [("default", "按 DeepSeek Harness 的默认设置"), *_LABELS.items()]

    def __init__(self, state=None):
        super().__init__()
        self.state = Path(state) if state else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SyncBridge"
        self._lock = threading.RLock()
        self._models_lock = threading.Lock()
        self._pool = {}           # 档 → (启动命令, 进程, 是否支持图片)
        self._turns = {}          # 会话编号 → _DshTurn
        self._model_file = self.state / "dsh-models.json"
        self._tier_file = self.state / "dsh-sessions.json"   # dsh 会话编号 → 开的时候用的档
        self._available_until = 0
        self._available_cmd = None
        self._available = (False, _MISSING)

    def tiers(self):
        return _tier_rows({"ask": "dsh 只读：要改文件时先来问你，读文件不问。",
                           "edits": "工作目录里的文件直接改，出了工作目录先问你。",
                           "full": "不限制改文件；dsh 发来的权限请求一律只允许这一次。"}, _UNSUPPORTED)

    def commands(self):
        return []

    def supports_compact(self, native_id):
        return False

    def available(self):
        with self._lock:
            cmd = _command()
            if time.monotonic() >= self._available_until or cmd != self._available_cmd:
                self._available_cmd = cmd
                self._available = (False, _MISSING)
                if cmd:
                    try:
                        r = subprocess.run([*cmd, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
                        self._available = (True, "") if r.returncode == 0 else (
                            False, "DeepSeek Harness 启动不了：" + (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip()[-200:])
                    except FileNotFoundError:
                        pass
                    except (OSError, subprocess.TimeoutExpired) as e:
                        self._available = (False, f"检查 DeepSeek Harness 失败：{e}")
                self._available_until = time.monotonic() + 60
            return self._available

    # ---------- 进程 ----------
    def _start(self, cmd, tier, extra=()):
        rpc = self._open_rpc([*cmd, "--profile", "acp", *extra], NAME, env=_env(tier))
        rpc.on_notify = lambda method, p: self._notify(rpc, method, p)
        rpc.on_request = lambda rid, method, p: self._request(rpc, rid, method, p)
        try:
            init = rpc.call("initialize", {"protocolVersion": 1, "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}, timeout=60)
            if init.get("protocolVersion") != 1:
                raise RuntimeError("DeepSeek Harness 没有返回支持的 ACP 版本")
            caps = init.get("agentCapabilities") or {}
            if (caps.get("sessionCapabilities") or {}).get("resume") is None:
                raise RuntimeError("这个版本的 DeepSeek Harness 不支持续接会话（session/resume）")
            return rpc, bool((caps.get("promptCapabilities") or {}).get("image"))
        except Exception:
            rpc.close()
            raise

    def _connect(self, tier):
        key = tier if tier in _SANDBOX else "default"
        with self._lock:
            cmd = _command()
            old = self._pool.get(key)
            if old and old[1].alive():
                busy = any(t.rpc is old[1] for t in self._turns.values())
                if old[0] == cmd or busy:
                    return old[1], old[2]
                old[1].close()   # 工具接入页里换了程序位置：这一档空下来时换成新的那份
            if not cmd:
                raise RuntimeError(_MISSING)
            rpc, images = self._start(cmd, key)
            self._pool[key] = (cmd, rpc, images)
            return rpc, images

    def shutdown(self, deadline):
        super().shutdown(deadline)
        with self._lock:
            self._pool.clear()

    def close(self):
        with self._lock:
            for _, rpc, _ in self._pool.values():
                rpc.close()
            self._pool.clear()

    # ---------- 模型清单 ----------
    def _cached_models(self):
        try:
            cache = json.loads(self._model_file.read_text(encoding="utf-8"))
            if (isinstance(cache, dict) and cache.get("version") == _MODEL_VERSION
                    and cache.get("cmd") == _command() and 0 <= time.time() - cache["fetched_at"] < _MODEL_TTL):
                rows = cache["models"]
                if isinstance(rows, list) and all(
                        isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
                        and isinstance(m.get("label"), str) and isinstance(m.get("default"), bool)
                        and isinstance(m.get("efforts", []), list) for m in rows):
                    return rows
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass   # 缓存丢了或写坏了都重新查
        return None

    def models(self):
        with self._models_lock:
            cached = self._cached_models()
            if cached is not None:
                return cached
            cmd = _command()
            if not cmd:
                raise RuntimeError(_MISSING)
            rows = self._probe_models(cmd)
            try:
                acp._write_json(self._model_file, {"version": _MODEL_VERSION, "fetched_at": time.time(),
                                                   "cmd": cmd, "models": rows})
            except OSError as e:
                _log.warning("保存 dsh 模型清单失败：%s", e)
            return rows

    def _probe_models(self, cmd):
        """另起一个只用来查清单的进程：会话和缓存都存进同桥的临时目录，查完删掉，dsh 自己的历史里不留空会话。"""
        root = self.state / "dsh-probe" / uuid.uuid4().hex
        work = root / "workspace"
        work.mkdir(parents=True)
        patch = root / "probe.patch.yml"
        patch.write_text("# 同桥查模型清单用：会话和缓存不进 dsh 自己的目录\n"
                         f"- id: session-persistence-jsonl\n  config:\n    root: {_yaml_path(root / 'sessions')}\n"
                         f"- id: storage-json\n  config:\n    root: {_yaml_path(root / 'storages')}\n", encoding="utf-8")
        rpc = None
        try:
            rpc, _ = self._start(cmd, None, ["--patch", str(patch)])
            session = rpc.call("session/new", {"cwd": str(work.resolve()), "mcpServers": []}, timeout=60)
            sid = session["sessionId"]
            current = acp._select(session, "model").get("currentValue")
            efforts = {current: _levels(session)} if current else {}
            deadline = time.monotonic() + _PROBE_BUDGET
            for row in _model_rows(session, {}):
                if row["id"] in efforts or time.monotonic() >= deadline:
                    continue
                try:   # reasoning_effort 只描述当前模型，在这个临时会话里逐个切过去问
                    changed = rpc.call("session/set_config_option", {"sessionId": sid, "configId": "model",
                                                                     "value": row["id"]},
                                       timeout=max(.1, deadline - time.monotonic()))
                    efforts[row["id"]] = _levels(changed or {})
                except (RuntimeError, OSError):
                    pass   # 某个模型切不过去时，其余照常
            rows = _model_rows(session, efforts)
            try:
                rpc.call("session/close", {"sessionId": sid}, timeout=10)
            except (RuntimeError, OSError):
                pass
            return rows
        finally:
            if rpc:
                rpc.close()   # 等进程退出，Windows 上才删得掉它占着的文件
            shutil.rmtree(root, ignore_errors=True)

    # ---------- 通知和权限请求 ----------
    def _notify(self, rpc, method, p):
        turn = self._turns.get(p.get("sessionId"))
        if method == "session/update" and turn and turn.rpc is rpc:
            turn.update(p.get("update") or {})

    def _request(self, rpc, rid, method, p):
        if method != "session/request_permission":
            rpc.respond(rid, error={"code": -32601, "message": f"对话台不支持 {method}"})
            return
        turn = self._turns.get(p.get("sessionId"))
        if not turn or turn.rpc is not rpc:
            rpc.respond(rid, {"outcome": {"outcome": "cancelled"}})
            return
        turn.permission(rid, p)

    # ---------- 每个会话开的时候用的档 ----------
    def _session_tier(self, sid):
        try:
            data = json.loads(self._tier_file.read_text(encoding="utf-8"))
            value = data.get(sid) if isinstance(data, dict) else None
            return value if value in (*_SANDBOX, "default") else None
        except (OSError, ValueError):
            return None

    def _remember_tier(self, sid, key):
        with self._lock:
            try:
                data = json.loads(self._tier_file.read_text(encoding="utf-8"))
                data = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                data = {}
            data[sid] = key
            try:
                acp._write_json(self._tier_file, data)
            except OSError as e:
                _log.warning("记录 dsh 会话的权限档失败：%s", e)   # 下次续接时记不清，会另开会话，不会越权

    # ---------- 一轮 ----------
    @staticmethod
    def _tier(mode, sink):
        tier = normalize_mode("dsh", mode)
        if tier in _UNSUPPORTED:
            sink.item("permission-mode", "notice", _UNSUPPORTED[tier])
            return "ask"
        return tier

    def run_turn(self, *, thread_id, cwd, native_id, model, mode, history, tools_used, user_text, sink,
                 mcp=None, attachments=None, compact=False, effort=""):
        if compact:
            return {"error": "这个工具不支持压缩"}
        tier = self._tier(mode, sink)
        key = tier if tier in _SANDBOX else "default"
        recorded = self._session_tier(native_id) if native_id else None
        if recorded and recorded != key:
            # dsh 会话的权限在开的时候就定死了：不能拿老会话按新档跑，另开一个并交接历史
            return {"native_id": "", "error": "resume_failed",
                    "restart": _restart(f"这个 DeepSeek Harness 会话开的时候是「{_tier_label(recorded)}」，它中途改不了权限，", key)}
        rpc, images = self._connect(tier)
        atts = list(attachments or [])
        if not images and any(a["kind"] == "image" for a in atts):
            # initialize 里没声明收图片：改成发文件路径（resource_link），模型能用自己的工具去读
            atts = [{**a, "kind": "file"} if a["kind"] == "image" else a for a in atts]
            sink.item("dsh-images", "notice", "这个 DeepSeek Harness 不收图片，图片按文件路径发过去了")
        blocks = acp._prompt(user_text, history, tools_used, atts)
        if mcp and mcp.get("hidden_skills"):
            sink.item("dsh-skills", "notice", "DeepSeek Harness 的 ACP 不支持按会话隐藏技能")
        params = {"cwd": str(Path(cwd).resolve()), "mcpServers": acp._acp_servers(mcp)}
        cancelled = getattr(sink, "cancelled", None)
        if isinstance(cancelled, threading.Event) and cancelled.is_set():
            return {"native_id": native_id or "", "error": None}
        if native_id:
            try:
                session = rpc.call("session/resume", {**params, "sessionId": native_id}, timeout=60) or {}
            except _RpcError as e:
                if "not resumable" in str(e):
                    return {"native_id": "", "error": "resume_failed"}   # 原会话真没了：新开并交接全部历史
                if "cwd does not match" in str(e):
                    return {"native_id": native_id, "error": "DeepSeek Harness 的原会话记在别的工作目录下，"
                                                             "换回原来的目录再发，或者新开一个对话"}
                raise   # 别的错照实告诉用户，不另开会话
            if recorded is None:
                # 会话还在，但同桥没记下它开的时候用的档（比如记录文件丢了）：宁可另开，也不按可能更宽的权限跑
                try:
                    rpc.call("session/close", {"sessionId": native_id}, timeout=30)
                except (RuntimeError, OSError):
                    pass
                return {"native_id": "", "error": "resume_failed",
                        "restart": _restart("记不清这个 DeepSeek Harness 会话开的时候用的权限，为了不越权，", key)}
        else:
            session = rpc.call("session/new", params, timeout=60)
            native_id = session["sessionId"]
            self._remember_tier(native_id, key)
        try:
            config = session
            if model:
                live = {m["id"] for m in _model_rows(session, {})}
                if model not in live:
                    sink.remap_model("", "")   # 这个模型在 dsh 里没了：按它的默认模型跑
                    model = effort = ""
                elif model != acp._select(session, "model").get("currentValue"):
                    config = rpc.call("session/set_config_option", {"sessionId": native_id, "configId": "model",
                                                                     "value": model}) or session
            if effort:
                if effort not in _levels(config):
                    sink.reset_effort(effort)
                elif effort != acp._select(config, "reasoning_effort").get("currentValue"):
                    rpc.call("session/set_config_option", {"sessionId": native_id, "configId": "reasoning_effort",
                                                          "value": effort})
            turn = _DshTurn(rpc, native_id, thread_id, sink, tier, cwd=params["cwd"])
            self._turns[native_id] = turn
            try:
                if turn.cancelled.is_set():
                    return {"native_id": native_id, "error": None}
                result = rpc.call("session/prompt", {"sessionId": native_id, "prompt": blocks}, timeout=None) or {}
            finally:
                self._turns.pop(native_id, None)
                turn.finish_text("interrupted" if turn.cancelled.is_set() else "done")
            reason = result.get("stopReason")
            if reason == "cancelled":
                turn.cancelled.set()
            usage = result.get("usage")
            if isinstance(usage, dict):
                sink.usage.update(_tokens(input=usage.get("inputTokens"), output=usage.get("outputTokens"),
                                          cached=usage.get("cachedReadTokens"), written=usage.get("cachedWriteTokens")))
            error = None
            if reason == "refusal":
                error = "DeepSeek Harness 的模型拒绝回答这一轮"
            elif not reason:
                error = f"{NAME} 没有正常结束这一轮"
            return {"native_id": native_id, "error": error}
        finally:
            try:   # 每轮都收尾关掉：下一轮可能换档（换进程）或换 MCP，靠 resume 重新挂上
                rpc.call("session/close", {"sessionId": native_id}, timeout=30)
            except (RuntimeError, OSError) as e:
                _log.warning("关闭 dsh 会话 %s 失败：%s", native_id, e)

    def interrupt(self, thread_id):
        for turn in list(self._turns.values()):
            if turn.thread_id == thread_id:
                turn.cancel()
                return True
        return False

    def steer(self, thread_id, text, attachments=None):
        return False   # dsh 每个会话一次只收一个提示词
