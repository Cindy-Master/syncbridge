#!/usr/bin/env python3
"""同桥手机中转：在手机和电脑之间转交密文。只用 Python 标准库，放在 nginx（HTTPS）后面，只听本机。

它看不到内容：手机和电脑之间另有端到端加密（见 sb/mobile.py），这里只认「谁能放、谁能取」。
  电脑  /host/register、/host/send、/host/recv   凭中转口令派生的口令
  手机  /dev/send、/dev/recv                     凭每台手机自己的口令（电脑登记的是它的摘要）
所有东西只在内存里，重启就没了，两头会自己重新连。

环境变量：SB_MOBILE_HOST_TOKEN（必填）、SB_MOBILE_PORT（默认 8843）
"""
import hashlib
import hmac
import json
import os
import re
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
BODY = 2 * 1024 * 1024          # 一次最多收这么多
BOX = 24 * 1024 * 1024          # 一个信箱最多积压这么多，超过就拒收，让两头重连
REPLY = 2 * 1024 * 1024         # 一次最多给出这么多
WAIT = 25                       # 没有新东西时最多挂起几秒
MAX_ROOMS, MAX_DEVICES, MAX_CONNECTIONS = 16, 32, 200


class Box:
    """一个方向上的信箱。对方确认收到（ack）才删，断线重取不会丢。"""

    def __init__(self):
        self.items, self.size, self.reader = [], 0, None
        self.seq = time.time_ns() // 1000      # 中转重启后编号也只会更大

    def put(self, dev, frames):
        size = sum(map(len, frames))
        if self.size + size > BOX:
            return False
        for frame in frames:
            self.seq += 1
            self.items.append((self.seq, dev, frame))
        self.size += size
        return True

    def ack(self, seq):
        keep = [i for i in self.items if i[0] > seq]
        self.items, self.size = keep, sum(len(i[2]) for i in keep)

    def batch(self):
        out, size = [], 0
        for item in self.items:
            if out and size + len(item[2]) > REPLY:
                break
            out.append(item)
            size += len(item[2])
        return out


class Room:
    def __init__(self):
        self.devices, self.host, self.boxes, self.seen = {}, Box(), {}, 0.0


class Relay:
    def __init__(self, host_token):
        if len(host_token) < 32:
            raise SystemExit("SB_MOBILE_HOST_TOKEN 太短")
        self.token = host_token.encode()
        self.rooms = {}
        self.cond = threading.Condition()
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def register(self, name, devices):
        if (not isinstance(devices, dict) or len(devices) > MAX_DEVICES or not all(
                ID.fullmatch(d) and isinstance(v, list) and 0 < len(v) <= 2
                and all(isinstance(x, str) and DIGEST.fullmatch(x) for x in v) for d, v in devices.items())):
            return 400
        with self.cond:
            if name not in self.rooms and len(self.rooms) >= MAX_ROOMS:
                stale = min(self.rooms, key=lambda n: self.rooms[n].seen)
                if time.monotonic() - self.rooms[stale].seen < 3600:
                    return 429
                del self.rooms[stale]
            room = self.rooms.setdefault(name, Room())
            room.devices = devices
            room.boxes = {d: room.boxes.get(d) or Box() for d in devices}   # 解绑的手机，信箱一起丢掉
            room.seen = time.monotonic()
            self.cond.notify_all()
        return 204

    def allowed(self, name, dev, token):
        """None：这台电脑还没来登记（没开机，或中转刚重启），手机该等着而不是当成被解绑。"""
        with self.cond:
            room = self.rooms.get(name)
            if room is None:
                return None
            digests = room.devices.get(dev, [])
        got = hashlib.sha256(token).hexdigest()
        return any([hmac.compare_digest(got, d) for d in digests])

    @staticmethod
    def host(room):
        """(电脑在不在线, 几秒前来过)。一次都没来过时秒数是 None。"""
        gap = time.monotonic() - room.seen
        return gap < WAIT + 15, (max(0, int(gap)) if room.seen else None)

    def seen(self, room):
        """给手机那头的两个头：电脑在不在线、几秒前来过。"""
        online, ago = self.host(room)
        return {"X_Host": "1" if online else "0", **({} if ago is None else {"X_Host_Seen": str(ago)})}

    def recv(self, name, dev, ack, gone):
        """dev 为 None 是电脑来取。返回 (记录, 电脑在不在线, 电脑几秒前来过)；None 表示房间或手机已经不在了。
        电脑一次都没来过时，秒数是 None。"""
        me, end = object(), time.monotonic() + WAIT
        with self.cond:
            first = True
            while True:
                room = self.rooms.get(name)
                box = room and (room.host if dev is None else room.boxes.get(dev))
                if not box:
                    return None
                if first:
                    box.ack(ack)
                    box.reader, first = me, False     # 同一头又来取，前一次就让位
                    self.cond.notify_all()
                if dev is None:
                    room.seen = time.monotonic()
                online, ago = self.host(room)
                if box.reader is not me:
                    return [], online, ago
                batch = box.batch()
                if batch or time.monotonic() >= end or gone():
                    return batch, online, ago
                self.cond.wait(min(5, max(0.05, end - time.monotonic())))


def split(raw):
    frames, at = [], 0
    while at < len(raw):
        if at + 4 > len(raw):
            return None
        size, = struct.unpack_from("!I", raw, at)
        at += 4
        if not 0 < size <= len(raw) - at:
            return None
        frames.append(raw[at:at + size])
        at += size
    return frames


def handler(relay):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "sb", ""
        timeout = 75

        def log_message(self, *args):       # 不记访问日志
            pass

        def handle(self):                   # 对方直接断开连接是常事，不用打印成错误
            try:
                super().handle()
            except (ConnectionError, TimeoutError):
                pass

        def reply(self, code, body=b"", **headers):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            for key, value in headers.items():
                self.send_header(key.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body)

        def gone(self):
            import select
            import socket
            try:
                return bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(1, socket.MSG_PEEK)
            except OSError:
                return True

        def do_POST(self):
            if not relay.slots.acquire(blocking=False):
                self.close_connection = True
                return self.reply(503)
            try:
                self.route()
            except (ConnectionError, TimeoutError):
                self.close_connection = True
            finally:
                relay.slots.release()

        def route(self):
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdigit() or int(length) > BODY:
                self.close_connection = True
                return self.reply(413)
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            room = self.headers.get("X-Room", "")
            token = self.headers.get("Authorization", "").removeprefix("Bearer ").encode()
            host = url.path.startswith("/host/")
            dev = query.get("d", [""])[0] if host else self.headers.get("X-Dev", "")
            ok = False
            if ID.fullmatch(room):
                ok = hmac.compare_digest(token, relay.token) if host else relay.allowed(room, dev, token)
            if ok is None:
                ok, refuse = False, 409
            else:
                refuse = 403
            if not ok:                       # 口令不对：内容读掉就扔，不留在内存里；不读完就断开，对方会收不到回应
                left = int(length)
                while left > 0 and (piece := self.rfile.read(min(left, 65536))):
                    left -= len(piece)
                self.close_connection = True
                return self.reply(refuse)
            raw = self.rfile.read(int(length))
            if url.path == "/host/register":
                try:
                    return self.reply(relay.register(room, json.loads(raw)))
                except ValueError:
                    return self.reply(400)
            if url.path in ("/host/send", "/dev/send"):
                frames = split(raw)
                if not frames:
                    return self.reply(400)
                with relay.cond:
                    entry = relay.rooms.get(room)
                    box = entry and (entry.boxes.get(dev) if host else entry.host)
                    if not box:
                        return self.reply(409)
                    stored = box.put(dev, frames)
                    relay.cond.notify_all()
                    seen = {} if host else relay.seen(entry)
                # 手机发东西时也告诉它电脑在不在：不然电脑关着时，它要等取信那条连接挂满二十几秒才知道
                return self.reply(204 if stored else 429, **seen)
            if url.path in ("/host/recv", "/dev/recv"):
                ack = query.get("ack", ["0"])[0]
                if not ack.isascii() or not ack.isdigit() or len(ack) > 18:
                    return self.reply(400)
                got = relay.recv(room, None if host else dev, int(ack), self.gone)
                if got is None:
                    return self.reply(409)
                batch, online, ago = got
                body = b"".join((bytes.fromhex(d) if host else b"") + struct.pack("!QI", seq, len(frame)) + frame
                                for seq, d, frame in batch)
                # 只告诉手机那头：电脑几秒前来取过。它据此分清「电脑刚掉线」和「电脑一直没开」
                seen = {} if host or ago is None else {"X_Host_Seen": str(ago)}
                return self.reply(200, body, X_Host="1" if online else "0", **seen)
            self.reply(404)

        def do_GET(self):
            self.reply(200, b"ok") if self.path == "/ping" else self.reply(404)

    return Handler


def serve(host_token, port, host="127.0.0.1"):
    server = ThreadingHTTPServer((host, port), handler(Relay(host_token)))
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    serve(os.environ.get("SB_MOBILE_HOST_TOKEN", ""), int(os.environ.get("SB_MOBILE_PORT", "8843"))).serve_forever()
