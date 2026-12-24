"""Single browser tab. Keep one Browser(app.env.state, desk_port=...) per backend.
Call close() at shutdown. Screenshots are PNG bytes, wait_for timeouts are seconds.
"""
from __future__ import annotations

import atexit
import base64
from datetime import datetime, timezone
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from urllib.parse import urlsplit

_HOST = "127.0.0.1"
_LIMIT = 32 * 1024 * 1024
_PAGE = (Path(__file__).resolve().parents[2] / "desktop/browser-page.js").read_text("utf-8")


class BrowserError(RuntimeError):
    pass


def _remaining(end):
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("浏览器操作超时")
    return left


def _url(value, blocked, lab):
    if value == "about:blank":
        return value
    if isinstance(value, str) and re.match(r"^https?://[^/\\\s]", value, re.I) and not re.search(r"[\x00-\x1f\\]", value):
        u = urlsplit(value)
        if (u.hostname and u.username is None and u.port != 0 and (not lab or u.hostname == _HOST)
                and (u.port or (443 if u.scheme == "https" else 80)) not in blocked):
            return value
    raise BrowserError("不允许访问该网址")


def _png(data):
    raw = base64.b64decode(data, validate=True)
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or not 0 < int.from_bytes(raw[16:20], "big") <= 1600:
        raise BrowserError("截图无效或超宽")
    return raw


def _desktop(endpoint, args, end):
    port, token = endpoint["port"], endpoint["token"]
    if type(port) is not int or not 0 < port <= 65535 or not re.fullmatch("[0-9a-f]{64}", token):
        raise BrowserError("桌面控制配置损坏")
    conn = http.client.HTTPConnection(_HOST, port, timeout=_remaining(end) + 1)
    try:
        conn.request("POST", "/browser", json.dumps(args).encode(),
                     {"Content-Type": "application/json", "X-SB-Browser": token})
        response = conn.getresponse()
        if response.status == 403:
            raise PermissionError("桌面浏览器拒绝口令")
        if response.status == 504:
            raise TimeoutError("浏览器操作超时")
        if response.status == 422:
            problem = json.loads(response.read(_LIMIT))
            if problem.get("code") in ("PROBLEM", "EMPTY_SCREENSHOT"):   # 我们自己写死的说明，不带网页内容
                raise BrowserError(str(problem.get("error"))[:300])
        if response.status != 200:
            raise BrowserError(f"桌面浏览器操作失败 HTTP {response.status}")
        raw = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise BrowserError("响应过大")
        return json.loads(raw)["result"]
    finally:
        conn.close()


class _WebSocket:
    """Only uncompressed text messages from a local DevTools endpoint."""
    def __init__(self, port, path, end):
        self.sock = socket.create_connection((_HOST, port), timeout=_remaining(end))
        self.end = end
        self.buf = bytearray()
        try:
            key = base64.b64encode(secrets.token_bytes(16))
            expected = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {_HOST}:{port}\r\n"
                               "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                               f"Sec-WebSocket-Key: {key.decode()}\r\n\r\n").encode("ascii"))
            while b"\r\n\r\n" not in self.buf:
                self._receive()
                if len(self.buf) > 65536:
                    raise BrowserError("WebSocket 握手过长")
            head, _, self.buf = self.buf.partition(b"\r\n\r\n")
            status, *lines = bytes(head).split(b"\r\n")
            fields = {k.lower(): v.strip() for k, v in (line.split(b":", 1) for line in lines)}
            if (not status.startswith(b"HTTP/1.1 101 ") or fields.get(b"sec-websocket-accept") != expected
                    or b"upgrade" not in fields.get(b"connection", b"").lower()
                    or fields.get(b"upgrade", b"").lower() != b"websocket"):
                raise BrowserError("WebSocket 握手失败")
        except BaseException:
            self.sock.close()
            raise

    def _receive(self):
        self.sock.settimeout(_remaining(self.end))
        data = self.sock.recv(65536)
        if not data:
            raise BrowserError("Edge 调试连接已关闭")
        self.buf.extend(data)

    def _read(self, n):
        _remaining(self.end)
        while len(self.buf) < n:
            self._receive()
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def send(self, data, opcode=1):
        n = len(data)
        prefix = bytes([128 | opcode])
        if n < 126:
            prefix += bytes([128 | n])
        elif n <= 65535:
            prefix += struct.pack("!BH", 254, n)
        else:
            prefix += struct.pack("!BQ", 255, n)
        mask = secrets.token_bytes(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.settimeout(_remaining(self.end))
        self.sock.sendall(prefix + mask + masked)

    def message(self):
        body = bytearray()
        first = True
        while True:
            a, n = self._read(2)
            op = a & 15
            if a & 112 or n & 128 or (op >= 8 and (not a & 128 or n > 125)):
                raise BrowserError("WebSocket 帧无效")
            if n >= 126:
                n = int.from_bytes(self._read(2 if n == 126 else 8), "big")
            if len(body) + n > _LIMIT:
                raise BrowserError("Edge 响应过大")
            part = self._read(n)
            if op == 9:
                self.send(part, 10)
            elif op == 10:
                continue
            elif op == (1 if first else 0):
                body.extend(part)
                first = False
                if a & 128:
                    return json.loads(body)
            else:
                raise BrowserError("WebSocket 已关闭或收到意外帧")


def _edge_exe():
    for root in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if os.environ.get(root):
            exe = Path(os.environ[root]) / "Microsoft/Edge/Application/msedge.exe"
            if exe.is_file():
                return str(exe)
    raise BrowserError("未找到 Microsoft Edge")


class _Edge:
    proc = ws = session = None
    seq = 0

    def __init__(self, state, desk_port, lab):
        self.profile = state / "browser-edge"
        self.desk_port, self.lab = desk_port, lab

    def start(self, end):
        self.profile.mkdir(parents=True, exist_ok=True)
        active = self.profile / "DevToolsActivePort"
        active.unlink(missing_ok=True)
        flags = ["--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                 "--user-data-dir=" + str(self.profile.resolve()), "--window-size=1280,900",
                 "--force-device-scale-factor=1", "--no-first-run", "--no-default-browser-check",
                 "--disable-background-networking", "--disable-extensions", "--disable-sync",
                 "--disable-component-update", "--disable-gpu", "--no-proxy-server"]
        if self.lab:
            flags.append("--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1")
        self.proc = subprocess.Popen([_edge_exe(), *flags, "about:blank"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        while True:
            if self.proc.poll() is not None:
                raise BrowserError(f"Edge 启动失败或资料目录被占用 ({self.proc.returncode})")
            try:
                lines = active.read_text("ascii").splitlines()
                if len(lines) == 2 and re.fullmatch(r"/devtools/browser/[a-fA-F0-9-]{36}", lines[1]):
                    break
            except (FileNotFoundError, PermissionError):
                pass
            time.sleep(min(.05, _remaining(end)))
        self.port = int(lines[0])
        self.ws = _WebSocket(self.port, lines[1], end)
        self.call("Browser.setDownloadBehavior", behavior="deny")
        self.call("Browser.grantPermissions", permissions=[])
        # Never discover or choose a tab by title/URL. Only use our fresh target.
        target = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self.call("Network.enable")
        self.call("Network.setBypassServiceWorker", bypass=True)
        blocked = [f"*:{self.desk_port}/*", f"*:{self.port}/*", "file:*", "chrome:*", "edge:*", "devtools:*"]
        if self.desk_port == 80:
            blocked += ["http://127.0.0.1/*", "http://localhost/*"]
        self.call("Network.setBlockedURLs", urls=blocked)
        self.call("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
        self.call("Page.enable")
        self.call("Page.setInterceptFileChooserDialog", enabled=True)

    def call(self, method, **params):
        try:
            return self._command(method, **params)
        except OSError:
            # A partial frame cannot be resumed safely by the next action.
            self.close()
            raise

    def _command(self, method, **params):
        self.seq += 1
        seq = self.seq
        msg = dict(id=seq, method=method, params=params)
        if self.session:
            msg["sessionId"] = self.session
        self.ws.send(json.dumps(msg).encode())
        while True:
            reply = self.ws.message()
            if reply.get("id") == seq:
                if "error" in reply:
                    raise BrowserError(f"Edge {method} 失败")
                return reply["result"]
            if reply.get("method") == "Page.javascriptDialogOpening" and reply.get("sessionId") == self.session:
                self.seq += 1
                self.ws.send(json.dumps(dict(id=self.seq, sessionId=self.session,
                                             method="Page.handleJavaScriptDialog", params={"accept": False})).encode())

    def close(self):
        if self.ws:
            self.ws.end = time.monotonic() + 1
            try:
                self.ws.send(b'{"id":0,"method":"Browser.close"}')
            except OSError:
                pass
            self.ws.sock.close()
        if self.proc:
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                self.proc.wait(timeout=3)
        self.proc = self.ws = self.session = None

    def frame(self):
        return self.call("Page.getFrameTree")["frameTree"]["frame"]

    def url(self):
        f = self.frame()
        return _url(f["url"] + f.get("urlFragment", ""), (self.port, self.desk_port), self.lab)

    def page(self, op, **args):
        ctx = self.call("Page.createIsolatedWorld", frameId=self.frame()["id"], worldName="sb-browser")
        out = self.call("Runtime.callFunctionOn", executionContextId=ctx["executionContextId"],
                        functionDeclaration=_PAGE, arguments=[{"value": dict(op=op, **args)}], returnByValue=True)
        if "exceptionDetails" in out:
            raise BrowserError("页面操作失败，请检查选择器")
        value = out["result"].get("value")
        if isinstance(value, dict) and value.get("error"):
            raise BrowserError(value["error"])
        return value

    def perform(self, op, args, end):
        def pause():
            time.sleep(min(.1, _remaining(end)))
            _remaining(end)

        if op == "navigate":
            url = _url(args["url"], (self.port, self.desk_port), self.lab)
            nav = self.call("Page.navigate", url=url)
            if nav.get("isDownload"):
                raise BrowserError("这个网址是下载文件，浏览器工具不下载")
            if reason := nav.get("errorText"):
                raise BrowserError("网页打不开：" + (reason if re.fullmatch(r"net::[A-Z_]+", reason) else "未知原因"))
            while nav.get("loaderId") and self.frame()["loaderId"] != nav["loaderId"]:
                pause()
            while not self.page("ready"):
                pause()
            return self.url()
        if op == "current_url":
            return self.url()
        if op in ("get_text", "snapshot", "scroll"):
            return self.page(op, **args)
        if op == "back":
            history = self.call("Page.getNavigationHistory")
            index = history["currentIndex"] - 1
            if index < 0 or history["entries"][index]["url"] == "about:blank":
                raise BrowserError("没有上一页")
            entry = history["entries"][index]
            _url(entry["url"], (self.port, self.desk_port), self.lab)
            self.call("Page.navigateToHistoryEntry", entryId=entry["id"])
            while self.call("Page.getNavigationHistory")["currentIndex"] != index:
                pause()
            while not self.page("ready"):
                pause()
            return self.url()
        if op == "screenshot":
            return self.call("Page.captureScreenshot", format="png")["data"]
        if op == "wait_for":
            while not self.page(op, **args):
                pause()
            return True
        params = self.page(op, **args)
        if op == "click":
            for event in ("mousePressed", "mouseReleased"):
                self.call("Input.dispatchMouseEvent", type=event, **params)
        elif op == "type":
            self.call("Input.insertText", text=args["text"])
            pause()
            return self.page("typed", **args)
        elif op == "press":
            bits = {"alt": 1, "control": 2, "shift": 8}
            params["modifiers"] = sum(bits[m] for m in params["modifiers"])
            self.call("Input.dispatchKeyEvent", type="keyDown", **params)
            params["text"] = ""
            self.call("Input.dispatchKeyEvent", type="keyUp", **params)
        return True


class Browser:
    def __init__(self, state, desk_port=8765):
        self.state = Path(state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.endpoint = self.state / f"browser-{int(desk_port)}.json"
        self._edge = _Edge(self.state, int(desk_port), os.getenv("SYNCBRIDGE_ISOLATED_LAB") == "1")
        self._lock = threading.Lock()
        self._closed = False
        atexit.register(self.close)

    def close(self):
        with self._lock:
            self._closed = True
            self._edge.close()
            atexit.unregister(self.close)

    def _run(self, op, timeout=15, **args):
        if not 0 < timeout <= 30:
            raise ValueError("超时必须在 0 到 30 秒之间")
        end = time.monotonic() + timeout
        if not self._lock.acquire(blocking=False):
            raise BrowserError("浏览器正在执行其他操作")
        try:
            if self._closed:
                raise BrowserError("浏览器已关闭")
            try:
                endpoint = json.loads(self.endpoint.read_text("utf-8"))
            except FileNotFoundError:
                endpoint = None
            edge = self._edge
            if endpoint is not None:
                try:
                    result = _desktop(endpoint, dict(op=op, timeout_ms=max(1, int(timeout * 1000)), **args), end)
                    if edge.ws:
                        edge.close()
                    return result
                except ConnectionRefusedError:
                    pass  # 桌面崩溃留下的文件。认证失败、超时和不明确的执行结果绝不重试。
            url = args.get("url", "about:blank")
            try:
                if edge.ws:
                    edge.ws.end = end
                    if op != "navigate":
                        url = edge.url()
            finally:
                try:
                    u = urlsplit(_url(url, (edge.desk_port,), edge.lab))
                    safe = u._replace(query="", fragment="").geturl()
                except (BrowserError, ValueError):
                    safe = "[blocked]"
                with (self.state / "browser.log").open("a", encoding="utf-8") as log:
                    stamp = datetime.now(timezone.utc).isoformat()
                    log.write(json.dumps(dict(time=stamp, op=op, url=safe)) + "\n")
            if op == "navigate":
                _url(url, (edge.desk_port,), edge.lab)
            if not edge.ws:
                try:
                    edge.start(end)
                except BaseException:
                    edge.close()
                    raise
            return edge.perform(op, args, end)
        finally:
            self._lock.release()

    def navigate(self, url: str) -> str:
        return self._run("navigate", url=url)

    def current_url(self) -> str:
        return self._run("current_url")

    def get_text(self, offset=0) -> str:
        got = self._run("get_text", offset=offset)
        end = offset + len(got["text"])
        return got["text"] + (f"\n……（网页共 {got['total']} 字，用 offset={end} 接着读）" if end < got["total"] else "")

    def snapshot(self) -> str:
        return self._run("snapshot") or "页面上没有可以点或填的元素。"

    def scroll(self, direction="down", selector=None) -> str:
        got = self._run("scroll", direction=direction, **({"selector": selector} if selector else {}))
        at, end = got["at"], got["end"]
        where = "，这里没有可滚动的内容" if not end else "，已经到底了" if at >= end - 1 else "，在最上面" if at <= 0 else ""
        return f"现在在 {at} / {end} 像素{where}"

    def back(self) -> str:
        return self._run("back")

    def screenshot(self) -> bytes:
        return _png(self._run("screenshot"))

    def click(self, selector=None, *, x=None, y=None):
        if selector is None and all(type(v) in (float, int) and math.isfinite(v) for v in (x, y)):
            return self._run("click", x=x, y=y)
        if isinstance(selector, str) and selector and x is None and y is None:
            return self._run("click", selector=selector)
        raise ValueError("请指定 CSS 选择器或一对坐标")

    def type(self, selector=None, text=None):
        if not (selector is None or isinstance(selector, str) and selector) or not isinstance(text, str):
            raise ValueError("请指定文字，选择器可以不填")
        got = self._run("type", text=text, **({"selector": selector} if selector else {}))
        return {"same": f"已填入 {len(text)} 字，核对一致",
                "different": f"发出了 {len(text)} 字，但输入框里的内容对不上（网页可能改了格式或限制了长度），请截图确认"
                }.get(got, f"发出了 {len(text)} 字，这个编辑器读不出内容、没法核对，请截图确认")

    def press(self, key: str):
        if not isinstance(key, str) or not key:
            raise ValueError("请指定按键")
        return self._run("press", key=key)

    def wait_for(self, selector=None, *, text=None, timeout=15):
        if isinstance(selector, str) and selector and text is None:
            return self._run("wait_for", timeout=timeout, selector=selector)
        if isinstance(text, str) and text and selector is None:
            return self._run("wait_for", timeout=timeout, text=text)
        raise ValueError("请指定选择器或文字")
