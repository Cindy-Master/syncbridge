"""本机用量统计。缓存只保留计数、模型、时间和续读/去重所需的元数据。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from . import dbsync, xagent
from .core import UserError

TOOLS = ("claude", "codex", "antigravity")
RANGES = ("24h", "7d", "30d", "90d")
FIELDS = ("input", "output", "cache_write", "cache_read")
_LOCK = threading.RLock()

# 每百万 token 的美元标准价，顺序同 FIELDS（输入、输出、写缓存、读缓存）。不要按相似名称猜新型号。
# 2026-12-22 从三家官方价格页核对（标准档；批量、快速、美国区等加价或折扣不算）：
#   Anthropic  https://platform.claude.com/docs/en/about-claude/pricing
#              写缓存按 5 分钟那档；1 小时那档是输入的 2 倍，见 _cost 里的 hour_write
#   OpenAI     https://developers.openai.com/api/docs/pricing
#              写缓存按 30 分钟那档；超过 272,000 输入 token 的长请求另算，见 _LONG
#   Google     https://ai.google.dev/gemini-api/docs/pricing
#              Gemini 4 现在只有隐式缓存，写缓存不另收费，按输入价算；2027-01-12 起改为输入的 1.25 倍
PRICES = {
    # Anthropic
    "claude-fable-5-2": (8, 40, 10, 0.2),
    "claude-mythos-5-2": (8, 40, 10, 0.2),
    "claude-fable-5-1": (10, 50, 12.5, 0.25),
    "claude-mythos-5-1": (10, 50, 12.5, 0.25),
    "claude-fable-5": (10, 50, 12.5, 1),
    "claude-mythos-5": (10, 50, 12.5, 1),
    "claude-opus-5-6": (4, 20, 5, 0.2),
    "claude-opus-5-5": (4, 20, 5, 0.2),
    "claude-opus-5": (5, 25, 6.25, 0.5),
    "claude-opus-4-8": (5, 25, 6.25, 0.5),
    "claude-opus-4-7": (5, 25, 6.25, 0.5),
    "claude-opus-4-6": (5, 25, 6.25, 0.5),
    "claude-opus-4-5": (5, 25, 6.25, 0.5),
    "claude-opus-4-1": (15, 75, 18.75, 1.5),
    "claude-opus-4": (15, 75, 18.75, 1.5),
    "claude-sonnet-5-6": (2, 10, 2.5, 0.1),
    "claude-sonnet-5-5": (2, 10, 2.5, 0.1),
    "claude-sonnet-5": (2, 10, 2.5, 0.2),
    "claude-sonnet-4-6": (3, 15, 3.75, 0.3),
    "claude-sonnet-4-5": (3, 15, 3.75, 0.3),
    "claude-sonnet-4": (3, 15, 3.75, 0.3),
    "claude-haiku-5-5": (0.1, 0.5, 0.125, 0.01),       # 提示超过 100,000 token 另算，见 _cost
    "claude-haiku-4-5": (1, 5, 1.25, 0.1),
    "claude-3-7-sonnet": (3, 15, 3.75, 0.3),
    "claude-3-5-sonnet": (3, 15, 3.75, 0.3),
    "claude-3-5-haiku": (0.8, 4, 1, 0.08),
    # OpenAI
    "gpt-6.3-astra": (8, 40, 10, 0.4),
    "gpt-6.2-astra": (8, 40, 10, 0.4),
    "gpt-6.2-sol": (2, 10, 2.5, 0.1),
    "gpt-6.1-terra": (1, 5, 1.25, 0.05),
    "gpt-6.1-sol": (2, 10, 2.5, 0.1),
    "gpt-6-astra": (10, 50, 12.5, 1),
    "gpt-6-sol": (2, 10, 2.5, 0.2),
    "gpt-6-luna": (0.1, 0.5, 0.125, 0.01),
    "gpt-5.6-sol": (5, 30, 6.25, 0.5),
    "gpt-5.6-terra": (2, 12, 2.5, 0.2),
    "gpt-5.6-luna": (0.2, 1.2, 0.25, 0.02),
    "gpt-5.5": (5, 30, 5, 0.5),
    "gpt-5.4": (2.5, 15, 2.5, 0.25),
    "gpt-5.4-mini": (0.75, 4.5, 0.75, 0.075),
    "gpt-5.4-nano": (0.2, 1.25, 0.2, 0.02),
    "gpt-5.3-codex": (1.75, 14, 1.75, 0.175),
    "gpt-5.2": (1.75, 14, 1.75, 0.175),
    "gpt-5.1": (1.25, 10, 1.25, 0.125),
    "gpt-5.1-codex-mini": (0.25, 2, 0.25, 0.025),
    "gpt-5.1-codex-max": (1.25, 10, 1.25, 0.125),
    "gpt-5": (1.25, 10, 1.25, 0.125),
    "gpt-5-mini": (0.25, 2, 0.25, 0.025),
    "gpt-4.1": (2, 8, 2, 0.5),
    "gpt-4.1-mini": (0.4, 1.6, 0.4, 0.1),
    "gpt-4o": (2.5, 10, 2.5, 1.25),
    "gpt-4o-mini": (0.15, 0.6, 0.15, 0.075),
    # Google（Antigravity 里的 Gemini Carbon / Neon / Hydrogen / Helium）
    "gemini-4-carbon": (4, 20, 4, 0.2),
    "gemini-4-neon": (3, 15, 3, 0.15),
    "gemini-4-hydrogen": (1.5, 7.5, 1.5, 0.075),
    "gemini-helium": (1.5, 7.5, 1.5, 0.075),
    "gemini-3.1-pro": (2, 12, 2, 0.2),
    "gemini-3-pro-preview": (2, 12, 2, 0.2),
    "gemini-3-flash-preview": (0.5, 3, 0.5, 0.05),
    "gemini-2.5-pro": (1.25, 10, 1.25, 0.125),
    "gemini-2.5-flash": (0.3, 2.5, 0.3, 0.03),
    "gemini-2.5-flash-lite": (0.1, 0.4, 0.1, 0.01),
}
for _base in ("gpt-5", "gpt-5.1", "gpt-5.2"):
    PRICES[_base + "-codex"] = PRICES[_base]
# OpenAI 页面上明写了长请求价的：超过 272,000 输入 token（含读缓存）时，输入、读写缓存翻倍，输出 1.5 倍
_LONG = {"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.4", "gpt-5.5"}

# T3 usagePricing.test.ts 中具名模型的离线算例，单独标明来源，不能当成实时牌价。官网有价的已经挪进 PRICES。
REFERENCE = {
    "gemini-4-argon": (2, 10, 2, 0.1),
}


def _obj(value):
    return value if isinstance(value, dict) else {}


def _name(value):
    if isinstance(value, str) and len(value) <= 256 and value.isprintable():
        return value.strip()
    return ""


def _valid_price(values):
    return all(type(v) in (int, float) and 0 <= v <= 1e12 for v in values)


def configure(app, action, body):
    body = _obj(body)
    with _LOCK, app.lock:
        if action == "usage/access":
            key, tool = "usage_access", body.get("tool")
            if tool not in TOOLS or not isinstance(body.get("on"), bool):
                raise UserError("请指定工具和布尔值 on")
            updated = {**_obj(app.cfg.get(key)), tool: body["on"]}
        else:
            key, model = "usage_prices", _name(body.get("model"))
            if not model:
                raise UserError("请指定模型名")
            updated = _obj(app.cfg.get(key)).copy()
            prices = {k: body.get(k) for k in FIELDS}
            if all(v in (None, "") for v in prices.values()):
                updated.pop(model, None)
            elif _valid_price(prices.values()):
                updated[model] = prices
            else:
                raise UserError("四项价格须为非负有限数字，全部留空可恢复内置价")
        old = app.cfg.get(key)
        app.cfg[key] = updated
        try:
            app.save()
        except Exception:
            app.cfg[key] = old
            raise


class Call(NamedTuple):
    at: float
    model: str
    counts: list[int]  # 互斥的普通输入、输出、写缓存、读缓存
    keys: list[str]
    hour_write: int = 0
    model_id: int = 0
    time_rank: int = 2


def _price(model, overrides):
    custom = _obj(overrides.get(model))
    rate = [custom.get(k) for k in FIELDS]
    if _valid_price(rate):
        return "custom", "", rate
    key = re.sub(r"-(?:\d{8}|\d{4}-\d\d-\d\d)$", "", model.lower().split("[")[0])
    key = re.sub(r"^(?:anthropic|openai|gemini)/", "", key)
    # Antigravity 本机命令行记的名字带着「· antigravity-local-agy-cli」（缓存里已经存着这样的名字）
    key = re.sub(r"-?·-?antigravity-local-agy-cli", "", key)
    if key.startswith(("gemini-", "claude-")):
        # 思考档、分层这些后缀可能连着好几个（如 gemini-4-hydrogen-tiered-high），一个个去掉
        while True:
            short = re.sub(r"-(?:high|medium|extra-low|low|tiered|thinking|agent|orchestrator)$", "", key)
            if short == key:
                break
            key = short
        if key == "gemini-3-flash":
            key += "-preview"
        if key == "gemini-3.1-pro-preview":
            key = "gemini-3.1-pro"
    if key in REFERENCE:
        return "t3_example", key, REFERENCE[key]
    return ("builtin" if key in PRICES else "missing"), key, PRICES.get(key)


def _cost(call, price):
    source, key, rate = price
    if rate is None:
        return None
    extra = 0
    if source != "custom":
        prompt = sum(call.counts) - call.counts[1]
        if key == "claude-haiku-5-5" and prompt > 100_000:
            rate = (0.5, 2.5, 0.625, 0.05)      # 官方：提示超过 100,000 token 的请求，各项都按这一档
        if prompt > 200_000:
            if key == "gemini-2.5-pro":
                rate = (2.5, 15, 2.5, 0.25)
            elif key in ("gemini-3-pro-preview", "gemini-3.1-pro"):
                rate = (4, 18, 4, 0.4)
            elif key in ("claude-sonnet-4", "claude-sonnet-4-5"):
                rate = (6, 22.5, 7.5, 0.6)
        if prompt > 272_000 and key in _LONG:
            rate = (rate[0]*2, rate[1]*1.5, rate[2]*2, rate[3]*2)
        if key.startswith("claude-"):
            extra = min(call.hour_write, call.counts[2]) * (2 * rate[0] - rate[2])
    return (sum(n * p for n, p in zip(call.counts, rate)) + extra) / 1_000_000


def _digest(*parts):
    raw = json.dumps(parts, separators=(",", ":")).encode()
    return hashlib.blake2s(raw, digest_size=16).hexdigest()


def _count(n):
    return n if type(n) is int and 0 <= n < 2**53 else 0


def _claude(row, at):
    if row.get("type") != "assistant":
        return
    msg = _obj(row.get("message"))
    ids = _name(msg.get("id")), _name(row.get("requestId"))
    usage = _obj(msg.get("usage"))
    parts = usage.get("iterations")
    for i, part in enumerate([usage] + (parts if isinstance(parts, list) else [])):
        if i and _obj(part).get("type") != "advisor_message":
            continue
        model = _name((part if i else msg).get("model"))
        if not model or model == "<synthetic>":
            continue
        split = _obj(part.get("cache_creation"))
        hour = _count(split.get("ephemeral_1h_input_tokens"))
        write = _count(part.get("cache_creation_input_tokens")) or hour + _count(split.get("ephemeral_5m_input_tokens"))
        channels = [_count(part.get("input_tokens")), _count(part.get("output_tokens")),
                    write, _count(part.get("cache_read_input_tokens"))]
        if any(channels):
            yield Call(at, model, channels, [_digest(ids, i)] if any(ids) else [], hour)


def _codex_counts(raw):
    raw = _obj(raw)
    counts = [raw.get("input_tokens"), raw.get("output_tokens"),
              raw.get("cache_write_input_tokens", 0), raw.get("cached_input_tokens", 0)]
    if any(type(n) is not int or n != _count(n) for n in counts) or sum(counts[2:]) > counts[0]:
        return None
    if (_count(raw.get("reasoning_output_tokens")) > counts[1]
            or ("total_tokens" in raw and _count(raw["total_tokens"]) < sum(counts[:2]))):
        return None
    return counts


def _codex(row, at, state):
    kind, p = row.get("type"), _obj(row.get("payload"))
    if kind == "session_meta" and "session" not in state:
        session = _name(p.get("id") or p.get("session_id"))
        state["session"] = _digest(session) if session else ""
        sub = _obj(_obj(p.get("source")).get("subagent"))
        if p.get("forked_from_id") or _obj(sub.get("thread_spawn")).get("parent_thread_id"):
            state["fork"] = at
    if kind == "turn_context":
        state["model"] = _name(p.get("model")) or state.get("model")
        state["ledger"] = False
    request = kind == "token_usage_record"
    if not at or not (request or p.get("type") == "token_count"):
        return
    model = _name(p.get("model")) or state.get("model") or "codex-unknown"
    # 派生会话开头会连续抄录父会话，快照只用来校准基线。
    copied = "fork" in state and at - state["fork"] < 1
    if copied:
        state["fork"] = at
    else:
        state.pop("fork", None)
    keys = []
    if request:
        counts = _codex_counts(p.get("usage"))
        if not counts or copied:
            return
        response = _name(p.get("response_id"))
        if response:
            keys = [_digest(state.get("session"), response)]
        if keys and keys == state.get("response"):
            return
        state["response"] = keys
        state["total"] = [a + b for a, b in zip(state.get("total", [0]*4), counts)]
        state["at"] = at
        state["ledger"] = True
        state["last"] = counts
    else:
        info = _obj(p.get("info"))
        last = _codex_counts(info.get("last_token_usage"))
        total = _codex_counts(info.get("total_token_usage"))
        prev = state.get("total")
        if total is None and info.get("total_token_usage") is not None:
            return
        if total is not None:
            lowered = prev and any(a < b for a, b in zip(total, prev))
            if lowered and at < state.get("at", 0):
                return
            state.update(total=total, at=at)
            if total == prev or copied or state.get("ledger"):
                return
            # 有 last 时只认本次，首条累计可能含继承的历史。旧版仅有累计时逐列差分。
            if last is not None:
                if any(a < b for a, b in zip(total, last)):
                    return
                if prev and not lowered and total != last and any(
                        a - b != c for a, b, c in zip(total, prev, last)):
                    return
                counts = last
            elif "last_token_usage" in info and info["last_token_usage"] is not None:
                return
            elif prev and not lowered:
                counts = [a - b for a, b in zip(total, prev)]
            elif lowered and total[0] >= prev[0] and total[1] >= prev[1]:
                return  # 只有缓存计数回退，无法视为新进程
            else:
                counts = total  # 首次，或新进程重置计数器
        else:
            if not last or copied or state.get("ledger") or last == state.get("last"):
                return
            counts = last
            state["total"] = [a + b for a, b in zip(prev or [0]*4, counts)]
        state["last"] = counts

    # Codex 输入已含两类缓存，输出已含 reasoning。
    plain = counts[0] - sum(counts[2:])
    if plain >= 0 and any(counts):
        yield Call(at, model, [plain, *counts[1:]], keys)


def _guard(stream, end):
    start = max(0, end - 128)
    stream.seek(start)
    return hashlib.sha256(stream.read(end - start)).hexdigest()


def _transcript(path, tool, old, size):
    markers = (b'"usage"',) if tool == "claude" else (
        b'"token_count"', b'"turn_context"', b'"session_meta"', b'"token_usage_record"')
    with path.open("rb") as stream:
        pos = old.get("offset", 0)
        if not pos or size <= old["size"] or _guard(stream, pos) != old["guard"]:
            old, pos = {}, 0
        stream.seek(pos)
        state, calls = old.get("state", {}), old.get("calls", [])
        tail = []
        while pos < size:
            line = stream.readline(size - pos)
            if not line:
                raise OSError("扫描时文件缩短")
            # 未换行的末条可展示，但不提交游标和计数器。
            complete = line.endswith(b"\n")
            if complete:
                pos += len(line)
            if any(tag in line for tag in markers):
                try:
                    row = _obj(json.loads(line))
                    at = xagent._ts(row.get("timestamp"), 0)
                    if not math.isfinite(at) or at < 0:
                        at = 0
                    if tool == "codex":
                        rows = _codex(row, at, state if complete else state.copy())
                    else:
                        rows = _claude(row, at) if at else ()
                    (calls if complete else tail).extend(rows)
                except (ValueError, OverflowError, RecursionError, OSError):
                    pass
            if not complete:
                break
        return dict(offset=pos, guard=_guard(stream, pos), state=state, calls=calls, tail=tail)


# Antigravity 中的 protobuf 有重复字段和定长字段，xagent._decode 的单值字典会丢掉重试。
def _proto(data, wanted):
    if not isinstance(data, (bytes, memoryview)):
        raise ValueError("元数据不是二进制")
    data = memoryview(data)
    index = 0

    def integer():
        nonlocal index
        value = 0
        for shift in range(0, 70, 7):
            if index == len(data):
                break
            byte = data[index]
            index += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("无效整数")

    result = {}
    while index < len(data):
        tag, wire = divmod(integer(), 8)
        if not tag or wire not in (0, 1, 2, 5):
            raise ValueError("无效字段")
        if wire == 0:
            value = integer()
        else:
            length = integer() if wire == 2 else (8 if wire == 1 else 4)
            end = index + length
            if end > len(data):
                raise ValueError("元数据不完整")
            value = data[index:end]
            index = end
            if wire != 2:
                continue
        if tag in wanted:
            result.setdefault(tag, []).append(value)
    return result


def _first(fields, number):
    return fields[number][0] if number in fields else b""


def _text(fields, number):
    value = _first(fields, number)
    return _name(bytes(value).decode()) if isinstance(value, memoryview) and len(value) <= 1024 else ""


def _stamp(blob):
    fields = _proto(blob, (1, 2))
    seconds = _count(_first(fields, 1))
    return seconds + _count(_first(fields, 2)) / 1e9 if seconds else 0


_AG_MODELS = {
    246: "gemini-2.5-pro", 312: "gemini-2.5-flash", 330: "gemini-2.5-flash-lite",
    281: "claude-sonnet-4", 282: "claude-sonnet-4", 290: "claude-opus-4", 291: "claude-opus-4",
    333: "claude-sonnet-4-5", 334: "claude-sonnet-4-5", 340: "claude-haiku-4-5", 341: "claude-haiku-4-5",
    1016: "gemini-3.1-pro", 1036: "gemini-3.1-pro", 1037: "gemini-3.1-pro",
    1026: "claude-opus-4-6", 1035: "claude-sonnet-4-6", 1018: "gemini-3-flash-preview",
    1047: "gemini-3-flash-preview", 1084: "gemini-3-flash-preview", 1402: "claude-opus-5-5",
}


def _ag_name(raw):
    raw = re.sub(r"\s*·\s*Antigravity[\s-]*Local[\s-]*AGY[\s-]*CLI", "", raw, flags=re.I)
    name = re.sub(r"[\s()]+", "-", raw.lower()).strip("-")
    if name.startswith("claude-"):
        name = re.sub(r"^claude-([\d.]+)-(opus|haiku|sonnet)", r"claude-\2-\1", name).replace(".", "-")
    return "" if name.startswith(("model_", "model-")) else name


def _ag_calls(blob, step, fallback, rank):
    if step:
        data = _proto(blob, (1, 8, 9, 24, 28))
        model = _proto(_first(data, 24), (1, 8, 12))
        at = _stamp(_first(data, 8)) or _stamp(_first(data, 1))
        model_tag, name_tags, usage_tag, retry_tag = 1, (12, 8), 9, 28
    else:
        data = _proto(_first(_proto(blob, (1,)), 1), (3, 4, 9, 17, 19, 21))
        model = data
        at = _stamp(_first(_proto(_first(data, 9), (4,)), 4))
        model_tag, name_tags, usage_tag, retry_tag = 3, (19, 21), 4, 17
    names = [_ag_name(_text(model, n)) for n in name_tags]
    name = next((n for n in names if n.startswith(("gemini-", "claude-", "gpt-"))), names[0] or names[1])
    model_id = _count(_first(model, model_tag))
    usages = list(data.get(usage_tag, []))
    for retry in data.get(retry_tag, []):
        usages.extend(_proto(retry, (2,)).get(2, []))
    for usage in usages:
        fields = _proto(usage, (1, 2, 3, 4, 5, 7, 9, 10, 11, 12))
        mid, plain, output, write, read, thinking, answer = (
            _count(_first(fields, n)) for n in (1, 2, 3, 4, 5, 9, 10))
        counts = [plain, max(output, thinking + answer), write, read]
        if any(counts):
            keys = [_digest(n, uid) for n in (11, 12, 7) if (uid := _text(fields, n))]
            own = name if not (mid and model_id and mid != model_id) else ""
            yield Call(at or fallback, own, counts, keys, 0, mid or model_id, 2 if at else rank)


@contextmanager
def _database(path, state_dir, wal_size):
    # SQLite 的 mode=ro 仍可能创建 -shm。无日志时 immutable，有日志时只在私有副本上回放。
    if not wal_size:
        with closing(dbsync.open_snapshot(path)) as db:
            yield db
        return
    with tempfile.TemporaryDirectory(dir=state_dir) as folder:
        tmp = Path(folder) / "history.db"
        shutil.copyfile(path, tmp)
        shutil.copyfile(str(path) + "-wal", str(tmp) + "-wal")
        with closing(sqlite3.connect(tmp)) as db:
            yield db


def _antigravity(path, state_dir, mtime, wal_size):
    calls, errors = [], 0
    with _database(path, state_dir, wal_size) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        start = 0
        if "trajectory_metadata_blob" in tables:
            for (blob,) in db.execute("SELECT data FROM trajectory_metadata_blob"):
                try:
                    start = _stamp(_first(_proto(blob, (2,)), 2))
                    if start:
                        break
                except ValueError:
                    errors += 1
        for table, col in (("steps", "metadata"), ("gen_metadata", "data")):
            if table not in tables:
                continue
            for (blob,) in db.execute(f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL"):
                try:
                    calls.extend(_ag_calls(blob, table == "steps", start or mtime, int(bool(start))))
                except ValueError:
                    errors += 1
    return dict(calls=calls, errors=errors)


def _unique(records):
    # 一次请求可能同时存在于 generation、step 和另一份会话，ID 也可能只部分相交。
    groups, owners, learned = {}, {}, {}
    for index, call in enumerate(records):
        if call.model_id and call.model.startswith(("gemini-", "claude-", "gpt-")):
            learned.setdefault(call.model_id, set()).add(call.model)
        ids = set(call.keys)
        for other in sorted({owners[k] for k in ids if k in owners}):
            prev = groups.pop(other)
            ids.update(prev.keys)
            best = min((prev, call), key=lambda c: (-c.time_rank, c.at))
            call = best._replace(model=prev.model or call.model, model_id=prev.model_id or call.model_id,
                                 counts=list(map(max, prev.counts, call.counts)),
                                 hour_write=max(prev.hour_write, call.hour_write), keys=list(ids))
        groups[index] = call
        for uid in ids:
            owners[uid] = index
    for call in groups.values():
        if not call.model:
            choices = learned.get(call.model_id, set())
            name = next(iter(choices)) if len(choices) == 1 else _AG_MODELS.get(call.model_id)
            call = call._replace(model=name or f"antigravity-model-{call.model_id or 'unknown'}")
        yield call


def _linked(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _paths(home, tool, errors):
    if tool == "claude":
        roots = [home / ".claude/projects"]
    elif tool == "codex":
        roots = [home / ".codex/sessions"]
    else:
        roots = [home / ".gemini" / name for name in ("antigravity-cli", "antigravity")]
    for root in roots:
        try:
            if _linked(root.parent) or _linked(root):
                continue
            if tool == "antigravity":
                nested = root / "conversations"
                if _linked(nested):
                    continue
                if nested.is_dir():
                    root = nested
        except OSError:
            errors.append(1)
            continue
        stack = [root]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as items:
                    for item in items:
                        if item.is_symlink() or (os.name == "nt" and
                                item.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            continue
                        if item.is_dir(follow_symlinks=False):
                            stack.append(Path(item.path))
                        elif tool == "antigravity":
                            if item.name.endswith(".db") and item.name != "conversation_summaries.db":
                                yield Path(item.path)
                        elif item.name.endswith(".jsonl") and (tool == "claude" or item.name.startswith("rollout-")):
                            yield Path(item.path)
            except FileNotFoundError:
                continue
            except OSError:
                errors.append(1)


def _signature(path, tool):
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("非普通文件")
    wal = [0, 0]
    if tool == "antigravity":
        try:
            log = Path(str(path) + "-wal").stat(follow_symlinks=False)
            if not stat.S_ISREG(log.st_mode):
                raise OSError("无效的数据库日志")
            wal = [log.st_size, log.st_mtime_ns]
        except FileNotFoundError:
            pass
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, *wal]


def _read_file(db, path, tool, state_dir):
    sig = _signature(path, tool)
    key = _digest(tool, str(path))
    row = db.execute("SELECT payload FROM files WHERE id=?", (key,)).fetchone()
    old = json.loads(row[0]) if row else {}
    if old.get("sig") == sig:
        return old
    if tool == "antigravity":
        entry = _antigravity(path, state_dir, sig[3] / 1e9, sig[4])
        if sig != _signature(path, tool):
            raise OSError("扫描期间会话库有更新")
    else:
        if old.get("sig", [])[:2] != sig[:2]:
            old = {}
        entry = _transcript(path, tool, old, sig[2])
    entry.update(sig=sig, size=sig[2])
    db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)",
               (key, tool, json.dumps(entry, separators=(",", ":"))))
    return entry


def _scan(db, home, state_dir, tool, status):
    errors, records, seen = [], [], set()
    for path in _paths(home, tool, errors):
        seen.add(_digest(tool, str(path)))
        try:
            entry = _read_file(db, path, tool, state_dir)
            errors.append(entry.get("errors", 0))
            session = entry.get("state", {}).get("session")
            occurrences = {}
            for raw in entry["calls"] + entry.get("tail", []):
                call = Call(*raw)
                if session and not call.keys:
                    # 同一 rollout 的副本只计一次，保留文件内同一秒产生的相同请求。
                    event = _digest(session, call.at, call.model, call.counts)
                    occurrences[event] = occurrences.get(event, 0) + 1
                    call = call._replace(keys=[f"{event}-{occurrences[event]}"])
                records.append(call)
        except (OSError, sqlite3.Error, ValueError):
            errors.append(1)
    if not sum(errors):
        stale = [row for row in db.execute("SELECT id FROM files WHERE tool=?", (tool,)) if row[0] not in seen]
        db.executemany("DELETE FROM files WHERE id=?", stale)
    status.update(available=bool(records), errors=sum(errors), files=len(seen))
    if not records:
        status["message"] = "这家暂时取不到"
    elif sum(errors):
        status["message"] = "部分历史无法读取"
    return _unique(records)


def _bucket():
    return dict(calls=0, input=0, output=0, cache_write=0, cache_read=0, cost_usd=0.0,
                unpriced_calls=0, estimated_time_calls=0, example_calls=0, example_cost_usd=0.0)


def _finish(bucket):
    total_input = bucket["input"] + bucket["cache_write"] + bucket["cache_read"]
    bucket.update(total_input=total_input, total_tokens=total_input + bucket["output"],
                  cache_hit_rate=bucket["cache_read"] / total_input if total_input else 0,
                  cost_usd=round(bucket["cost_usd"], 10),
                  example_cost_usd=round(bucket["example_cost_usd"], 10))


def summary(app, period="7d", *, now=None):
    """24h 是滚动窗口，天数按本机日历（含今天）。input 不含缓存。"""
    if period not in RANGES:
        raise UserError("时间范围须为 24h、7d、30d 或 90d")
    with _LOCK:
        with app.lock:
            access = _obj(app.cfg.get("usage_access")).copy()
            prices = _obj(app.cfg.get("usage_prices")).copy()
        return _summary(app.env.home, app.env.state, access, prices, period, time.time() if now is None else now)


def _summary(home, state_dir, access, prices, period, now):
    start = now - 86400
    if period != "24h":
        today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
        start = (today - timedelta(days=int(period[:-1]) - 1)).timestamp()
    tools = {t: dict(allowed=access.get(t) is True, available=None) for t in TOOLS}
    totals, by_tool, by_model, by_day, missing = _bucket(), {}, {}, {}, set()
    rates = {}
    allowed = [t for t in TOOLS if tools[t]["allowed"]]
    if allowed:
        with closing(sqlite3.connect(state_dir / "usage-v1.sqlite")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY, tool TEXT, payload TEXT)")
            for tool in allowed:
                by_tool[tool] = _bucket()
                for call in _scan(db, home, state_dir, tool, tools[tool]):
                    if not start <= call.at <= now:
                        continue
                    day = datetime.fromtimestamp(call.at).date().isoformat()
                    if day not in by_day:
                        by_day[day] = _bucket()
                    if call.model not in by_model:
                        price = rates[call.model] = _price(call.model, prices)
                        by_model[call.model] = dict(_bucket(), price_source=price[0])
                        if price[2] is None:
                            missing.add(call.model)
                        else:
                            by_model[call.model]["price"] = dict(zip(FIELDS, price[2]))
                    cost = _cost(call, rates[call.model])
                    for bucket in (totals, by_tool[tool], by_model[call.model], by_day[day]):
                        bucket["calls"] += 1
                        for k, n in zip(FIELDS, call.counts):
                            bucket[k] += n
                        bucket["cost_usd"] += cost or 0
                        if rates[call.model][0] == "t3_example":
                            bucket["example_calls"] += 1
                            bucket["example_cost_usd"] += cost
                        bucket["unpriced_calls"] += int(cost is None)
                        bucket["estimated_time_calls"] += int(call.time_rank < 2)
    for bucket in (totals, *by_tool.values(), *by_model.values(), *by_day.values()):
        _finish(bucket)
    for model in missing:
        by_model[model]["price_status"] = "没有价格"
    return dict(range=period, tools=tools, totals=totals, by_tool=by_tool, by_model=by_model,
                by_day=dict(sorted(by_day.items())), prices_missing=sorted(missing),
                note="按 API 价估算，不是你的订阅账单。价格是 2026-12-22 从 Anthropic、OpenAI、Google 官网核对的标准价"
                     "（不含批量、快速模式、美国区等加价或折扣）。t3_example 为 T3 测试参考价，未联网核实。"
                     "没有价格的模型只统计用量，可以自己填。")
