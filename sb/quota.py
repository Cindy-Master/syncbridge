"""订阅额度。各家返回 windows，取不到时附 reason。时间均为 Unix 秒。"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .context import codex_exe
from .paths import Env

_TIMEOUT = 20
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CACHE = {}
_LOCK = threading.Lock()
_EVENT_LOCK = threading.Lock()


def _obj(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    return type(value) in (int, float) and -1e18 < value < 1e18


def _failure(reason):
    return {"windows": [], "reason": reason}


def _reset(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            value = dt.timestamp() if dt.tzinfo else None
        except (ValueError, OverflowError, OSError):
            return None
    return int(value) if _number(value) and 0 < value < 253402300800 else None


def _row(provider, window, used, reset, plan=None):
    row = dict(provider=provider, window=window, used_percent=round(min(100, max(0, used)), 2),
               resets_at=_reset(reset))
    if isinstance(plan, str) and plan:
        row["plan"] = plan
    return row


def _codex_windows(result):
    main = _obj(result.get("rateLimitsByLimitId")).get("codex")
    snapshot = _obj(main if main is not None else result.get("rateLimits"))
    if snapshot.get("limitId") not in (None, "", "codex"):
        return []
    plan = snapshot.get("planType")
    rows = []
    for key in ("primary", "secondary"):
        item = _obj(snapshot.get(key))
        if not _number(item.get("usedPercent")):
            continue
        mins = item.get("windowDurationMins")
        if not _number(mins) or mins <= 0:
            mins = 10080 if key == "secondary" else (43200 if plan in ("free", "go") else 300)
        if mins >= 43200:
            label = "每月"
        elif mins == 10080:
            label = "每周"
        else:
            label = f"{mins // 60:g} 小时" if mins % 60 == 0 else f"{mins:g} 分钟"
        rows.append(_row("codex", label, item["usedPercent"], item.get("resetsAt"), plan))
    personal = _obj(snapshot.get("individualLimit"))
    if personal.get("limit") != "unlimited" and _number(personal.get("remainingPercent")):
        rows.append(_row("codex", "每月个人额度", 100 - personal["remainingPercent"],
                         personal.get("resetsAt"), plan))
    return rows


def _codex_read(proc):
    def send(message):
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()

    def request(seq, method, params):
        send(dict(id=seq, method=method, params=params))
        for line in proc.stdout:
            reply = _obj(json.loads(line))
            if reply.get("id") != seq or "method" in reply:
                continue
            if "error" in reply:
                code = _obj(reply["error"]).get("code")
                detail = f" {code}" if type(code) is int else ""
                raise RuntimeError(f"Codex {method} 失败（JSON-RPC{detail}）")
            if isinstance(reply.get("result"), dict):
                return reply["result"]
            raise ValueError
        raise RuntimeError("Codex 在返回额度前退出")

    request(1, "initialize", {"clientInfo": {"name": "syncbridge-desk", "version": "1"},
                              "capabilities": {"experimentalApi": True}})
    send({"method": "initialized"})
    return request(2, "account/rateLimits/read", None)


def codex_quota():
    # 查找商店版也可能阻塞。查找线程不启动 app-server，超时后不会再发请求。
    deadline = time.monotonic() + _TIMEOUT
    found = queue.Queue()

    def locate():
        try:
            found.put(codex_exe())
        except OSError:
            found.put(None)

    threading.Thread(target=locate, daemon=True).start()
    try:
        exe = found.get(timeout=_TIMEOUT)
    except queue.Empty:
        return _failure("查找 Codex 超时")
    if not exe:
        return _failure("找不到 Codex")
    try:
        proc = subprocess.Popen([exe, "app-server", "--listen", "stdio://"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=_FLAGS)
    except OSError:
        return _failure("无法启动 Codex app-server")
    expired = threading.Event()

    def interrupt():
        expired.set()
        proc.kill()

    with proc:
        timer = threading.Timer(max(0, deadline - time.monotonic()), interrupt)
        timer.start()
        try:
            result = _codex_read(proc)
        except RuntimeError as exc:
            return _failure("Codex 额度查询超时" if expired.is_set() else str(exc))
        except (ValueError, OSError, RecursionError):
            return _failure("Codex 额度查询超时" if expired.is_set() else "Codex 额度响应异常")
        finally:
            timer.cancel()
            timer.join()
            if proc.poll() is None:
                proc.kill()
    rows = _codex_windows(result)
    return {"windows": rows} if rows else _failure("Codex 没有返回订阅额度")


_AGY_WINDOWS = {"5h": "5 小时", "weekly": "每周"}
_AGY_UPDATE = "请将 Antigravity 更新到 1.5.22 或更高版本"
_AGY_UNSAFE = "agy 可能新建了空对话，已停止此版本的额度查询"


def _agy_json(data):
    if data.get("status", "SUCCESS") != "SUCCESS":
        return []
    if "command" in data:
        command = _obj(data["command"])
        if command.get("name") != "usage":
            return []
        data = _obj(command.get("data"))
    rows = []
    groups = data.get("groups")
    for group in groups if isinstance(groups, list) else []:
        name = _obj(group).get("name")
        buckets = _obj(group).get("buckets")
        for bucket in buckets if isinstance(buckets, list) else []:
            fraction = _obj(bucket).get("remaining_fraction")
            if not _number(fraction):
                continue
            key = bucket.get("window")
            label = _AGY_WINDOWS.get(key) if isinstance(key, str) else None
            label = label or bucket.get("name") or key
            if not isinstance(label, str) or not label.strip():
                continue
            if isinstance(name, str) and name.strip():
                label = f"{name.strip()} · {label}"
            rows.append(_row("antigravity", label, (1 - fraction) * 100, bucket.get("reset_time")))
    return rows


def _agy_text(text):
    rows = []
    group = ""
    for line in re.sub(r"\x1b\[[0-9;]*m", "", text).splitlines():
        period = re.search(r"\b(weekly|(?:5|five)[ -]?h(?:ours?)?)\b|每周|5\s*小时", line, re.I)
        if not period:
            if re.fullmatch(r"\s*(?:Gemini|Claude|GPT)[\w /&-]*:?\s*", line, re.I):
                group = line.strip().rstrip(":")
            continue
        percent = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", line)
        if not percent:
            continue
        used = float(percent[1])
        if re.search(r"\b(remaining|left|available)\b|剩余", line, re.I):
            used = 100 - used
        elif not re.search(r"\bused\b|已用", line, re.I):
            continue
        label = "每周" if period[0].lower() in ("weekly", "每周") else "5 小时"
        prefix = line[:period.start()].strip(" :-·|")
        model = prefix if re.match(r"Gemini|Claude|GPT", prefix, re.I) else group
        if model:
            label = f"{model} · {label}"
        stamp = re.search(r"\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)", line)
        rows.append(_row("antigravity", label, used, stamp[0] if stamp else None))
    return rows


def parse_agy_usage(text):
    try:
        data = _obj(json.loads(text))
    except (ValueError, RecursionError):
        rows = _agy_text(text)
    else:
        if data.get("conversation_id"):
            return _failure(_AGY_UNSAFE)
        rows = _agy_json(data)
    if rows:
        return {"windows": rows}
    return {**_failure("没认出格式"), "raw": text[:500]}


def _agy_run(exe, deadline, *args):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("agy", _TIMEOUT)
    p = subprocess.run([exe, *args], stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=remaining, creationflags=_FLAGS)
    if p.returncode:
        if b"please sign in" in p.stderr.lower():
            raise RuntimeError("请先登录 Antigravity")
        raise RuntimeError(f"agy {args[0]} 失败（退出码 {p.returncode}）")
    output = p.stderr if args == ("--version",) and not p.stdout.strip() else p.stdout
    return output.decode("utf-8-sig", "replace")


def _untitled(exe, deadline):
    listing = _agy_run(exe, deadline, "conversations", "list", "--limit", "0")
    if not re.search(r"(?im)^\s*ID\b.*\bTITLE\b|(?:no|0) conversations\b", listing):
        raise RuntimeError("无法识别 agy 对话列表，暂停额度查询")
    ids = set()
    for line in listing.splitlines():
        if "(untitled)" in line:
            match = re.search(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?\b",
                              line, re.I)
            if not match:
                raise RuntimeError("无法核对 agy 空对话编号")
            ids.add(match[0].lower())
    return ids


def _antigravity(state):
    local = os.environ.get("LOCALAPPDATA")
    if not local or not Path(local).is_absolute():
        return _failure("找不到本机 agy.exe")
    exe = Path(local) / "agy" / "bin" / "agy.exe"
    deadline = time.monotonic() + _TIMEOUT
    try:
        version = re.search(r"(?<!\d)(\d{1,6})\.(\d{1,6})\.(\d{1,6})\b", _agy_run(exe, deadline, "--version"))
        if not version:
            return _failure("无法确认 agy 版本，需 1.5.22 或更高版本")
        if tuple(map(int, version.groups())) < (1, 5, 22):
            return _failure(_AGY_UPDATE)
        # 未能完成事后核对也保留标记，防止下次刷新重复制造会话。
        guard = state / "agy-quota-check"
        if guard.exists() and guard.read_bytes() == version[0].encode():
            return _failure(_AGY_UNSAFE)
        before = _untitled(exe, deadline)
        guard.write_text(version[0], "utf-8")
        try:
            result = parse_agy_usage(_agy_run(exe, deadline - 2, "usage", "--json"))
        except subprocess.TimeoutExpired:
            result = _failure("Antigravity 额度查询超时")
        except RuntimeError as exc:
            result = _failure(str(exc))
        except OSError:
            result = _failure("无法运行 agy usage")
        try:
            added = _untitled(exe, deadline) - before
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return _failure("未能完成 agy 空对话核对，已停止此版本的额度查询")
        if added or result.get("reason") == _AGY_UNSAFE:
            return _failure(_AGY_UNSAFE)
        guard.unlink()
        return result
    except subprocess.TimeoutExpired:
        return _failure("Antigravity 额度查询超时")
    except RuntimeError as exc:
        return _failure(str(exc))
    except OSError:
        return _failure("无法运行 agy 或核对本机状态")


def record_claude_rate_limit(info, *, state_dir=None):
    """接收 SDK 的 rate_limit_info，仅持久化额度字段，不保存整条消息。"""
    def field(snake, camel):
        if isinstance(info, dict):
            return info.get(snake, info.get(camel))
        return getattr(info, snake, getattr(info, camel, None))

    kind = field("rate_limit_type", "rateLimitType")
    fraction = field("utilization", "utilization")
    status = field("status", "status")
    event = {"recorded_at": time.time(), "resets_at": _reset(field("resets_at", "resetsAt"))}
    if isinstance(kind, str) and re.fullmatch(r"[a-z_0-9]{1,64}", kind):
        event["rate_limit_type"] = kind
    if _number(fraction):
        event["utilization"] = fraction
    if status in ("allowed", "allowed_warning", "rejected"):
        event["status"] = status
    with _EVENT_LOCK:
        path = (Path(state_dir) if state_dir else Env().state) / "claude-rate-limit.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(event), "utf-8")
        tmp.replace(path)
        _CACHE.pop((path.parent, "claude"), None)


def read_claude_rate_limit(*, state_dir=None):
    try:
        path = (Path(state_dir) if state_dir else Env().state) / "claude-rate-limit.json"
        event = _obj(json.loads(path.read_text("utf-8")))
    except FileNotFoundError:
        return _failure("Claude 只在对话里报额度，还没收到")
    except (OSError, ValueError, RecursionError):
        return _failure("Claude 额度记录读取失败")
    recorded = event.get("recorded_at")
    if not _number(recorded):
        return _failure("Claude 额度记录缺少记录时间")
    kind = event.get("rate_limit_type")
    fraction = event.get("utilization")
    if not isinstance(kind, str) or not _number(fraction):
        result = _failure("Claude 最近一次事件没有报告额度窗口或用量")
    else:
        label = {"five_hour": "5 小时", "seven_day": "每周"}.get(kind, kind)
        result = {"windows": [_row("claude", label, fraction * 100, event.get("resets_at"))]}
    result["recorded_at"] = recorded
    if event.get("status") in ("allowed", "allowed_warning", "rejected"):
        result["status"] = event["status"]
    return result


def _cached(state, provider, read):
    key = (state, provider)
    until, result = _CACHE.get(key, (0, None))
    if time.monotonic() >= until:
        result = read()
        _CACHE[key] = (time.monotonic() + 300, result)
    return deepcopy(result)


def _allowed(app, state):
    if app is not None:
        with app.lock:
            return _obj(app.cfg.get("quota_access")).get("antigravity") is True
    try:
        cfg = json.loads((state / "config.json").read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return _obj(_obj(cfg).get("quota_access")).get("antigravity") is True


def configure(app, on):
    """仅控制 Antigravity 主动查额度，不授予读取历史的权限。"""
    if type(on) is not bool:
        raise ValueError("额度开关必须是布尔值")
    with _LOCK, app.lock:
        old = app.cfg.get("quota_access")
        app.cfg["quota_access"] = {**_obj(old), "antigravity": on}
        try:
            app.save()
        except Exception:
            app.cfg["quota_access"] = old
            raise
        _CACHE.pop((app.env.state, "antigravity"), None)


def quotas(app=None):
    """对话台传 app；独立调用时从默认状态目录读取开关。"""
    state = app.env.state if app is not None else Env().state
    with _LOCK:
        codex = _cached(state, "codex", codex_quota)
        if _allowed(app, state):
            agy = _cached(state, "antigravity", lambda: _antigravity(state))
        else:
            _CACHE.pop((state, "antigravity"), None)
            agy = _failure("Antigravity 额度开关未开启")
        with _EVENT_LOCK:
            claude = _cached(state, "claude", lambda: read_claude_rate_limit(state_dir=state))
        return {"codex": codex, "antigravity": agy, "claude": claude}
