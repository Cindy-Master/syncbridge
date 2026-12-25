"""仅供本机 MCP 进程调用的后台端口。没有页面、文件、终端或通用发送接口。"""
import base64
import hmac
import json
import re
import secrets
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .browser import Browser, BrowserError
from .handoff import NAMES
from .mcp_thread import TOOLS

WHO = {"user": "用户", "assistant": "助手", "command": "命令", "file_change": "改文件", "error": "出错", "notice": "提示"}
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


BROWSER_METHODS = {"browser_navigate": "navigate", "browser_text": "get_text",
                   "browser_screenshot": "screenshot", "browser_click": "click",
                   "browser_type": "type", "browser_press": "press", "browser_wait_for": "wait_for",
                   "browser_snapshot": "snapshot", "browser_scroll": "scroll", "browser_back": "back"}


_ACP_BROWSER = re.compile(r"^(?:Run(?:ning)?\s+)?(?:mcp__syncbridge__|syncbridge[.: ]+)?("
                          + "|".join(BROWSER_METHODS) + r")\b", re.I)


class _ToolSink:
    """浏览器记录统一由工具入口写。丢弃适配器重复上报的参数和结果，包括分开的完成事件。"""
    def __init__(self, sink):
        self.sink = sink
        self.browser_keys = set()

    def __getattr__(self, name):
        return getattr(self.sink, name)

    def item(self, key, kind, text=None, data=None, status="done"):
        if kind == "command":
            tool = (data or {}).get("tool") or ""
            if (tool.removeprefix("mcp__syncbridge__").removeprefix("syncbridge.") in BROWSER_METHODS
                    or (self.sink.provider == "antigravity" and _ACP_BROWSER.match(text or ""))):
                self.browser_keys.add(key)
        if key not in self.browser_keys:
            self.sink.item(key, kind, text, data, status)

    def output_delta(self, key, text):
        if key not in self.browser_keys:
            self.sink.output_delta(key, text)


class _ToolAdapter:
    def __init__(self, adapter):
        self.adapter = adapter

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    def run_turn(self, *, sink, **kwargs):
        return self.adapter.run_turn(sink=_ToolSink(sink), **kwargs)


def supports_browser(desk):
    # 完整对话台首次调用 mcp_for 前，_tool_server 已声明但值为 None。
    return (getattr(desk, "cond", None) is not None and getattr(desk, "adapters", None) is not None
            and hasattr(desk, "_tool_server"))


def bind_browser(desk, port):
    if not supports_browser(desk):
        return
    # 保留 App.desk 的延迟创建。适配器仍负责审批，包装层只过滤工具记录。
    with desk.cond:
        if getattr(desk, "browser_port", None) is None:
            desk.adapters = {k: _ToolAdapter(v) for k, v in desk.adapters.items()}
            desk.browser_port = port
        elif desk.browser_port != port:
            raise RuntimeError("对话台端口不一致")


def check_browser_url(url, blocked):
    if not isinstance(url, str) or not re.match(r"^https?://[^/\\\s]", url, re.I) or re.search(r"[\x00-\x1f\\]", url):
        raise ValueError("只能打开 HTTP 或 HTTPS 网页")
    u = urlsplit(url)
    if not u.hostname or u.username is not None or u.port == 0:
        raise ValueError("网址不对")
    if (u.port or (443 if u.scheme == "https" else 80)) in blocked:
        raise ValueError("不能访问对话台地址")
    return u._replace(query="", fragment="").geturl()


def _browser_call(desk, tid, name, args):
    if not supports_browser(desk):
        raise ValueError("没有可用的浏览器")
    with desk.cond:
        desk._check_open()
        thread = desk._active_thread(tid)
        server = desk._tool_server
        if server is None or not getattr(desk, "browser_port", None):
            raise ValueError("浏览器还没有连接对话台")
        blocked = (desk.browser_port, server.server_port)
        if tid in desk._rewinding:
            raise ValueError("对话正在回退")
        if not server.operation.acquire(blocking=False):
            raise ValueError("浏览器正在执行其他操作")
        desk._requests[server.operation] = tid
    record = None
    status = "error"
    label = name
    try:
        with desk.cond:
            desk._check_open()
            record = desk.store.add_item(tid, "command", name, {"tool": name, "browser": True},
                                         thread["provider"], thread["model"], "running")
            desk._publish(tid, "item", record)
        if name == "browser_navigate":
            label += " " + check_browser_url(args["url"], blocked)
        if server.browser is None:
            server.browser = Browser(desk.state, desk_port=desk.browser_port)
        browser = server.browser
        if name != "browser_navigate":
            here = browser.current_url()
            if here == "about:blank":
                raise BrowserError("浏览器里现在是空白页，先用 browser_navigate 打开网页")
            label += " " + check_browser_url(here, blocked)
        result = getattr(browser, BROWSER_METHODS[name])(**args)
        if name in ("browser_navigate", "browser_back"):
            check_browser_url(result, blocked)
        if name == "browser_screenshot":
            result = base64.b64encode(result).decode("ascii")
        status = "done"
        return result
    except TimeoutError as exc:
        raise ValueError("等到超时也没出现，可能还在加载，也可能页面上的写法不同，用 browser_text 或截图看看"
                         if name == "browser_wait_for" else "浏览器操作超时") from exc
    except BrowserError as exc:   # 都是我们自己写的说明，直接告诉 AI 哪里不对
        raise ValueError("浏览器操作失败：" + str(exc)) from exc
    except (OSError, HTTPException, KeyError) as exc:
        raise ValueError("浏览器操作失败，请检查网页或重试") from exc
    finally:
        with desk.cond:
            desk._requests.pop(server.operation)
            server.operation.release()
            desk.cond.notify_all()
            if record and not desk._closed:
                item = desk.store.update_item(record["id"], text=label, data={"command": label}, status=status)
                desk._publish(tid, "item", item)


def _render(row, limit, offset):
    data = json.loads(row["data"])
    text = row["text"]
    if row["kind"] == "command":
        text = f"命令：{data.get('command') or text}\n退出码：{data.get('exit_code', '未知')}\n{data.get('output') or ''}"
    elif row["kind"] == "file_change":
        text = "改动文件：" + "、".join(data.get("paths") or [])
    if data.get("attachments"):
        text += "\n（附件：" + "、".join(a.get("name", "") for a in data["attachments"]) + "）"
    text = text[offset:]
    if limit and len(text) > limit:
        text = text[:limit] + f"\n……（还有 {len(text) - limit} 字，用 offset={offset + limit} 继续读）"
    via = "" if row["kind"] == "user" else f"（{NAMES.get(row['provider'], row['provider'])}）"
    return f"[第 {row['ordinal']} 条 · {WHO.get(row['kind'], row['kind'])}{via}]\n{text}"


def read(store, tid, ordinals=None, start=1, end=None, max_chars_per_item=4000, offset=0):
    with store.lock:
        sql = "SELECT * FROM visible_items WHERE thread_id=? AND "
        if ordinals:
            ids = ordinals[:50]
            rows = store.db.execute(sql + "ordinal IN (" + ",".join("?" * len(ids)) + ") ORDER BY ordinal",
                                    (tid, *ids)).fetchall()
        else:
            rows = store.db.execute(sql + "ordinal BETWEEN ? AND ? ORDER BY ordinal LIMIT 50",
                                    (tid, start, end or start + 19)).fetchall()
    return "\n\n".join(_render(r, max_chars_per_item, offset) for r in rows) or "没有找到这些编号的记录。"


def search(store, tid, query, limit=20):
    with store.lock:
        rows = store.db.execute("""SELECT ordinal, kind, text FROM visible_items WHERE thread_id=?
            AND (text LIKE ? OR data LIKE ?) ORDER BY ordinal DESC LIMIT ?""",
            (tid, f"%{query}%", f"%{query}%", min(100, max(1, limit)))).fetchall()
    lines = []
    for r in rows:
        text = r["text"].replace("\n", " ")
        i = text.find(query)
        snippet = text[max(0, i - 60): i + 120] if i >= 0 else text[:160]
        lines.append(f"第 {r['ordinal']} 条（{WHO.get(r['kind'], r['kind'])}）：{snippet}")
    return "\n".join(lines) or "没有找到。"


def dispatch(desk, tid, name, args):
    schema = SCHEMAS.get(name) if isinstance(name, str) else None
    if not schema or not isinstance(args, dict) or not set(schema["required"]) <= args.keys():
        raise ValueError("工具名或参数不对")
    for key, value in args.items():
        field = schema["properties"].get(key)
        if not field or type(value) is not {"integer": int, "string": str, "array": list}[field["type"]]:
            raise ValueError("不支持这个参数或参数类型不对")
        if field["type"] == "integer" and not field.get("minimum", value) <= value <= field.get("maximum", value):
            raise ValueError("参数超出允许范围")
        if isinstance(value, list) and any(type(i) is not int for i in value):
            raise ValueError("记录编号必须是整数")
    if name in BROWSER_METHODS:
        return _browser_call(desk, tid, name, args)
    if name in ("thread_read", "thread_search"):
        with desk.cond:
            desk._check_open()
            return (read if name == "thread_read" else search)(desk.store, tid, **args)
    action = {"delegate_capabilities": desk.delegate_capabilities, "delegate_task": desk.delegate_task,
              "task_cancel": desk.task_cancel, "task_status": desk.task_status,
              "peers_list": desk.peers, "peer_send": desk.peer_send, "tell_user": desk.tell_user}[name]
    return action(tid, **args)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (self.path != "/api/desk/tool" or self.headers.get("Origin") or
                    self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}" or not 0 < length <= 1_500_000):
                return self.reply(403, {"error": "只接受本机工具请求"})
            body = json.loads(self.rfile.read(length))
            tid = body["thread"]
            if not isinstance(tid, str) or not secrets.compare_digest(
                    self.headers.get("X-SB-Thread", ""), self.server.token(tid)):
                return self.reply(403, {"error": "口令与对话不匹配"})
            result = dispatch(self.server.desk, tid, body["tool"], body["arguments"])
        except KeyError:
            return self.reply(404, {"error": "没有这个对话或任务"})
        except (TypeError, OverflowError, ValueError, RecursionError) as exc:
            return self.reply(400, {"error": str(exc)})
        self.reply(200, {"result": result})


class ToolServer(ThreadingHTTPServer):
    def __init__(self, desk):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.desk = desk
        self.browser = None
        self.operation = threading.Lock()
        self._key = secrets.token_bytes(32)
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def server_close(self):
        # App.stop → Desk.shutdown → ToolServer.server_close
        super().server_close()
        if self.browser is not None:
            self.browser.close()

    def token(self, tid):
        return hmac.digest(self._key, tid.encode(), "sha256").hex()
