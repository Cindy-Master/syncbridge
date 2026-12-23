"""对话共用一个 agy ACP 进程。单独查询模型时另起临时进程，退出后再清理会话。"""
from __future__ import annotations

import base64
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

from . import handoff, tool_prefs
from .providers import (_LABELS, _RpcAdapter, _RpcError, _guess_tokens, _report, _servers, _tier_rows, _tokens,
                        command_rows, normalize_mode, task_list)

_MISSING = "没装 Antigravity 命令行版 agy"
_LOGIN = "Antigravity 命令行还没登录：在终端运行 agy login"
_MODEL_TTL = 24 * 60 * 60
_MODEL_VERSION = 3  # 旧清单缺少模型和思考等级的对应关系，不能等一天再刷新。
_log = logging.getLogger(__name__)
_cleanup_lock = threading.Lock()
_AGY_MODES = {"ask": "default", "edits": "accept-edits", "auto": "auto", "plan": "plan", "full": "default"}


def _select(session, key):
    return next((c for c in session.get("configOptions") or []
                 if isinstance(c, dict) and c.get("id") == key and c.get("type") == "select"), {})


def _choices(option):
    for group in option.get("options") or []:
        if isinstance(group, dict):
            for choice in group.get("options", [group]):
                if isinstance(choice, dict) and isinstance(choice.get("value"), str) and choice["value"]:
                    yield choice


def _levels(session):
    return list(dict.fromkeys(c["value"] for c in _choices(_select(session, "thought_level"))))


def _variants(row, config, models):
    """把同一份 ACP 清单里的旧模型选项和当前模型的 thought_level 对上。"""
    thought = _select(config, "thought_level")
    names = {f"{row['label']} ({c.get('name') or c['value']})".casefold(): c["value"]
             for c in _choices(thought)}
    variants = {}
    for option in models.get("availableModels") or []:
        if isinstance(option, dict) and option.get("modelId"):
            level = names.get(str(option.get("name")).casefold())
            if level:
                variants[option["modelId"]] = level
    # 两套选择器同时返回当前值时，以编号对应关系为准，无需解析显示名。
    current = (config.get("models") or {}).get("currentModelId")
    if (current and current != row["id"] and _select(config, "model").get("currentValue") == row["id"]
            and thought.get("currentValue") in row["efforts"]):
        variants[current] = thought["currentValue"]
    return variants


def resolve_agy_model(rows, model, effort):
    """清单为空时无法判断是否下架。新编号（包括碰巧以 -low 结尾的）始终优先。"""
    if not rows or not model or any(m["id"] == model for m in rows):
        return model, effort
    for m in rows:
        if model in m.get("variants", {}):
            return m["id"], m["variants"][model]
    # ACP 未提供旧选项时才尝试拼回旧编号，且必须完整匹配工具通告的一对值。
    for m in rows:
        for level in m.get("efforts", []):
            if model == f"{m['id']}-{level}":
                return m["id"], level
    return "", ""


def _session_modes(session):
    modes = (session.get("modes") or {}).get("availableModes")
    if isinstance(modes, list):
        return {m["id"] for m in modes if isinstance(m, dict) and isinstance(m.get("id"), str)}
    return None


def _mode_unavailable(mode):
    return f"本次 agy 会话不支持 {mode}，退回每次都问。"


def _write_json(path, data):
    """在同一目录写完再替换，避免读到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _command() -> list[str]:
    override = os.environ.get("SB_AGY_EXE", "").strip()
    if override:
        if Path(override).is_file():
            return [override]
        # Windows 路径里的反斜杠要原样保留。带空格的参数可以分别加引号。
        if os.name == "nt":
            return [s[1:-1] if s.startswith(('"', "'")) else s for s in shlex.split(override, posix=False)]
        return shlex.split(override)
    custom = tool_prefs.exe("antigravity")   # 工具接入页里指定的程序位置
    if custom:
        return [custom]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        exe = Path(local) / "agy" / "bin" / "agy.exe"
        if exe.is_file():
            return [str(exe)]
    found = shutil.which("agy")
    return [found] if found else []


def _prompt(text, history, tools, attachments):
    context = handoff.as_text(history, tools) if history else ""
    blocks = [{"type": "text", "text": f"{context}\n\n[用户这一次的消息]\n{text}" if context else text}]
    for a in attachments:
        path = Path(a["path"]).resolve()
        if a["kind"] == "image":
            blocks.append({"type": "image", "mimeType": a["mime"],
                           "data": base64.b64encode(path.read_bytes()).decode("ascii")})
        else:
            blocks.append({"type": "resource_link", "uri": path.as_uri(), "name": a["name"]})
    return blocks


def _tool_info(call):
    raw = call.get("rawInput") or {}
    if not isinstance(raw, dict):
        raw = {"command": raw} if isinstance(raw, str) else {}
    command = next((raw[k] for k in ("CommandLine", "command_line", "commandLine", "command", "cmd")
                    if raw.get(k)), "")
    if isinstance(command, list):
        command = " ".join(map(str, command))
    diffs = [b for b in call.get("content") or [] if b.get("type") == "diff"]
    paths = [p.get("path") for p in [*(call.get("locations") or []), *diffs]]
    paths.extend(raw.get(k) for k in ("TargetFile", "target_file", "AbsolutePath", "absolute_path",
                                      "Path", "path", "file_path", "filePath"))
    paths = list(dict.fromkeys(p for p in paths if isinstance(p, str) and p))
    edit = call.get("kind") in ("edit", "delete", "move") or bool(diffs)
    return edit, paths, str(command)


def _output(call):
    parts = []
    for block in call.get("content") or []:
        inner = block.get("content") or block
        if inner.get("type") == "text":
            parts.append(inner.get("text") or "")
    if parts:
        return "\n".join(parts)[-20_000:]
    raw = call.get("rawOutput")
    if isinstance(raw, dict):
        raw = raw.get("output") or raw.get("text") or "\n".join(
            str(raw[k]) for k in ("stdout", "stderr") if raw.get(k))
    return raw[-20_000:] if isinstance(raw, str) else ""


def _acp_servers(mcp):
    result = []
    for name, server in _servers(mcp).items():
        if server["type"] == "stdio":
            result.append({"name": name, "command": server["command"], "args": server["args"],
                           "env": [{"name": k, "value": v} for k, v in server.get("env", {}).items()]})
        else:
            result.append({"name": name, "type": "http", "url": server["url"],
                           "headers": [{"name": k, "value": v} for k, v in server["headers"].items()]})
    return result


def _launch(call):
    """agy 可能只在权限请求中给出角色。批量调用按启动工具编号归组。"""
    meta = call.get("_meta") or {}
    if (not isinstance(meta, dict) or not call.get("toolCallId")
            or meta.get("is_mcp_tool_call") or call.get("kind") not in (None, "other")):
        return None
    raw = call.get("rawInput")
    raw = raw if isinstance(raw, dict) else {}
    title = call.get("title") or ""
    agy = meta.get("antigravity")
    swarm = agy.get("swarm") if isinstance(agy, dict) else None
    swarm = swarm if isinstance(swarm, dict) else {}
    if re.fullmatch(r"Run(?:ning)? (?:start|invoke)_subagent\??", title):
        group = raw["Subagents"] if isinstance(raw.get("Subagents"), list) else [raw]
        name = "、".join(r["Role"] for r in group if isinstance(r, dict) and isinstance(r.get("Role"), str))
    elif ((swarm.get("tool") == "swarm" or re.fullmatch(r"Run(?:ning)? swarm\??", title))
          and str(swarm.get("action") or raw.get("action")).lower() == "add"):
        name = raw.get("name") or raw.get("role")
    else:
        return None
    return {"id": call["toolCallId"], "name": name if isinstance(name, str) and name else "Antigravity"}


class _Turn:
    # 同一套 ACP 记账也给 DeepSeek Harness 用：它的工具名、子代理和称呼不一样，由子类换掉这三样。
    tool_info = staticmethod(_tool_info)
    launch = staticmethod(_launch)
    label = "Antigravity"

    def __init__(self, rpc, sid, thread_id, sink, tier):
        self.rpc, self.sid, self.thread_id, self.sink = rpc, sid, thread_id, sink
        self.tier = tier
        cancelled = getattr(sink, "cancelled", None)
        self.cancelled = cancelled if isinstance(cancelled, threading.Event) else threading.Event()
        self.cancel_lock = threading.Lock()
        self.cancel_sent = False
        self.tools = {}
        self.segment = 0
        self.text = []
        self.compacted = False
        self.flowed = 0.0      # 这一轮流过来的（ACP 不报输出 token，按字估）
        self.steers = []       # 插进这一轮的消息，各自在 agy 那边回完时置位
        self.closing = False   # 这一轮已收尾：再插话就照常排队

    def cancel(self):
        with self.cancel_lock:
            self.cancelled.set()
            if not self.cancel_sent:
                self.rpc.notify("session/cancel", {"sessionId": self.sid})
                self.cancel_sent = True

    def finish_text(self, status="done"):
        if self.text:
            self.sink.item(f"text-{self.segment}", "assistant", "".join(self.text), None, status)
            self.segment += 1
            self.text.clear()

    def update(self, update):
        event = update.get("sessionUpdate")
        if event == "usage_update":
            self.sink.usage = _tokens(used=update.get("used"), window=update.get("size"))
        elif event == "compaction_update" and update.get("status") == "completed":
            self.compacted = True
        elif event == "plan":       # ACP 的任务清单：每次都是整张（Antigravity、DeepSeek Harness）
            task_list(self.sink, "plan", [{"text": e.get("content"), "status": {"completed": "completed", "in_progress": "running"}.get(e.get("status"), "pending")}
                                          for e in update.get("entries") or [] if isinstance(e, dict)])
        elif event == "agent_thought_chunk":      # 在想：不显示，但算进「这一轮收到了多少」
            self.flowed += _guess_tokens((update.get("content") or {}).get("text") or "")
            _report(self.sink, self.flowed)
        elif event == "agent_message_chunk":
            block = update.get("content") or {}
            if block.get("text"):
                self.flowed += _guess_tokens(block["text"])
                _report(self.sink, self.flowed)
            if block.get("type") == "text" and block.get("text"):
                self.text.append(block["text"])
                self.sink.text_delta(f"text-{self.segment}", block["text"])
        elif event in ("tool_call", "tool_call_update"):
            self.finish_text()
            key = update["toolCallId"]
            # 后续消息可能只有状态，没有工具名、路径或命令。
            call = self.tools.setdefault(key, {})
            call.update({k: v for k, v in update.items() if v is not None})
            steps = (call.get("rawInput") or {}).get("steps") if isinstance(call.get("rawInput"), dict) else None
            if str(call.get("title") or "").endswith("update_steps") and isinstance(steps, list):
                # Antigravity 的任务清单是一个工具（update_steps，每次带整张步骤表；2026-12-22 实测），
                # 以前在对话里只显示成一行空的「Run update_steps」。画成清单卡片，不再当成命令
                task_list(self.sink, "plan", [{"text": x.get("title"), "status": {"done": "completed", "completed": "completed",
                                                                                   "in_progress": "running"}.get(x.get("status"), "pending")}
                                              for x in steps if isinstance(x, dict)])
                return
            edit, paths, command = self.tool_info(call)
            if edit:
                call["kind"] = "edit"
                paths = list(dict.fromkeys(call.get("paths", []) + paths))
                call["paths"] = paths
            status = {"completed": "done", "failed": "error"}.get(call.get("status"), "running")
            title = call.get("title") or "工具调用"
            if edit:
                kind = "file_change"
                text = "改动文件：" + "、".join(paths) if paths else title
                data = {"paths": paths}
            else:
                kind = "command"
                text = (command or title) if call.get("kind") == "execute" else title
                data = {"command": text}
            # 只留要展示的尾巴，别把整份文件差异和长输出一直攒到本轮结束。
            if "content" in update or "rawOutput" in update:
                call["output"] = _output(call) or call.get("output", "")
                call.pop("content", None)
                call.pop("rawOutput", None)
            data["output"] = call.get("output", "")
            if status == "error" and (call.get("_meta") or {}).get("is_mcp_tool_call"):
                data["output"] = "MCP 服务调用失败"
            agent = call.get("subagent") or self.launch(call)
            if agent:
                call["subagent"] = data["subagent"] = agent
            self.sink.item("tool-" + key, kind, text, data, status)

    def permission(self, rid, params):
        info = params.get("toolCall") or {}
        call = {**self.tools.get(info.get("toolCallId"), {}), **{k: v for k, v in info.items() if v is not None}}
        edit, paths, command = self.tool_info(call)
        paths = paths or call.get("paths", [])
        title = call.get("title") or f"{self.label} 要调用工具"
        req = {"tool": "改文件" if edit else ("命令" if command else "工具"), "title": title,
               "detail": command or "、".join(paths) or title, "reason": ""}
        agent = self.launch(call) or call.get("subagent")
        if agent:
            self.tools.setdefault(call["toolCallId"], {})["subagent"] = agent
            req["data"] = {"subagent": agent}
        if self.cancelled.is_set():
            decision = "cancel"
        elif self.tier == "full":
            # 只替本轮选「允许一次」，即使没有该选项也绝不保存长期授权。
            decision = "accept"
        else:
            decision = self.sink.approval(req)
        choices = {opt["kind"]: opt["optionId"] for opt in params.get("options") or []}
        option = None
        if decision == "accept":
            option = choices.get("allow_once")
        elif decision == "acceptForSession":
            option = choices.get("allow_always", choices.get("allow_once"))
        elif decision == "decline":
            option = choices.get("reject_once")
        # 缺少对应选项时也不能选一个权限更大的。
        if option is None or self.cancelled.is_set():
            self.cancelled.set()
            self.rpc.respond(rid, {"outcome": {"outcome": "cancelled"}})
            self.cancel()
        else:
            self.rpc.respond(rid, {"outcome": {"outcome": "selected", "optionId": option}})


class AntigravityAdapter(_RpcAdapter):
    session_effort = True
    name = "antigravity"
    MODES = [("default", "按 Antigravity 的默认设置"), *_LABELS.items()]

    def __init__(self, state=None):
        super().__init__()
        self.state = Path(state) if state else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SyncBridge"
        self._lock = threading.RLock()
        self._models_lock = threading.Lock()
        self._turns = {}
        self._cmd = None
        self._model_file = self.state / "agy-models.json"
        self._pending_file = self.state / "agy-pending-clean.json"
        self._available_until = 0
        self._available_cmd = None
        self.commands_version = 0
        self._commands = []
        self._session_commands = {}
        self._available_modes = set(_AGY_MODES.values())

    def tiers(self):
        unsupported = {tier: _mode_unavailable(mode) for tier, mode in _AGY_MODES.items()
                       if mode not in self._available_modes}
        return _tier_rows({"auto": "由 agy 审查，具体取决于账号和会话。",
                           "full": "仅对 ACP 权限请求允许一次，工具自身仍可能弹出确认。"},
                          unsupported)

    def commands(self):
        return self._commands

    def supports_compact(self, native_id):
        # 菜单可展示最近一份清单，执行时只认当前会话的通告。
        return "compact" in self._session_commands.get(native_id, ())

    def available(self):
        with self._lock:
            cmd = _command()
            if time.monotonic() >= self._available_until or cmd != self._available_cmd:
                self._available_cmd = cmd   # 工具接入页里改了程序位置就马上重查，不等缓存过期
                self._available = (False, _MISSING)
                if cmd:
                    try:
                        r = subprocess.run([*cmd, "login", "--status"], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
                        self._available = (True, "") if r.returncode == 0 else (False, _LOGIN)
                    except FileNotFoundError:
                        pass
                    except (OSError, subprocess.TimeoutExpired) as e:
                        self._available = (False, f"检查 agy 登录状态失败：{e}")
                self._available_until = time.monotonic() + 60
            return self._available

    def _start_acp(self, cmd):
        rpc = self._open_rpc([*cmd, "acp", "--disable-telemetry"], "Antigravity")
        rpc.on_notify = lambda method, p: self._notify(rpc, method, p)
        rpc.on_request = lambda rid, method, p: self._request(rpc, rid, method, p)
        try:
            init = rpc.call("initialize", {"protocolVersion": 1, "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
            if init.get("protocolVersion") != 1:
                raise RuntimeError("agy 没有返回支持的 ACP 版本")
            caps = init.get("agentCapabilities") or {}
            return rpc, (caps.get("sessionCapabilities") or {}).get("resume") not in (None, False)
        except Exception:
            rpc.close()
            raise

    def _connect(self):
        with self._lock:
            cmd = _command()
            if self._rpc and self._rpc.alive():
                if cmd == self._cmd or self._turns:
                    return self._rpc
                self._rpc.close()   # 工具接入页里改了程序位置：空下来时换成新的那份
                self._rpc = None
            if not cmd:
                raise RuntimeError(_MISSING)
            self._clean_probes(cmd)
            rpc, self._resume = self._start_acp(cmd)
            self._session_commands.clear()
            self._rpc = rpc
            self._cmd = cmd
            return rpc

    def _cached_models(self):
        try:
            cache = json.loads(self._model_file.read_text(encoding="utf-8"))
            if not isinstance(cache, dict) or cache.get("version") != _MODEL_VERSION:
                return None
            if not 0 <= time.time() - cache["fetched_at"] < _MODEL_TTL:
                return None
            rows = cache["models"]
            if isinstance(rows, list) and rows and all(
                isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
                and isinstance(m.get("label"), str) and isinstance(m.get("default"), bool)
                and isinstance(m.get("efforts", []), list) and isinstance(m.get("variants", {}), dict)
                and all(v in m.get("efforts", []) for v in m.get("variants", {}).values()) for m in rows
            ):
                return rows
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass  # 缓存丢了或写坏了都重新取。
        return None

    def _remember_models(self, session, probe=None):
        """只记新会话的默认模型。续接时的当前模型可能是用户上次手选的。"""
        models = session.get("models") or {}
        picker = _select(session, "model")
        active = picker.get("currentValue") or models.get("currentModelId")
        choices = list(_choices(picker))
        rows = [{"id": c["value"], "label": c.get("name") or c["value"], "default": c["value"] == active}
                for c in choices] or [
            {"id": m["modelId"], "label": m["name"], "default": m["modelId"] == active}
            for m in models.get("availableModels") or [] if isinstance(m, dict) and m.get("modelId") and m.get("name")]
        if not rows:
            return []
        # thought_level 只描述当前模型。仅在临时会话切换模型取清单，不改用户会话。
        old = {m["id"]: m for m in self._cached_models() or []}
        current = _levels(session)
        deadline = time.monotonic() + 5
        for row in rows:
            previous = old.get(row["id"], {})
            config = session if row["default"] else None
            if probe and not row["default"] and (choices or current) and time.monotonic() < deadline:
                try:
                    params = {"sessionId": session["sessionId"], "configId": "model", "value": row["id"]}
                    config = probe.call("session/set_config_option", params, timeout=max(.1, deadline - time.monotonic()))
                except (RuntimeError, OSError):
                    pass  # 某个模型不可选时仍可用其他模型。
            levels = _levels(config) if config else previous.get("efforts")
            if levels:
                row["efforts"] = levels
                variants = {k: v for k, v in previous.get("variants", {}).items() if v in levels}
                if config:
                    variants.update(_variants(row, config, models))
                if variants:
                    row["variants"] = variants
        if not probe and choices and not old:
            return rows  # 真实会话没探测其他模型，别用不完整的清单占住缓存。
        cache = {"version": _MODEL_VERSION, "fetched_at": time.time(), "models": rows}
        try:
            _write_json(self._model_file, cache)
        except OSError as e:
            _log.warning("保存 agy 模型清单失败：%s", e)
        return rows

    @staticmethod
    def _remove_probe(cmd, sid):
        # clean 不带编号会波及其他对话。只传一个明确的编号，拒绝空值和命令行选项。
        if not isinstance(sid, str) or not re.fullmatch(r"\w[\w-]*", sid):
            _log.warning("agy 临时会话编号无效，跳过清理")
            return False
        try:
            subprocess.run([*cmd, "conversations", "clean", "--yes", sid], check=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
            return True
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            detail = (getattr(e, "stderr", None) or b"").decode("utf-8", "replace").strip()
            _log.warning("清理 agy 临时会话 %s 失败：%s", sid, detail[-500:] or e)
            return False

    def _clean_probes(self, cmd, new_id=None):
        """只处理上次没删掉的编号和本次查询模型开的临时会话，不扫描用户历史。"""
        with _cleanup_lock:
            try:
                pending = json.loads(self._pending_file.read_text(encoding="utf-8"))
                if not isinstance(pending, list):
                    raise ValueError("待删文件里应当是一组会话编号")
            except FileNotFoundError:
                pending = []
            except (OSError, ValueError) as e:
                _log.warning("读取 agy 待删清单失败：%s", e)
                pending = []
            ids = dict.fromkeys(s for s in pending if isinstance(s, str))
            if isinstance(new_id, str):
                ids[new_id] = None
            failed = [sid for sid in ids if not self._remove_probe(cmd, sid)]
            if failed != pending:
                try:
                    _write_json(self._pending_file, failed)
                except OSError as e:
                    _log.warning("保存 agy 待删清单失败：%s", e)

    def models(self):
        with self._models_lock:
            cached = self._cached_models()
            cmd = _command()
            if cached:
                if cmd:
                    self._clean_probes(cmd)
                return cached
            if not cmd:
                raise RuntimeError(_MISSING)
            self.state.mkdir(parents=True, exist_ok=True)
            rpc, _ = self._start_acp(cmd)
            sid = None
            try:
                session = rpc.call("session/new", {"cwd": str(self.state.resolve()), "mcpServers": []})
                sid = session.get("sessionId")
                self._available_modes = _session_modes(session) or self._available_modes
                return self._remember_models(session, rpc)
            finally:
                try:
                    if sid:
                        rpc.call("session/close", {"sessionId": sid})
                except (RuntimeError, OSError, ValueError) as e:
                    _log.warning("关闭 agy 临时会话 %s 失败：%s", sid, e)
                finally:
                    # Windows 下仅关闭会话还占着数据库。_Rpc.close() 会等子进程退出。
                    rpc.close()
                self._clean_probes(cmd, sid)

    def _notify(self, rpc, method, p):
        sid = p.get("sessionId")
        update = p.get("update") or {}
        # new / load 返回前就可能通告命令，这时还没有 _Turn。
        if method == "session/update" and update.get("sessionUpdate") == "available_commands_update":
            if sid and rpc is self._rpc:
                self._commands = command_rows(update.get("availableCommands"))
                self._session_commands[sid] = {c["name"].lower() for c in self._commands}
                self.commands_version += 1
            return
        turn = self._turns.get(sid)
        if method == "session/update" and turn and turn.rpc is rpc:
            turn.update(p["update"])

    def _request(self, rpc, rid, method, p):
        if method != "session/request_permission":
            rpc.respond(rid, error={"code": -32601, "message": f"对话台不支持 {method}"})
            return
        turn = self._turns.get(p.get("sessionId"))
        if not turn or turn.rpc is not rpc:
            rpc.respond(rid, {"outcome": {"outcome": "cancelled"}})
            return
        turn.permission(rid, p)

    def _resume_session(self, rpc, params):
        # 真实 agy 对读不出的会话，resume 回「Failed to read session …; retry, or load it with session/load」，
        # load 才回 -32002「Session not found」。所以 resume 不成就照提示再 load 一次。
        if self._resume:
            try:
                return rpc.call("session/resume", params)
            except _RpcError:
                pass
        return rpc.call("session/load", params)

    @staticmethod
    def _set_model(rpc, sid, model, use_config):
        # 续接时可能没带回配置清单。只有方法不存在才换另一种写法，模型本身报错就告诉用户。
        legacy = ("session/set_model", {"sessionId": sid, "modelId": model})
        config = ("session/set_config_option", {"sessionId": sid, "configId": "model", "value": model})
        first, fallback = (config, legacy) if use_config else (legacy, config)
        try:
            return rpc.call(*first)
        except _RpcError as e:
            if e.code != -32601:
                raise
            return rpc.call(*fallback)

    def _turn_model(self, session, model, effort, resumed):
        picker = _select(session, "model")
        live = {c["value"] for c in _choices(picker)}
        rows = None
        # 续接可能只带旧 models，甚至只返回空对象。此时用新会话的清单判断接口。
        if not picker and resumed:
            rows = self._cached_models() or self.models()
            if any(m.get("efforts") for m in rows):
                return (*resolve_agy_model(rows, model, effort), True)
        if not live:
            live = {m["modelId"] for m in (session.get("models") or {}).get("availableModels") or []
                    if isinstance(m, dict) and m.get("modelId")}
        if model in live:
            return model, effort, bool(picker)
        if rows is None:
            rows = self._cached_models() or self.models()
        if live:
            # 本轮清单比磁盘缓存新，已下架的编号不能再发给工具。
            rows = [m for m in rows if m["id"] in live]
            if not rows:
                return "", "", bool(picker)
        return (*resolve_agy_model(rows, model, effort), bool(picker))

    def _set_mode(self, rpc, sid, session, mode, sink):
        tier = normalize_mode(self.name, mode)
        native = _AGY_MODES.get(tier, "default")
        # 菜单可参考最近一次通告，实际授权只看当前会话。续接可能省略清单。
        available = _session_modes(session)
        if available is not None:
            self._available_modes = available
        if native == "default" or available is None or native in available:
            try:
                rpc.call("session/set_mode", {"sessionId": sid, "modeId": native})
                return tier
            except _RpcError as e:
                if e.code != -32602 or native == "default":
                    raise
                self._available_modes = self._available_modes - {native}
        # 显式重设，避免上一轮的 auto 或 accept-edits 残留。重设失败则不发送提示。
        rpc.call("session/set_mode", {"sessionId": sid, "modeId": "default"})
        sink.item("permission-mode", "notice", _mode_unavailable(native))
        return "ask"

    def run_turn(self, *, thread_id, cwd, native_id, model, mode, history, tools_used, user_text, sink,
                 mcp=None, attachments=None, compact=False, effort=""):
        # 附件读不出来或用户已经停下时，不要先开一个空对话。
        blocks = _prompt(user_text, history, tools_used, attachments or [])
        rpc = self._connect()
        servers = _acp_servers(mcp)
        if mcp and mcp.get("hidden_skills"):
            sink.item("agy-skills", "notice", "Antigravity 的 ACP 暂不支持按会话隐藏技能")
        params = {"cwd": str(Path(cwd).resolve()), "mcpServers": servers}
        if attachments:
            params["additionalDirectories"] = sorted({str(Path(a["path"]).resolve().parent) for a in attachments})
        resumed = bool(native_id)
        if resumed:
            try:
                session = self._resume_session(rpc, {**params, "sessionId": native_id}) or {}
            except _RpcError as e:
                if e.code == -32002 or "session not found" in str(e).lower():
                    return {"native_id": "", "error": "resume_failed"}   # 原会话真没了：新开并交接全部历史
                raise   # 登录过期、网络等别的错：照实告诉用户，不另开会话
        else:
            cancelled = getattr(sink, "cancelled", None)
            if isinstance(cancelled, threading.Event) and cancelled.is_set():
                return {"native_id": "", "error": None}
            session = rpc.call("session/new", params)
            native_id = session["sessionId"]
            self._remember_models(session)
        config = session
        # 旧排队消息、外部调用和子任务都可能直接开跑，没经过页面读取。
        if model:
            requested = model
            model, effort, use_config = self._turn_model(session, model, effort, resumed)
            if model != requested:
                sink.remap_model(model, effort)
        if model:
            changed = self._set_model(rpc, native_id, model, use_config) or {}
            current = _select(session, "model").get("currentValue") or (session.get("models") or {}).get("currentModelId")
            if "configOptions" in changed or current != model:
                config = changed
        if effort:
            if effort not in _levels(config):
                sink.reset_effort(effort)
            else:
                try:
                    rpc.call("session/set_config_option", {"sessionId": native_id, "configId": "thought_level",
                                                          "value": effort})
                except _RpcError as exc:
                    if exc.code not in (-32601, -32602):
                        raise
                    sink.reset_effort(effort)
        tier = self._set_mode(rpc, native_id, session, mode, sink)
        if compact and not self.supports_compact(native_id):
            return {"error": "这个工具不支持压缩"}
        # load 会在返回前重放历史。准备好发新消息时再开始记账。
        turn = _Turn(rpc, native_id, thread_id, sink, tier)
        self._turns[native_id] = turn
        try:
            if turn.cancelled.is_set():
                return {"native_id": "", "error": None}
            result = rpc.call("session/prompt", {"sessionId": native_id, "prompt": blocks}, timeout=None)
            with self._lock:
                turn.closing = True
            # 插话刚好赶上这一轮结束时，agy 会接着再跑一轮；等插进来的都回完，它们的回答才有人接
            for done in list(turn.steers):
                while not done.wait(0.5) and not turn.cancelled.is_set():
                    pass
            usage = result.get("usage")
            if isinstance(usage, dict):
                sink.usage.update(_tokens(input=usage.get("inputTokens"), output=usage.get("outputTokens"),
                                          cached=usage.get("cachedReadTokens"), written=usage.get("cachedWriteTokens")))
            reason = result.get("stopReason")
            if reason == "cancelled":
                turn.cancelled.set()
            error = None
            if not reason or reason == "error":
                error = str(result.get("error") or "Antigravity 没有正常结束这一轮")
            if compact and not error:
                if turn.compacted and reason == "end_turn":
                    return {"notice": "Antigravity 已压缩上下文（compaction_update）"}
                return {"notice": "已发送 /compact，未收到 Antigravity 压缩完成的确认"}
            return {"native_id": native_id, "error": error}
        finally:
            self._turns.pop(native_id, None)
            turn.finish_text("interrupted" if turn.cancelled.is_set() else "done")

    def interrupt(self, thread_id):
        for turn in list(self._turns.values()):
            if turn.thread_id == thread_id:
                turn.cancel()
                return True
        return False

    def steer(self, thread_id, text, attachments=None):
        """一轮进行中再发一条 session/prompt：agy 会把它并进当前这一轮。
        2026-12-20 实测：数数时插一句，它数完接着回了插话的内容，两条请求同一时刻结束。"""
        with self._lock:
            turn = next((t for t in self._turns.values() if t.thread_id == thread_id), None)
            if turn is None or turn.closing or turn.cancelled.is_set():
                return False
            blocks = _prompt(text, None, [], attachments or [])
            done = threading.Event()
            turn.steers.append(done)

        def send():
            try:
                turn.rpc.call("session/prompt", {"sessionId": turn.sid, "prompt": blocks}, timeout=None)
            except Exception:
                pass   # 出错由这一轮自己的结果报告；这里只负责让收尾别一直等
            finally:
                done.set()
        threading.Thread(target=send, daemon=True).start()
        return True
