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
from datetime import datetime, timedelta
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
                code = _obj(reply["error"]).get("code")      # 不带它的原话：里面可能有账号信息
                detail = f" {code}" if type(code) is int else ""
                raise _RpcFailed(f"Codex {method} 失败（JSON-RPC{detail}）", code)
            if isinstance(reply.get("result"), dict):
                return reply["result"]
            raise ValueError
        raise RuntimeError("Codex 在返回额度前退出")

    request(1, "initialize", {"clientInfo": {"name": "syncbridge-desk", "version": "1"},
                              "capabilities": {"experimentalApi": True}})
    send({"method": "initialized"})
    try:
        return request(2, "account/rateLimits/read", None)
    except _RpcFailed as exc:
        # -32603 是 Codex 那头向服务器取额度时临时出错（2026-12-22 实测：隔几分钟再查就好了），再试一次
        if exc.code != -32603:
            raise
        time.sleep(1)
        return request(3, "account/rateLimits/read", None)


class _RpcFailed(RuntimeError):
    def __init__(self, text, code):
        super().__init__(text)
        self.code = code


def codex_quota():
    # 查找商店版也可能阻塞。查找线程不启动 app-server，超时后不会再发请求。
    deadline = time.monotonic() + _TIMEOUT
    found = queue.Queue()

    def locate():
        try:
            from .desk import tool_prefs
            found.put(tool_prefs.exe("codex") or codex_exe())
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
_AGY_UNSAFE = "agy 查额度时新建了空对话，已停止此版本的额度查询（agy 更新后会再试）"
_AGY_TIMEOUT = 45       # 版本、对话列表、usage 一共。原来和 Codex 一样 20 秒：agy 升级后第一次启动常常不够
_AGY_CHECK = 15         # usage 之后再数一遍空对话，单独给时间：usage 超时了也要把这一步做完
_AGY_RETRY = 300        # 上次没核对完，隔这么久再试
_AGY_TRIES = 2          # 连着这么多次没核对完就停下，等用户把开关关掉再打开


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


_AGY_GUARD = "agy-quota-check"
_AGY_STATES = ("checking", "unfinished", "created")


def _agy_guard(path):
    """上次查额度留下的标记：哪个 agy 版本、查到哪一步、为什么停、几点、连着几次没查完。没有标记返回 None。
    旧版只写版本号，不记原因：当作「查到一半没有结束」。"""
    try:
        raw = path.read_text("utf-8")
        at = path.stat().st_mtime
    except OSError:
        return None
    try:
        data = _obj(json.loads(raw))
    except (ValueError, RecursionError):
        data = {}
    if (not isinstance(data.get("version"), str) or data.get("state") not in _AGY_STATES
            or not _number(data.get("at")) or type(data.get("tries")) is not int):
        return {"version": raw.strip(), "state": "unfinished", "why": "查到一半没有结束", "at": at, "tries": 1}
    if data["state"] == "checking":         # 查的时候同桥退出了，没来得及写下结果
        data = {**data, "state": "unfinished", "why": "查到一半没有结束"}
    return {**data, "why": data.get("why") if isinstance(data.get("why"), str) else ""}


def _agy_mark(path, version, state, tries, why=""):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": version, "state": state, "why": why, "at": time.time(), "tries": tries},
                              ensure_ascii=False), "utf-8")
    tmp.replace(path)


def _agy_reset(state):
    """用户把开关重新打开：没查完的标记清掉，下次刷新重查。真建过空对话的照旧停着，等 agy 换版本。"""
    path = Path(state) / _AGY_GUARD
    mark = _agy_guard(path)
    if mark and mark["state"] != "created":
        path.unlink(missing_ok=True)


def _antigravity(state):
    local = os.environ.get("LOCALAPPDATA")
    if not local or not Path(local).is_absolute():
        return _failure("找不到本机 agy.exe")
    exe = Path(local) / "agy" / "bin" / "agy.exe"
    deadline = time.monotonic() + _AGY_TIMEOUT
    try:
        version = re.search(r"(?<!\d)(\d{1,6})\.(\d{1,6})\.(\d{1,6})\b", _agy_run(exe, deadline, "--version"))
        if not version:
            return _failure("无法确认 agy 版本，需 1.5.22 或更高版本")
        if tuple(map(int, version.groups())) < (1, 5, 22):
            return _failure(_AGY_UPDATE)
        # 查之前留标记、查完核对没多出空对话才删：同桥中途退出，下次也知道上次没查完。
        # 原来没核对完一律当作「可能新建了空对话」，这个版本永远不再查（2026-12-24 升级 agy 后第一次查超时，就一直停着）。
        # 现在分开：真看到多出空对话才停到 agy 换版本；没核对完的隔 5 分钟再试，连着两次没核对完才停，开关关掉再打开就重试。
        guard = state / _AGY_GUARD
        mark = _agy_guard(guard)
        if mark and mark["version"] != version[0]:
            mark = None                     # agy 换了版本，重新来
        if mark and mark["state"] == "created":
            return _failure(_AGY_UNSAFE)
        tries = mark["tries"] if mark else 0
        if mark:
            why = mark["why"] or "查到一半没有结束"
            if tries >= _AGY_TRIES:
                return _failure(f"连着 {tries} 次没查完（{why}），已停止此版本的额度查询；把这个开关关掉再打开就会重试")
            wait = mark["at"] + _AGY_RETRY - time.time()
            if wait > 0:
                return _failure(f"上次没查完（{why}），{max(1, -(-int(wait) // 60))} 分钟后再试")
        before = _untitled(exe, deadline)
        _agy_mark(guard, version[0], "checking", tries + 1)
        try:
            result = parse_agy_usage(_agy_run(exe, deadline, "usage", "--json"))
        except subprocess.TimeoutExpired:
            result = _failure("Antigravity 额度查询超时")
        except RuntimeError as exc:
            result = _failure(str(exc))
        except OSError:
            result = _failure("无法运行 agy usage")
        if result.get("reason") == _AGY_UNSAFE:          # usage 回的就是一个新对话
            _agy_mark(guard, version[0], "created", tries + 1)
            return result
        try:
            added = _untitled(exe, time.monotonic() + _AGY_CHECK) - before
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            why = "，".join(filter(None, [result.get("reason"), "之后没能核对有没有多出空对话"]))
            _agy_mark(guard, version[0], "unfinished", tries + 1, why)
            return _failure(f"这次没查完（{why}），{_AGY_RETRY // 60} 分钟后再试")
        if added:
            _agy_mark(guard, version[0], "created", tries + 1)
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


# ---------- Claude：主动查 /usage ----------
# 通过 SDK 发 /usage 是 Claude Code 的本地命令，不调模型、不花钱（2026-12-20 实测：花费 0、轮数 0）。
# 一定要走 SDK：用 claude -p "/usage" 会被当成一句话发给模型（实测花了约 0.38 美元）。
# 加 --print --no-session-persistence 不在 Claude Code 的历史里留会话；限定 haiku、最多一轮，万一被当成提问也只花一点点。
_CLAUDE_LINE = re.compile(r"^\s*Current (session|week)(?:\s*\(([^)]*)\))?\s*:\s*(\d+(?:\.\d+)?)\s*%\s*used\b(.*)$", re.I)
_CLAUDE_RESET = re.compile(r"resets\s+(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2}),?\s*(?:at\s+)?)?"
                           r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\s*(?:\((?P<tz>[^)]+)\))?", re.I)


def _claude_reset(rest, now=None):
    """把「resets Dec 23, 9pm (America/Los_Angeles)」换成 Unix 秒；换不了时返回 None 和原文。"""
    m = _CLAUDE_RESET.search(rest or "")
    if not m:
        return None, ""
    text = rest[m.start() + len("resets"):m.end()].strip()
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(m["tz"]) if m["tz"] else None
        now = now.astimezone(zone) if now else (datetime.now(zone) if zone else datetime.now().astimezone())
        hour = int(m["h"]) % 12 + (12 if m["ap"].lower() == "pm" else 0)
        when = now.replace(hour=hour, minute=int(m["m"] or 0), second=0, microsecond=0)
        if m["mon"]:
            when = when.replace(month=datetime.strptime(m["mon"][:3].title(), "%b").month, day=int(m["day"]))
            if when < now - timedelta(days=1):
                when = when.replace(year=when.year + 1)
        elif when <= now:
            when += timedelta(days=1)
        return int(when.timestamp()), text
    except Exception:
        return None, text


def parse_claude_usage(text, now=None):
    rows = []
    for line in (text or "").splitlines():
        m = _CLAUDE_LINE.match(line)
        if not m:
            continue
        kind, group, used, rest = m.groups()
        group = (group or "").strip()
        if kind.lower() == "session":
            label = "5 小时"
        else:
            label = "每周" + ("（全部模型）" if group.lower() == "all models" else f"（{group}）" if group else "")
        reset, raw = _claude_reset(rest, now)
        row = _row("claude", label, float(used), reset)
        if reset is None and raw:
            row["resets_text"] = raw
        rows.append(row)
    return rows


def claude_quota(state=None):
    try:
        import asyncio
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ResultMessage
        from .desk.providers import quiet_sdk
        quiet_sdk()   # 查额度也是经 SDK 启动 Claude，一样别弹黑框
    except ImportError:
        return _failure("没装 Claude Agent SDK")
    cwd = (Path(state) if state else Env().state) / "claude-usage"
    cwd.mkdir(parents=True, exist_ok=True)

    async def ask():
        from .desk import tool_prefs
        opts = ClaudeAgentOptions(cwd=str(cwd), model="haiku", allowed_tools=[], max_turns=1,
                                  cli_path=tool_prefs.exe("claude") or None,
                                  extra_args={"print": None, "no-session-persistence": None})
        async with ClaudeSDKClient(opts) as client:
            await client.query("/usage")
            async for msg in client.receive_response():
                if isinstance(msg, ResultMessage):
                    return msg
        return None

    try:
        msg = asyncio.run(asyncio.wait_for(ask(), 60))
    except Exception as e:
        return _failure(f"没能向 Claude 查额度（{type(e).__name__}）")
    if msg is None or msg.is_error:
        return _failure("Claude 没有返回额度")
    windows = parse_claude_usage(msg.result)
    if not windows:
        return _failure("Claude 没给出额度窗口（用 API Key 登录时不按订阅计额度）")
    return {"windows": windows}


def _claude(state):
    """先主动查 /usage；查不到再退回对话里报来的额度事件。"""
    result = claude_quota(state)
    if result["windows"]:
        return result
    fallback = read_claude_rate_limit(state_dir=state)
    if fallback["windows"]:
        return fallback
    if fallback.get("reason") == _NO_EVENT:   # 只是对话里还没报过：说主动查询为什么没成就够了
        return result
    return _failure(result["reason"] + "；" + fallback["reason"])


_NO_EVENT = "对话里还没报过 Claude 的额度"


def read_claude_rate_limit(*, state_dir=None):
    try:
        path = (Path(state_dir) if state_dir else Env().state) / "claude-rate-limit.json"
        event = _obj(json.loads(path.read_text("utf-8")))
    except FileNotFoundError:
        return _failure(_NO_EVENT)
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


_GOOD = {}      # 每家最近一次查到的额度：这次没查到时先给它，写明是多久前的


def _cached(state, provider, read):
    """查到了留 5 分钟；没查到只留 30 秒（下一次刷新就重查），有上次查到的就先给上次的。
    原来没查到也留 5 分钟：Codex 偶尔一次临时出错，就一直挂着「失败」。"""
    key = (state, provider)
    until, result = _CACHE.get(key, (0, None))
    if time.monotonic() >= until:
        fresh = read()
        if fresh.get("windows") or not fresh.get("reason"):
            _GOOD[key] = (time.time(), fresh)
            result, keep = fresh, 300
        elif key in _GOOD and time.time() - _GOOD[key][0] < 6 * 3600:
            at, good = _GOOD[key]
            minutes = max(1, round((time.time() - at) / 60))
            result = {**good, "reason": f"这次没查到（{fresh['reason']}），下面是 {minutes} 分钟前查到的"}
            keep = 30
        else:
            result, keep = fresh, 30
        _CACHE[key] = (time.monotonic() + keep, result)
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
        if on:
            _agy_reset(app.env.state)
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
        # 不放在 _EVENT_LOCK 里：查一次最多 60 秒，别挡住对话里写额度事件（那边是整体替换文件，读不用锁）
        claude = _cached(state, "claude", lambda: _claude(state))
        return {"codex": codex, "antigravity": agy, "claude": claude}
