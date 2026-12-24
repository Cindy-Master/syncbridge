"""手机端：手机经中转服务器操作这台电脑上的同桥。

电脑主动连出去，不对外开端口。手机和电脑之间端到端加密，中转（relay/mobile_relay.py）只转交密文：
  - 每台手机一把 256 位密钥，装在绑定二维码里；第一次连上就在加密通道里换新，二维码随即作废；
  - 每次连接用临时密钥（P-256 ECDH）和这把密钥一起算出会话密钥，双方都要证明自己有密钥；
  - 正文用 AES-256-GCM，编号只增不减，重放、改动、乱序都会被拒收。

手机上的页面就是电脑上的页面。手机发来的请求由这里转给本机后台，几件只能在电脑前做的事除外。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import urlsplit

HELLO, WELCOME, DATA, RESET = 1, 2, 3, 4
CHUNK = 200_000                 # 一帧最多装多少明文
MESSAGE_LIMIT = 48 * 1024 * 1024
PAIR_SECONDS = 600
MAX_SESSIONS = 4                # 每台手机最多同时留几个会话
MAX_REQUESTS = 40               # 每个会话最多同时处理几个请求
# 退出后手机就再也连不上；选文件夹的窗口会弹在电脑屏幕上；丢了的手机不能给别的手机开门。
BLOCKED = {"/api/quit": "不能从手机退出同桥，退出后手机就连不上了",
           "/api/pick": "选文件夹的窗口只能在电脑上开，请直接填路径"}


class MobileError(ValueError):
    """能直接给用户看的说明。"""


def host_token(relay_token: str) -> str:
    """电脑连手机中转用的口令，由同步中转的口令派生。服务器安装脚本按同一算法算。"""
    return hashlib.sha256(b"sb-mobile-host:" + relay_token.encode()).hexdigest()


def hkdf(key: bytes, info: bytes, salt: bytes = b"") -> bytes:
    prk = hmac.digest(salt or bytes(32), key, "sha256")
    return hmac.digest(prk, info + b"\x01", "sha256")


def access_token(psk: bytes) -> str:
    return hkdf(psk, b"sbm1 relay").hex()


def _mac(psk: bytes, label: bytes, *parts: bytes) -> bytes:
    return hmac.digest(hkdf(psk, b"sbm1 auth"), label + b"".join(parts), "sha256")


def pack(frames) -> bytes:
    return b"".join(struct.pack("!I", len(f)) + f for f in frames)


class Session:
    """握手完成后的一条加密通道，电脑和测试里的假手机共用。"""

    def __init__(self, sid: bytes, send_key: bytes, recv_key: bytes):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.sid = sid
        self._out, self._in = AESGCM(send_key), AESGCM(recv_key)
        self._sent = self._received = 0
        self._parts, self._size = {}, 0

    def seal(self, plain: bytes) -> bytes:
        self._sent += 1
        head = bytes([DATA]) + self.sid + struct.pack("!Q", self._sent)
        return head + self._out.encrypt(bytes(4) + head[9:], plain, head)

    def open(self, frame: bytes) -> bytes | None:
        """重复的帧返回 None；中间缺了、被改过就抛 ValueError，整条通道作废。"""
        number, = struct.unpack("!Q", frame[9:17])
        if number <= self._received:
            return None
        if number != self._received + 1:
            raise ValueError("中间少了数据")
        try:
            plain = self._in.decrypt(bytes(4) + frame[9:17], frame[17:], frame[:17])
        except Exception:
            raise ValueError("密文不对") from None
        self._received = number
        return plain

    def split(self, number: int, head: dict, body: bytes = b"") -> list[bytes]:
        if len(body) > 1024:
            small = zlib.compress(body, 6)
            if len(small) < len(body):
                head, body = {**head, "z": len(body)}, small
        raw = json.dumps(head, ensure_ascii=False).encode() + b"\n" + body
        pieces = [raw[i:i + CHUNK] for i in range(0, len(raw), CHUNK)]
        return [struct.pack("!BI", i == len(pieces) - 1, number) + p for i, p in enumerate(pieces)]

    def join(self, plain: bytes):
        """拼回一条消息：没收齐返回 None，收齐返回 (头, 正文)。"""
        last, number = struct.unpack_from("!BI", plain)
        self._parts.setdefault(number, []).append(plain[5:])
        self._size += len(plain)
        if self._size > MESSAGE_LIMIT:
            raise ValueError("消息太大")
        if not last:
            return None
        raw = b"".join(self._parts.pop(number))
        self._size = sum(len(p) for ps in self._parts.values() for p in ps)
        head, _, body = raw.partition(b"\n")
        head = json.loads(head)
        if "z" in head:
            engine = zlib.decompressobj()
            body = engine.decompress(body, MESSAGE_LIMIT)
            if engine.unconsumed_tail:
                raise ValueError("消息太大")
        return head, body


def _point(key):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def _agree(key, point: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric import ec
    return key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point))


def _session(sid, shared, psk, transcript, host: bool) -> Session:
    salt = hashlib.sha256(transcript).digest()
    up, down = (hkdf(shared + psk, b"sbm1 " + way, salt) for way in (b"phone-to-pc", b"pc-to-phone"))
    return Session(sid, down, up) if host else Session(sid, up, down)


def hello(psk: bytes, ids: bytes):
    """手机发起。返回 (要发的帧, 收到回应后用的函数)。"""
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    body = bytes([HELLO]) + secrets.token_bytes(32) + _point(key)
    first = body + _mac(psk, b"hello", ids, body)

    def finish(frame: bytes) -> Session:
        body, tag = frame[:-32], frame[-32:]
        if (len(frame) != 1 + 32 + 32 + 65 + 8 + 32 or body[1:33] != first[1:33]
                or not hmac.compare_digest(tag, _mac(psk, b"welcome", ids, first, body))):
            raise ValueError("对方没有证明自己有密钥")
        return _session(body[130:138], _agree(key, body[65:130]), psk, first + frame, False)

    return first, finish


def welcome(psk: bytes, ids: bytes, first: bytes):
    """电脑回应。返回 (要发的帧, 会话)；对方没有密钥时返回 None。"""
    from cryptography.hazmat.primitives.asymmetric import ec
    if len(first) != 1 + 32 + 65 + 32 or not hmac.compare_digest(first[-32:], _mac(psk, b"hello", ids, first[:-32])):
        return None
    key = ec.generate_private_key(ec.SECP256R1())
    sid = secrets.token_bytes(8)
    try:
        shared = _agree(key, first[33:98])
    except ValueError:
        return None
    body = bytes([WELCOME]) + first[1:33] + secrets.token_bytes(32) + _point(key) + sid
    frame = body + _mac(psk, b"welcome", ids, first, body)
    return frame, _session(sid, shared, psk, first + frame, True)


class Wire:
    """到中转的一条 HTTP 长连接。直连，不走系统代理。"""

    def __init__(self, url: str, headers: dict, timeout: float):
        self.url, self.headers, self.timeout = urlsplit(url), headers, timeout
        self.conn = None

    def post(self, path: str, body: bytes = b"") -> tuple[int, bytes, str]:
        for attempt in (0, 1):
            fresh = self.conn is None
            if fresh:
                kind = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
                extra = {"context": ssl.create_default_context()} if self.url.scheme == "https" else {}
                self.conn = kind(self.url.hostname, self.url.port, timeout=self.timeout, **extra)
            try:
                self.conn.request("POST", self.url.path.rstrip("/") + path, body, self.headers)
                response = self.conn.getresponse()
                return response.status, response.read(), response.headers.get("X-Host", "")
            except (OSError, http.client.HTTPException):
                self.close()
                if fresh or attempt:      # 闲置久了被对方关掉的旧连接，换一条再试一次
                    raise
        raise OSError("连不上中转")

    def close(self):
        conn, self.conn = self.conn, None
        if conn:
            try:
                if conn.sock:             # 叫醒正卡在读上的线程
                    conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()


class Peer:
    """电脑这边的一条手机会话：排队发送、处理请求。"""

    def __init__(self, owner, dev: str, session: Session):
        self.owner, self.dev, self.session = owner, dev, session
        self.out = queue.Queue()
        self.active = self.closed = self.notify = False
        self.kind = "phone"         # 对面是手机，还是另一台电脑上的同桥（sb/remote.py）
        self.calls, self.lock, self.number = {}, threading.Lock(), 0
        self.used = time.monotonic()
        threading.Thread(target=self._send_loop, daemon=True).start()

    def send(self, head, body=b""):
        with self.lock:
            self.number += 1
            number = self.number
        for piece in self.session.split(number, head, body):
            self.out.put(piece)

    def close(self):
        self.closed = True
        self.out.put(None)
        with self.lock:
            calls = list(self.calls.values())
        for conn in calls:
            _abort(conn)

    def _send_loop(self):
        wire = self.owner.wire(30)
        try:
            while not self.closed:
                piece = self.out.get()
                frames, size = [], 0
                while piece is not None:
                    frames.append(self.session.seal(piece))
                    size += len(piece)
                    if size >= 1_000_000:
                        break
                    try:
                        piece = self.out.get_nowait()
                    except queue.Empty:
                        break
                if piece is None and not frames:
                    return
                raw, end = pack(frames), time.monotonic() + 40
                while not self.closed:
                    try:
                        status = wire.post("/host/send?d=" + self.dev, raw)[0]
                    except (OSError, http.client.HTTPException):
                        status = 0
                    if status == 204:
                        break
                    # 409：中转重启过，等收信线程重新登记
                    if status not in (0, 409, 502, 503, 504) or time.monotonic() > end:
                        return
                    time.sleep(1)
        finally:
            wire.close()
            self.owner.drop(self)

    # ---------- 手机发来的消息 ----------
    def handle(self, head, body):
        kind = head.get("t")
        if kind == "req":
            with self.lock:
                full = len(self.calls) >= MAX_REQUESTS
            if full:
                return self.send({"t": "res", "i": head["i"], "s": 503, "c": "application/json"},
                                 b'{"error":"\xe5\x90\x8c\xe6\x97\xb6\xe7\x9a\x84\xe8\xaf\xb7\xe6\xb1\x82\xe5\xa4\xaa\xe5\xa4\x9a"}')
            if head.get("a") == 1:          # 对方要回执：收齐了、还没交给本机之前先说一声，它好知道卡在哪一段
                self.send({"t": "got", "i": head.get("i")})
            threading.Thread(target=self._request, args=(head, body), daemon=True).start()
        elif kind == "cancel":
            with self.lock:
                conn = self.calls.pop(head.get("i"), None)      # 结果不再送回；长轮询最多再挂二十几秒自己结束
            if conn:
                _abort(conn)
        elif kind == "ping":
            n = head.get("n")               # 带了编号就原样带回，对方好算这一趟来回用了多久；True 也算 int，不认
            self.send({"t": "pong", "n": n} if type(n) is int else {"t": "pong"})
        elif kind == "about":
            self.notify = head.get("notify") is True
            self.kind = "pc" if head.get("kind") == "pc" else "phone"
            self.owner.named(self.dev, str(head.get("name") or ""))
        elif kind == "rekeyed":
            self.owner.rekeyed(self.dev)

    def _request(self, head, body):
        number, method, path = head.get("i"), head.get("m"), head.get("p")
        problem = _refuse(method, path)
        if problem:
            return self.send({"t": "res", "i": number, "s": 403, "c": "application/json"},
                             json.dumps({"error": problem}, ensure_ascii=False).encode())
        conn = http.client.HTTPConnection("127.0.0.1", self.owner.port, timeout=660)
        with self.lock:
            self.calls[number] = conn
        try:
            headers = {"X-SB-Token": self.owner.token, "X-SB-Mobile": self.dev, "X-SB-Client": self.kind}
            if method == "POST":
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body if method == "POST" else None, headers)
            response = conn.getresponse()
            data = response.read()
            if number not in self.calls:
                return
            self.send({"t": "res", "i": number, "s": response.status, "c": response.headers.get("Content-Type", "")}, data)
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            if number in self.calls:
                self.send({"t": "res", "i": number, "s": 502, "c": "application/json"},
                          json.dumps({"error": "电脑上的同桥没有回应"}, ensure_ascii=False).encode())
        finally:
            with self.lock:
                self.calls.pop(number, None)
            conn.close()


def _abort(conn):
    try:
        if conn.sock:
            conn.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _refuse(method, path) -> str:
    if method not in ("GET", "POST") or not isinstance(path, str) or not re.fullmatch(r"/[\x21-\x7e]*", path) or path.startswith("//"):
        return "请求不对"
    # 后台按 urlparse 后的路径分派，这里用同一种切法，免得两边理解不同。
    plain = urlsplit(path).path
    if plain.startswith("/api/mobile"):
        return "绑定手机只能在电脑上操作"
    return BLOCKED.get(plain, "")


class Mobile:
    def __init__(self, state: Path, port: int, token: str, relay_token, desk, say=lambda *_: None):
        self.path = Path(state) / "mobile.json"
        self.port, self.token = port, token
        self._relay_token, self._desk, self.say = relay_token, desk, say
        self.lock = threading.RLock()
        self.peers: dict[bytes, Peer] = {}
        self.pending = None                      # 还没扫的二维码：{id, psk, until}
        self.status, self.problem = "off", ""
        self._wires, self._generation, self._closed = set(), 0, False
        try:
            self.cfg = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            self.cfg = {}
        self.cfg.setdefault("url", "")
        self.cfg.setdefault("on", False)
        self.cfg.setdefault("room", secrets.token_hex(16))
        self.cfg.setdefault("devices", {})

    # ---------- 设置（只给电脑上的页面） ----------
    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.path)

    def view(self) -> dict:
        with self.lock:
            online = {p.dev for p in self.peers.values() if p.active}
            if self.pending and time.time() > self.pending["until"]:
                self._forget_pending()
            return {"url": self.cfg["url"], "on": self.cfg["on"], "status": self.status, "problem": self.problem,
                    "relay": bool(self._relay_token()), "pending": bool(self.pending),
                    "devices": [{"id": d, "name": v["name"], "created": v["created"], "last": v.get("last"),
                                 "online": d in online} for d, v in self.cfg["devices"].items()]}

    def configure(self, url: str, on: bool) -> dict:
        url = url.strip().rstrip("/")
        parts = urlsplit(url)
        local = parts.scheme == "http" and parts.hostname == "127.0.0.1"
        if url and (not (parts.scheme == "https" or local) or not parts.hostname or parts.username is not None
                    or parts.query or parts.fragment or not re.fullmatch(r"[\x21-\x7e]+", url)):
            raise MobileError("手机中转地址要以 https:// 开头，例如 https://你的域名/sbm")
        if on:
            if not url:
                raise MobileError("先填手机中转地址")
            if not self._relay_token():
                raise MobileError("先在「同步 → 连接」里填好中转服务器的口令，手机端用同一个")
            try:
                import cryptography  # noqa: F401
            except ImportError:
                raise MobileError("缺少加密组件：运行 python -m pip install --user cryptography segno") from None
        with self.lock:
            self.cfg.update(url=url, on=on)
            self._save()
        self.restart()
        return self.view()

    def add(self) -> dict:
        """生成一张十分钟内有效、只能用一次的绑定二维码。"""
        with self.lock:
            if not self.cfg["on"]:
                raise MobileError("先打开手机端")
            try:
                import segno
            except ImportError:
                raise MobileError("缺少二维码组件：运行 python -m pip install --user segno") from None
            psk = secrets.token_bytes(32)
            self.pending = {"id": secrets.token_hex(16), "psk": psk.hex(), "until": time.time() + PAIR_SECONDS}
            code = "SBM1." + base64.urlsafe_b64encode(json.dumps(
                {"u": self.cfg["url"], "r": self.cfg["room"], "d": self.pending["id"], "k": psk.hex()},
                separators=(",", ":")).encode()).decode().rstrip("=")
            until = self.pending["until"]
        self._register()
        return {"code": code, "svg": segno.make(code, error="m").svg_inline(scale=5, border=3, dark="#000", light="#fff"),
                "until": until}

    def cancel(self) -> dict:
        with self.lock:
            self._forget_pending()
        self._register(quiet=True)
        return self.view()

    def remove(self, dev: str) -> dict:
        with self.lock:
            if self.cfg["devices"].pop(dev, None) is None:
                raise MobileError("没有这台手机")
            self._save()
        self._kick(dev)
        self._register(quiet=True)
        return self.view()

    def _forget_pending(self):
        dev, self.pending = (self.pending or {}).get("id"), None
        if dev:
            self._kick(dev)

    def _kick(self, dev):
        for peer in [p for p in list(self.peers.values()) if p.dev == dev]:
            peer.close()

    # ---------- 密钥 ----------
    def _keys(self, dev) -> list[bytes]:
        with self.lock:
            entry = self.cfg["devices"].get(dev)
            if entry:
                return [bytes.fromhex(entry[k]) for k in ("next", "psk") if entry.get(k)]
            if self.pending and self.pending["id"] == dev and time.time() < self.pending["until"]:
                return [bytes.fromhex(self.pending["psk"])]
            return []

    def _connected(self, peer: Peer, psk: bytes):
        """第一帧能解开，说明对方真有密钥。刚扫码的登记下来并换新密钥。"""
        fresh = None
        with self.lock:
            entry = self.cfg["devices"].get(peer.dev)
            if entry is None:
                if not self.pending or self.pending["id"] != peer.dev:
                    return peer.close()
                entry = self.cfg["devices"][peer.dev] = {"name": "手机", "psk": self.pending["psk"], "created": time.time()}
                self.pending = None
            if entry.get("next") == psk.hex():
                entry["psk"] = entry.pop("next")
                entry["fresh"] = True
            elif not entry.get("fresh"):
                fresh = entry.setdefault("next", secrets.token_hex(32))
            entry["last"] = time.time()
            self._save()
        self.say("手机已连上：" + entry["name"])
        self._register(quiet=True)               # 先让中转认得新口令，再告诉手机换
        if fresh:
            peer.send({"t": "rekey", "k": fresh})

    def rekeyed(self, dev):
        with self.lock:
            entry = self.cfg["devices"].get(dev)
            if entry and entry.get("next"):
                entry["psk"], entry["fresh"] = entry.pop("next"), True
                self._save()
        self._register(quiet=True)

    def named(self, dev, name):
        name = re.sub(r"[\x00-\x1f<>]", "", name).strip()[:40]
        with self.lock:
            entry = self.cfg["devices"].get(dev)
            if entry and name and entry["name"] != name:
                entry["name"] = name
                self._save()

    # ---------- 连接 ----------
    def wire(self, timeout) -> Wire:
        with self.lock:
            wire = Wire(self.cfg["url"], {"Authorization": "Bearer " + host_token(self._relay_token()),
                                          "X-Room": self.cfg["room"], "Content-Type": "application/octet-stream"}, timeout)
            self._wires = {w for w in self._wires if w.conn} | {wire}
            return wire

    def _register(self, quiet=False):
        with self.lock:
            devices = {d: [bytes.fromhex(v[k]) for k in ("psk", "next") if v.get(k)] for d, v in self.cfg["devices"].items()}
            if self.pending:
                devices[self.pending["id"]] = [bytes.fromhex(self.pending["psk"])]
        body = json.dumps({d: [hashlib.sha256(access_token(k).encode()).hexdigest() for k in keys]
                           for d, keys in devices.items()}).encode()
        wire = self.wire(15)
        try:
            status = wire.post("/host/register", body)[0]
        except (OSError, http.client.HTTPException) as e:
            if quiet:
                return 0
            raise MobileError("连不上手机中转：" + (getattr(e, "strerror", None) or type(e).__name__)) from None
        finally:
            wire.close()
        if status != 204 and not quiet:
            raise MobileError({403: "手机中转拒绝了口令，检查它和同步中转是不是同一台服务器",
                               404: "这个地址上没有手机中转"}.get(status, f"手机中转回应异常（{status}）"))
        return status

    def start(self):
        self.restart()
        threading.Thread(target=self._watch, daemon=True).start()

    def restart(self):
        with self.lock:
            self._generation += 1
            generation, on = self._generation, self.cfg["on"] and not self._closed
            wires, self._wires = self._wires, set()
            peers = list(self.peers.values())
            self.status, self.problem = ("connecting" if on else "off"), ""
        for peer in peers:
            peer.close()
        for wire in wires:
            wire.close()
        if on:
            threading.Thread(target=self._receive, args=(generation,), daemon=True).start()

    def close(self):
        self._closed = True
        self.restart()

    def drop(self, peer):
        peer.closed = True
        with self.lock:
            self.peers.pop(peer.session.sid, None)

    def _receive(self, generation):
        wire, ack, registered, delay = self.wire(60), 0, False, 1
        try:
            while self._generation == generation:
                try:
                    if not registered:
                        self._register()
                        registered = True
                        if self._generation == generation:
                            self.status, self.problem = "online", ""
                    status, raw, _ = wire.post(f"/host/recv?ack={ack}")
                    if status == 409:            # 中转重启过
                        registered = False
                        continue
                    if status != 200:
                        raise MobileError(f"手机中转回应异常（{status}）")
                except (OSError, http.client.HTTPException, MobileError) as e:
                    if self._generation != generation:
                        return
                    registered = False
                    self.status, self.problem = "error", str(e) if isinstance(e, MobileError) else "和手机中转断开了，正在重连"
                    time.sleep(delay)
                    delay = min(30, delay * 2)
                    continue
                at, delay = 0, 1
                while at < len(raw):
                    dev, (ack, size) = raw[at:at + 16].hex(), struct.unpack_from("!QI", raw, at + 16)
                    frame, at = raw[at + 28:at + 28 + size], at + 28 + size
                    try:
                        self._frame(dev, frame)
                    except Exception:            # 一帧坏数据不能弄停收信
                        self._kick_session(frame)
        finally:
            wire.close()

    def _kick_session(self, frame):
        peer = self.peers.get(frame[1:9])
        if peer:
            peer.close()

    def _frame(self, dev, frame):
        if frame[0] == HELLO:
            ids = bytes.fromhex(self.cfg["room"] + dev)
            for psk in self._keys(dev):
                answer = welcome(psk, ids, frame)
                if answer:
                    break
            else:
                return
            peer = Peer(self, dev, answer[1])
            peer.psk = psk
            with self.lock:
                mine = sorted((p for p in self.peers.values() if p.dev == dev), key=lambda p: (p.active, p.used))
                self.peers[answer[1].sid] = peer
            for old in mine[:max(0, len(mine) - MAX_SESSIONS + 1)]:
                old.close()
            return self._post(dev, answer[0])
        if frame[0] != DATA or len(frame) < 33:
            return
        peer = self.peers.get(frame[1:9])
        if not peer or peer.dev != dev or peer.closed:
            return self._post(dev, bytes([RESET]) + frame[1:9])     # 电脑这边重启过，让手机重新握手
        plain = peer.session.open(frame)
        if plain is None:
            return
        peer.used = time.monotonic()
        if not peer.active:
            peer.active = True
            self._connected(peer, peer.psk)
        message = peer.session.join(plain)
        if message:
            peer.handle(*message)

    def _post(self, dev, frame):
        def go():
            wire = self.wire(15)
            try:
                wire.post("/host/send?d=" + dev, pack([frame]))
            except (OSError, http.client.HTTPException):
                pass                              # 手机等不到回应会自己再来
            finally:
                wire.close()
        threading.Thread(target=go, daemon=True).start()

    # ---------- 通知 ----------
    def _watch(self):
        """每两秒：绑定码到期就让中转不再认它（手机那边会得到明确的「过期」）；
        有手机要通知时，看哪些对话要确认、哪些刚做完。"""
        before = None
        while not self._closed:
            time.sleep(2)
            with self.lock:
                expired = bool(self.pending) and time.time() > self.pending["until"]
                if expired:
                    self._forget_pending()
            if expired:
                self._register(quiet=True)
            with self.lock:
                peers = [p for p in self.peers.values() if p.active and p.notify and not p.closed]
            desk = self._desk()
            if not peers or desk is None:
                before = None
                continue
            try:
                now = {t["id"]: (bool(t["running"]), bool(t["waiting"]), t["title"] or "未命名对话") for t in desk.threads()}
            except Exception:
                continue
            for note in notes(before, now) if before is not None else ():
                for peer in peers:
                    peer.send({"t": "note", **note})
            before = now


def notes(before, now):
    out = []
    for tid, (running, waiting, title) in now.items():
        was_running, was_waiting, _ = before.get(tid, (False, False, ""))
        if waiting and not was_waiting:
            out.append({"thread": tid, "title": title, "text": "等你确认"})
        elif was_running and not running and not waiting:
            out.append({"thread": tid, "title": title, "text": "这一轮结束了"})
    return out
