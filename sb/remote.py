"""远程控制另一台电脑上的同桥。

这台电脑像手机那样，经中转服务器连到另一台电脑。协议和 sb/mobile.py 是同一套：端到端加密，中转只转交密文。
绑定也沿用手机那套：在另一台的「设置 → 手机」里生成绑定码，粘贴到这台；对方的设备列表里会多出这台电脑，随时能解除。

窗口切到「远程」以后，本机后台把窗口发来的请求全部转给对方（server.py 里的转发），窗口里显示的就是对方的页面。
本机的同桥照常运行：本机的对话、同步都不停。
"""
from __future__ import annotations

import base64
import hmac
import http.client
import json
import platform
import queue
import secrets
import struct
import threading
import time
from pathlib import Path

from . import mobile as M

OFF, CONNECTING, ONLINE, PC_OFFLINE, ERROR, REVOKED = "off", "connecting", "online", "pc_offline", "error", "revoked"
WHY = {OFF: "还没开始连接", CONNECTING: "正在连接另一台电脑…",
       PC_OFFLINE: "另一台电脑上的同桥没在运行，或者没打开手机端", ERROR: "连不上中转服务器，正在重试…",
       REVOKED: "绑定已经失效：在另一台电脑上被解除了，或者绑定码过期前没连上。要继续用需要重新绑定"}
COOKIE = "sbr"


class RemoteError(ValueError):
    """能直接给用户看的说明。"""


def parse_code(code: str) -> dict:
    """绑定码和手机扫的二维码是同一个东西：SBM1.<网址、房间、设备编号、密钥>。"""
    code = "".join(str(code or "").split())
    if not code.startswith("SBM1."):
        raise RemoteError("这不是同桥的绑定码：到另一台电脑的「设置 → 手机」里点「绑定一台手机」，再点「复制绑定码」")
    try:
        raw = code[5:]
        info = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        url, room, dev, psk = info["u"], info["r"], info["d"], bytes.fromhex(info["k"])
        bytes.fromhex(room + dev)
    except (ValueError, KeyError, TypeError):
        raise RemoteError("绑定码不完整，请重新复制一次") from None
    if not isinstance(url, str) or not url.startswith(("https://", "http://127.0.0.1")) or len(psk) != 32:
        raise RemoteError("绑定码里的地址或密钥不对，请重新生成一张")
    return {"url": url.rstrip("/"), "room": room, "dev": dev, "psk": psk}


class Link:
    """到另一台电脑的一条加密通道：握手、断线重连、换密钥、发请求等回应。"""

    def __init__(self, url, room, dev, psk, name, on_rekey):
        self.url, self.room, self.dev, self.psk, self.name = url, room, dev, psk, name
        self.ids = bytes.fromhex(room + dev)
        self.on_rekey = on_rekey
        self.state = OFF
        self._lock, self._out = threading.RLock(), threading.Lock()
        self._session, self._hello_at = None, 0.0
        self._waiting: dict[int, queue.Queue] = {}
        self._number = self._asked = 0
        self._running = False
        self._wires = set()
        self._send_wire = None
        self._rewire = False            # 换过密钥：收信的那条连接也要换成新口令

    # ---------- 开关 ----------
    def start(self):
        with self._lock:
            if self._running:
                return
            self._running, self.state = True, CONNECTING
        threading.Thread(target=self._receive, daemon=True, name="sb-remote-recv").start()

    def stop(self):
        with self._lock:
            self._running = False
            wires, self._wires = list(self._wires), set()
        self._reset()
        for wire in wires:
            wire.close()
        if self.state != REVOKED:
            self.state = OFF

    def _wire(self, timeout):
        wire = M.Wire(self.url, {"X-Room": self.room, "X-Dev": self.dev, "Content-Type": "application/octet-stream",
                                 "Authorization": "Bearer " + M.access_token(self.psk)}, timeout)
        with self._lock:
            self._wires = {w for w in self._wires if w.conn} | {wire}
        return wire

    def _reset(self, session=None):
        """这条通道作废：没答完的请求全部算失败，下一圈重新握手。session 给了就只作废这一条（免得误伤新握好的）。"""
        with self._lock:
            if session is not None and self._session is not session:
                return
            self._session, self._hello_at = None, 0.0
            waiting, self._waiting = list(self._waiting.values()), {}
        for box in waiting:
            box.put(None)

    def _revoked(self):
        with self._lock:
            self._running = False
        self._reset()
        self.state = REVOKED

    # ---------- 发 ----------
    def _send(self, head, body=b""):
        with self._out:
            session = self._session
            if session is None:
                raise RemoteError(WHY.get(self.state, "还没连上另一台电脑"))
            self._number += 1
            batch, size = [], 0
            pieces = session.split(self._number, head, body)
            for at, piece in enumerate(pieces):
                batch.append(session.seal(piece))
                size += len(piece)
                if size >= 1_000_000 or at == len(pieces) - 1:
                    if not self._post(batch):
                        self._reset(session)
                        raise RemoteError("和另一台电脑的连接断了")
                    batch, size = [], 0

    def _post(self, frames) -> bool:
        raw = M.pack(frames)
        for _ in range(5):
            if not self._running:
                return False
            if self._send_wire is None or self._send_wire.conn is None:
                self._send_wire = self._wire(30)
            try:
                status = self._send_wire.post("/dev/send", raw)[0]
            except (OSError, http.client.HTTPException):
                status = 0
            if status == 204:
                return True
            if status == 403:
                self._revoked()
                return False
            if status not in (0, 409, 502, 503, 504):
                return False
            time.sleep(1)
        return False

    def request(self, method: str, path: str, body: bytes = b"", timeout: float = 660):
        """向另一台电脑上的同桥发一个请求，等它的回应：(状态码, 内容类型, 正文)。"""
        box: queue.Queue = queue.Queue(1)
        with self._lock:
            if self._session is None:
                raise RemoteError(WHY.get(self.state, "还没连上另一台电脑"))
            self._asked += 1
            number = self._asked
            self._waiting[number] = box
        try:
            self._send({"t": "req", "i": number, "m": method, "p": path}, body)
            try:
                got = box.get(timeout=timeout)
            except queue.Empty:
                try:
                    self._send({"t": "cancel", "i": number})
                except RemoteError:
                    pass
                raise RemoteError("另一台电脑一直没有回应") from None
            if got is None:
                raise RemoteError("和另一台电脑的连接断了")
            return got
        finally:
            with self._lock:
                self._waiting.pop(number, None)

    # ---------- 收 ----------
    def _receive(self):
        ack, ping_at, backoff, host_online, finish = 0, 0.0, 1.0, True, None
        wire = self._wire(60)
        while self._running:
            try:
                now = time.monotonic()
                if self._session is None and host_online and now - self._hello_at > 8:
                    first, finish = M.hello(self.psk, self.ids)
                    self._hello_at = now
                    hello_wire = self._wire(20)
                    try:
                        status = hello_wire.post("/dev/send", M.pack([first]))[0]
                    finally:
                        hello_wire.close()
                    if status == 403:
                        return self._revoked()
                elif self._session is not None and now - ping_at > 45:
                    ping_at = now       # 对方的同桥重启过的话，这一下会换来「请重新握手」
                    try:
                        self._send({"t": "ping"})
                    except RemoteError:
                        pass
                if self._rewire:
                    self._rewire = False
                    wire.close()
                    wire = self._wire(60)
                status, raw, host = wire.post(f"/dev/recv?ack={ack}")
                if not self._running:
                    return
                if status == 403:
                    return self._revoked()
                if status == 409:           # 中转不认识那台电脑：它没开，或中转刚重启
                    host_online = True
                    self._reset()
                    self.state = PC_OFFLINE
                    time.sleep(3)
                    continue
                if status != 200:
                    raise OSError(f"中转回应 {status}")
                backoff = 1.0
                online = host != "0"
                if online and not host_online:
                    self._hello_at = 0.0
                host_online = online
                at = 0
                while len(raw) - at >= 12:
                    number, size = struct.unpack_from("!QI", raw, at)
                    if size < 1 or size > len(raw) - at - 12:
                        break
                    ack, frame = number, raw[at + 12:at + 12 + size]
                    at += 12 + size
                    finish = self._frame(frame, finish)
                if self._session is None:
                    self.state = CONNECTING if host_online else PC_OFFLINE
                else:
                    self.state = ONLINE if host_online else PC_OFFLINE
            except (OSError, http.client.HTTPException, ValueError, struct.error):
                if not self._running:
                    return
                if self._session is None or backoff > 4:
                    self.state = ERROR
                time.sleep(backoff)
                backoff = min(30.0, backoff * 2)
        wire.close()

    def _frame(self, frame: bytes, finish):
        session = self._session
        if frame[0] == M.WELCOME and session is None and finish is not None:
            try:
                fresh = finish(frame)
            except ValueError:
                return finish               # 给上一次握手的回应，不理
            with self._lock:
                self._session = fresh
            self.state = ONLINE
            try:
                self._send({"t": "about", "name": self.name, "notify": False, "kind": "pc"})
            except RemoteError:
                pass
            return None
        if session is None or frame[1:9] != session.sid:
            return finish
        if frame[0] == M.RESET:             # 对方要求重新握手（它重启过）
            self._reset(session)
            return finish
        if frame[0] != M.DATA:
            return finish
        try:
            plain = session.open(frame)
            message = plain and session.join(plain)
        except ValueError:
            self._reset(session)
            return finish
        if not message:
            return finish
        head, body = message
        kind = head.get("t")
        if kind == "res":
            with self._lock:
                box = self._waiting.pop(head.get("i"), None)
            if box:
                box.put((int(head.get("s") or 502), str(head.get("c") or ""), body))
        elif kind == "rekey" and isinstance(head.get("k"), str) and len(head["k"]) == 64:
            fresh = bytes.fromhex(head["k"])
            self.on_rekey(fresh)            # 先存好新密钥，再告诉对方「换好了」：绑定码从此作废
            self.psk = fresh
            self._rewire = True
            if self._send_wire:
                self._send_wire.close()     # 之后和中转说话要用新密钥算的口令
                self._send_wire = None
            try:
                self._send({"t": "rekeyed"})
            except RemoteError:
                pass
        return finish


def _protect(data: bytes, *, decrypt=False) -> bytes:
    from .desk.tools_config import _dpapi
    return _dpapi(data, decrypt=decrypt)


class Remote:
    """绑定、连接、窗口在不在「远程」里。设置只给本机页面用。"""

    def __init__(self, state: Path, say=lambda *_: None):
        self.path = Path(state) / "remote.json"
        self.say = say
        self.lock = threading.RLock()
        self.link: Link | None = None
        self._secret = ""               # 窗口切到远程时发的口令（放在 Cookie 里）：有它的请求才转给对方
        try:
            self.cfg = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            self.cfg = {}
        if not isinstance(self.cfg, dict):
            self.cfg = {}
        if self.cfg.get("psk"):
            try:
                self._connect(_protect(base64.b64decode(self.cfg["psk"]), decrypt=True))
            except (OSError, ValueError, KeyError, TypeError):
                # 密钥解不开（换过 Windows 账号）或文件缺了东西：当作没绑定，重新绑。同桥照常启动
                self.cfg, self.link = {}, None

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.path)

    def _connect(self, psk: bytes):
        name = ("电脑 · " + (platform.node() or "另一台"))[:40]
        self.link = Link(self.cfg["url"], self.cfg["room"], self.cfg["dev"], psk, name, self._rekeyed)
        self.link.start()

    def _rekeyed(self, psk: bytes):
        with self.lock:
            self.cfg["psk"] = base64.b64encode(_protect(psk)).decode()
            self._save()

    # ---------- 给本机页面 ----------
    def view(self) -> dict:
        with self.lock:
            link = self.link
            state = link.state if link else OFF
            return {"paired": bool(link), "label": self.cfg.get("label", ""), "state": state,
                    "problem": "" if state == ONLINE else WHY.get(state, "") if link else ""}

    def pair(self, code: str, label: str = "") -> dict:
        info = parse_code(code)
        label = " ".join(str(label or "").split())[:30] or "另一台电脑"
        with self.lock:
            if self.link:
                raise RemoteError("这台电脑已经绑定了一台，先解除再绑新的")
            self.cfg = {"url": info["url"], "room": info["room"], "dev": info["dev"], "label": label,
                        "psk": base64.b64encode(_protect(info["psk"])).decode()}
            self._save()
            self._connect(info["psk"])
            link = self.link
        end = time.monotonic() + 12         # 等一会儿连上：绑定码只能用一次，成没成当场说清楚
        while time.monotonic() < end and link.state not in (ONLINE, REVOKED):
            time.sleep(0.2)
        return self.view()

    def unpair(self) -> dict:
        with self.lock:
            link, self.link, self.cfg, self._secret = self.link, None, {}, ""
            try:
                self.path.unlink()
            except OSError:
                pass
        if link:
            link.stop()
        return self.view()

    # ---------- 窗口切到远程 / 切回本机 ----------
    def enter(self) -> str:
        with self.lock:
            if not self.link:
                raise RemoteError("还没有绑定另一台电脑")
            if self.link.state != ONLINE:
                raise RemoteError(WHY.get(self.link.state, "还没连上另一台电脑"))
            self._secret = secrets.token_urlsafe(24)
            return self._secret

    def leave(self):
        with self.lock:
            self._secret = ""

    def inside(self, cookie: str) -> bool:
        with self.lock:
            return bool(self._secret) and hmac.compare_digest(cookie or "", self._secret)

    def request(self, method: str, path: str, body: bytes = b""):
        link = self.link
        if not link:
            raise RemoteError("还没有绑定另一台电脑")
        return link.request(method, path, body)

    def close(self):
        if self.link:
            self.link.stop()
