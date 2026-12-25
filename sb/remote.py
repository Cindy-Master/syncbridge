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
import socket
import ssl
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import mobile as M

OFF, CONNECTING, ONLINE, PC_OFFLINE, ERROR, REVOKED = "off", "connecting", "online", "pc_offline", "error", "revoked"
WHY = {OFF: "还没开始连接", CONNECTING: "正在连接另一台电脑…",
       PC_OFFLINE: "另一台电脑上的同桥没在运行，或者没打开手机端", ERROR: "连不上中转服务器，正在重试…",
       REVOKED: "绑定已经失效：在另一台电脑上被解除了，或者绑定码过期前没连上。要继续用需要重新绑定"}
COOKIE = "sbr"
# 快慢的三档和手机端、页面用的是同一组数：一来一回不到 0.8 秒算好，再往上算慢；问出去 5 秒没人应也算慢
SLOW_MS, STUCK_MS = 800, 5000
RELAY_EVERY, HOST_EVERY = 10, 15        # 窗口开着时，隔几秒探一次中转、隔几秒问一声另一台电脑
PING_GIVE_UP = 20.0             # 问另一台电脑一声，这么多秒没应就不等这一个了
PROBE_GAP = 1.5                 # 「重新检测」连着点：这么多秒里只真去量一次
FORE_SECONDS = 30               # 页面多久没来问连接状况，就当窗口没人看了
STAGES = ("sent", "relay", "host")      # 一个请求走到哪了：发出 → 中转收下 → 另一台电脑收到


class RemoteError(ValueError):
    """能直接给用户看的说明。"""


class _BadStatus(OSError):
    """中转回了个不该有的状态码（它前面的网关通着，转发程序多半没在运行）。"""

    def __init__(self, status: int):
        super().__init__(f"中转回应 {status}")
        self.status = status


def _code(e: BaseException) -> str:
    """找中转没找成，是哪一种。页面按这个词决定怎么说。"""
    if isinstance(e, _BadStatus):
        return f"relay_http_{e.status}"
    if isinstance(e, socket.gaierror):
        return "dns"
    if isinstance(e, ssl.SSLError):
        return "tls"
    if isinstance(e, TimeoutError):         # socket.timeout 就是它
        return "timeout"
    if isinstance(e, ConnectionRefusedError):
        return "refused"
    return "io"


def _online() -> bool:
    """这台电脑有没有连着网。只问系统「往外有没有路」，不发任何数据（地址是专门留给写文档用的，不属于任何人）。"""
    for family, far in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((far, 9))
                return True
        except OSError:
            pass
    return False


def _now_ms() -> int:
    return int(time.time() * 1000)


def _ago(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒前"
    return f"{seconds // 60} 分钟前" if seconds < 3600 else f"{seconds // 3600} 小时前"


_RELAY_WHY = {"dns": "找不到它的地址", "timeout": "连接超时", "refused": "它拒绝了连接", "tls": "加密连接没建起来", "io": "连接中断了"}


def _why(state, step, code, host, seen, waited, ms, waiting) -> str:
    """给用户看的一句话：卡在哪、为什么。通了而且不慢就是空的。"""
    if state in (OFF, REVOKED):
        return WHY[state]
    if step == "net":
        return "这台电脑没有连上网络"
    if step == "relay":
        if not code:
            return "正在连接中转服务器…"
        if code.startswith("relay_http_"):
            number = code[11:]
            return (f"中转服务器上的转发程序没在运行（{number}）" if number in ("502", "503", "504")
                    else f"中转服务器的回应不对（{number}）")
        return f"这台电脑连不上中转服务器（{_RELAY_WHY.get(code, '连接中断了')}），正在重试…"
    if step == "host":
        last = f"（上次在线 {_ago(seen)}）" if seen is not None else ""
        return "中转服务器通了，但另一台电脑没有连上来：它没开机、同桥没在运行、没打开手机端，或者断网了" + last
    if step == "handshake":
        if host == "online":
            return f"另一台电脑在线，正在建立加密连接（已等 {waited} 秒）"
        return f"中转服务器通了，正在等另一台电脑回应（已等 {waited} 秒）"
    if code == "slow":
        if waiting > STUCK_MS and (ms is None or waiting > ms):
            return f"网络慢，另一台电脑已经 {waiting // 1000} 秒没有回应"
        return f"网络慢，往返 {ms / 1000:.1f} 秒"
    return ""


class _Wire(M.Wire):
    """和中转说话的一条连接。在原来的基础上多三样：记下中转说「另一台电脑几秒前来过」、能发不带内容的探测、关掉以后不再重连。"""
    seen = None                 # 最近一次回应里的 X-Host-Seen（取信、发信的回应都可能带）；旧中转没有这个头，就是 None
    off = False

    def _ask(self, method: str, path: str, body=None, again=True):
        for attempt in (0, 1):
            if self.off:
                raise OSError("这条连接已经关了")
            fresh = self.conn is None
            if fresh:
                kind = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
                extra = {"context": ssl.create_default_context()} if self.url.scheme == "https" else {}
                self.conn = kind(self.url.hostname, self.url.port, timeout=self.timeout, **extra)
            conn = self.conn    # 别的线程可能随时把它关掉（叫醒卡在读上的这一个）：拿稳了再用
            try:
                conn.request(method, self.url.path.rstrip("/") + path, body, self.headers)
                response = conn.getresponse()
                data, seen = response.read(), response.headers.get("X-Host-Seen", "")
                self.seen = int(seen) if seen.isascii() and seen.isdigit() and len(seen) < 10 else None
                return response.status, data, response.headers.get("X-Host", "")
            except (OSError, http.client.HTTPException) as e:
                self.close()
                # 闲置久了被对方关掉的旧连接，换一条再试一次；探测时超时就是超时，不再多等一轮
                if fresh or attempt or (not again and isinstance(e, TimeoutError)):
                    raise
        raise OSError("连不上中转")

    def post(self, path: str, body: bytes = b"") -> tuple[int, bytes, str]:
        return self._ask("POST", path, body)

    def get(self, path: str) -> int:
        return self._ask("GET", path, again=False)[0]

    def shut(self):
        self.off = True
        self.close()


def _in_order(tell):
    """一个请求的阶段只往前报、每个只报一次：「对方收到了」可能比「中转收下了」先到（来回各走各的连接）。"""
    lock, at = threading.Lock(), [0]

    def step(stage):
        rank = STAGES.index(stage)
        with lock:
            if rank <= at[0]:
                return
            at[0] = rank
            try:
                tell(stage)
            except Exception:       # 回报出了错不能弄停收信
                pass
    return step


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
        self._send_wire = self._recv_wire = self._ping_wire = None
        self._rewire = False            # 换过密钥：收信的那条连接也要换成新口令
        # ---- 连得怎么样（health）：卡在哪一步、为什么、快慢。下面这些都在 _lock 里读写 ----
        self._loopback = urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")
        self._step, self._code, self._since = "relay", "", _now_ms()
        self._relay_err = ""            # 最近一次找中转没找成的原因；通了就清空
        # 中转怎么说另一台电脑：None 还没问到 / "unknown" 不认识它 / "silent" 好久没来 / "maybe" 收下了我们的问候 / "online"
        self._host = None
        self._relay_ms = self._host_ms = self._host_seen = None
        self._ok_at = 0
        self._ping, self._ping_n, self._pinged_at = None, 0, 0.0    # 问出去还没应的那一声：[编号, 发出的时刻]
        self._wait_from = None          # 头一声没人应的是什么时候问的；对方发来任何东西才清掉（中间换了几声都不重算）
        self._stages: dict[int, object] = {}                        # 请求编号 → 报阶段的函数
        self._fore = self._probe = False
        self._probed_at = -1e9
        self._watcher = None
        self._poke, self._wake = threading.Event(), threading.Event()

    # ---------- 开关 ----------
    def start(self):
        with self._lock:
            if self._running:
                return
            self._running, self.state = True, CONNECTING
        threading.Thread(target=self._receive, daemon=True, name="sb-remote-recv").start()
        if self._fore:
            self._watch_start()

    def stop(self):
        with self._lock:
            self._running = False
            wires, self._wires = {*self._wires, self._send_wire, self._recv_wire, self._ping_wire} - {None}, set()
            watcher = self._watcher
        self._reset()
        for wire in wires:
            wire.shut()
        self._poke.set()
        self._wake.set()
        if watcher and watcher is not threading.current_thread():
            watcher.join(7)             # 它最多卡在一次 5 秒的探测上；连接已经关了，一般立刻就退
        if self.state != REVOKED:
            self.state = OFF

    def _wire(self, timeout, plain=False):
        wire = _Wire(self.url, {} if plain else {
            "X-Room": self.room, "X-Dev": self.dev, "Content-Type": "application/octet-stream",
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
            self._ping = self._host_ms = self._wait_from = None
            self._judge()
        for box in waiting:
            box.put(None)

    def _revoked(self):
        with self._lock:
            self._running = False
        self._reset()
        self.state = REVOKED

    # ---------- 连得怎么样 ----------
    def _judge(self):
        """按手头知道的几件事定下现在卡在哪一步（从前往后第一个没过的）；粗的 state 跟着它走。"""
        with self._lock:
            if not self._running:
                return                  # 停了、被解除了：留着最后的样子
            if self._relay_err == "no_network":
                step, code, state = "net", "no_network", ERROR
            elif self._relay_err:
                step, code, state = "relay", self._relay_err, ERROR
            elif self._host is None:    # 刚启动，头一次还没试完
                step, code, state = "relay", "", CONNECTING
            elif self._host in ("unknown", "silent"):
                step, code, state = "host", "host_" + self._host, PC_OFFLINE
            elif self._session is None:
                step, code, state = "handshake", "handshake_wait", CONNECTING
            else:
                step, code, state = "ready", "", ONLINE
            if step != self._step:
                self._step, self._since = step, _now_ms()
            self._code, self.state = code, state

    def health(self) -> dict:
        """连接状况的快照，哪个线程都能问。「已经等了多久」这类数是问的这一刻现算的。"""
        with self._lock:
            now = time.monotonic()
            self._ping_expire(now)
            waiting = int((now - self._wait_from) * 1000) if self._wait_from is not None else 0
            state, step, code, host = self.state, self._step, self._code, self._host
            ms = self._host_ms if self._host_ms is not None else self._relay_ms
            if step == "ready" and state == ONLINE and ((ms is not None and ms >= SLOW_MS) or waiting > STUCK_MS):
                code = "slow"
            elif state == REVOKED:
                code = "revoked"        # step 留着最后的值，光看它会以为还通着
            out = {"state": state, "step": step, "code": code, "why": "", "relay_ms": self._relay_ms,
                   "host_ms": self._host_ms, "host_seen": self._host_seen, "ok_at": self._ok_at, "since": self._since,
                   "waiting_ms": waiting}
        out["why"] = _why(state, step, code, host, out["host_seen"], max(0, (_now_ms() - out["since"]) // 1000), ms, waiting)
        return out

    def problem(self) -> str:
        """现在为什么用不了，一句话；通着就是空的。"""
        got = self.health()
        return "" if got["state"] == ONLINE else got["why"] or WHY.get(got["state"], "还没连上另一台电脑")

    def _heard(self, host, seen=None):
        """中转回话了：它通着。顺带记下它怎么说另一台电脑。"""
        with self._lock:
            if host == "maybe":         # 只知道中转收下了问候：已经问到更准的说法就不改
                host, seen = (host, None) if self._host in (None, "unknown") else (self._host, self._host_seen)
            self._host, self._host_seen, self._relay_err = host, seen, ""
            self._judge()

    def _relay_up(self, ms=None, wake=True):
        with self._lock:
            was, self._relay_err = self._relay_err, ""
            if ms is not None:
                self._relay_ms = ms
            self._judge()
        if was and wake:
            self._wake.set()            # 收信那头可能正歇着等下一次重试：叫它现在就来

    def _relay_down(self, code: str):
        if code in ("dns", "timeout", "io") and not self._loopback and not _online():
            code = "no_network"
        with self._lock:
            was, self._relay_err = self._relay_err, code
            self._relay_ms = self._host_ms = None
            self._judge()
        return not was

    def _mark_ok(self):
        with self._lock:
            self._ok_at, self._wait_from = _now_ms(), None      # 对方有动静了：不算在干等

    def _ping_expire(self, now):
        # 这一声不等了，好再问下一声。量到的快慢留着上一次真的；「已经等了多久」接着从头一声算
        if self._ping and now - self._ping[1] > PING_GIVE_UP:
            self._ping = None

    def _ping_host(self) -> bool:
        """问另一台电脑一声，等它应：一来一回用的时间就是这条路现在的快慢。同一时刻只等一个。"""
        with self._lock:
            now = time.monotonic()
            self._ping_expire(now)
            if self._session is None or self._ping:
                return False
            self._ping_n += 1
            number = self._ping_n
            self._ping = mine = [number, now]
            self._pinged_at = now
            first = self._wait_from is None
            if first:
                self._wait_from = now

        def begin():                    # 轮到它真正发出去才开始计时：前面可能排着一个大文件
            with self._lock:
                mine[1] = time.monotonic()
                if first and self._wait_from == now:
                    self._wait_from = mine[1]
        try:                            # 对方的同桥重启过的话，这一下会换来「请重新握手」
            self._send({"t": "ping", "n": number}, begin=begin)
        except RemoteError:             # 没发出去：不算问过
            with self._lock:
                if self._ping is mine:
                    self._ping = None
                    if first:
                        self._wait_from = None
        return True

    def _ping_relay(self):
        """到中转打个来回（不带口令、不带内容）：量快慢，也早点发现连不上了。"""
        fresh = self._ping_wire is None or self._ping_wire.conn is None
        if fresh:
            self._ping_wire = self._wire(5, plain=True)
        try:
            for _ in range(2 if fresh else 1):      # 新连接的头一趟里含着建立连接的时间，不拿它当快慢
                began = time.monotonic()
                status = self._ping_wire.get("/ping")
                if status >= 500:
                    raise _BadStatus(status)
        except (OSError, http.client.HTTPException) as e:
            if self._running and self._relay_down(_code(e)):
                self._kick()
            return
        self._relay_up(int((time.monotonic() - began) * 1000))

    def _kick(self):
        """收信的那条连接可能还挂在一条已经断了的线上：弄断它，让它马上重连，不用等到一分钟超时才发现。"""
        wire = self._recv_wire
        conn = wire and wire.conn
        try:
            if conn and conn.sock:
                conn.sock.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass

    def active(self, on: bool):
        """有人正看着（窗口开着）：每 10 秒探一次中转、每 15 秒问一声另一台电脑。没人看就回到省事的节奏。"""
        with self._lock:
            self._fore = bool(on)
        if on:
            self._watch_start()

    def probe(self):
        """现在就各量一次（用户点了「重新检测」）。连着点的话，一小会儿里只真去量一次。"""
        with self._lock:
            now = time.monotonic()
            if now - self._probed_at < PROBE_GAP:
                return
            self._probed_at, self._probe = now, True
        self._watch_start()
        self._poke.set()

    def usable(self) -> bool:
        """加密通道建好了、绑定也还在：可以把窗口切过去。中转一时找不着不算——进去以后真不通，窗口里会说卡在哪。"""
        return self._session is not None and self.state != REVOKED

    def _watch_start(self):
        with self._lock:
            if not self._running or self._watcher is not None:
                return
            self._watcher = thread = threading.Thread(target=self._watch, daemon=True, name="sb-remote-watch")
        thread.start()

    def _watch(self):
        me, relay_at = threading.current_thread(), -1e9
        try:
            while True:
                self._poke.clear()
                with self._lock:
                    force, self._probe = self._probe, False
                    if not self._running or not (self._fore or force):
                        self._watcher = None    # 在锁里交班：这之后再有人要量，会另起一个
                        return
                try:
                    now = time.monotonic()
                    # 正连不上的时候问得勤一点：好了能早点知道，也早点把收信那头叫起来
                    if force or now - relay_at >= (min(3, RELAY_EVERY) if self._relay_err else RELAY_EVERY):
                        relay_at = now
                        self._ping_relay()
                    if force or time.monotonic() - self._pinged_at >= HOST_EVERY:
                        self._ping_host()       # 还没连上、或上一声还没应，就下一圈再说
                except Exception as e:          # 量一次出了意外不能把这条线带走：没了它，快慢不再更新，「重新检测」也没人理
                    print("同桥远程：量连接状况时出了错，下一圈接着量：", repr(e), file=sys.stderr)
                self._poke.wait(1)
        finally:
            with self._lock:
                if self._watcher is me:         # 不管怎么退的都交班，下次有人要量还能再起一条
                    self._watcher = None

    def _recheck(self):
        """收信失败、歇过之后，先短短探一下中转：通了就把「连不上」摘掉。
        重连后的那次取信要在中转挂二十几秒才回话，没人看着时又没有别的探测——不能让状态一直停在「连不上」等它。"""
        wire = self._wire(5, plain=True)        # 自己用一条：探测那条线可能正被另一个线程用着
        try:
            if wire.get("/ping") < 500:
                self._relay_up(wake=False)      # 收信线程自己在问，不用叫自己（叫了下一次歇就白歇了）
        except (OSError, http.client.HTTPException):
            pass                                # 还不通：接下来的取信会再报一次
        finally:
            wire.close()

    # ---------- 发 ----------
    def _send(self, head, body=b"", begin=None):
        with self._out:
            session = self._session
            if session is None:
                raise RemoteError(self.problem() or "还没连上另一台电脑")
            if begin:
                begin()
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
            wire = self._send_wire      # 这条连接只在拿着 _out 时换（发东西、换密钥都先拿它），这里拿稳了用到底
            if wire is None or wire.conn is None:
                wire = self._send_wire = self._wire(30)
            began = time.monotonic()
            try:
                status, _, said = wire.post("/dev/send", raw)
            except (OSError, http.client.HTTPException) as e:
                status = 0
                self._relay_down(_code(e))
            if status == 204:           # 小的一包顺带当一次到中转的往返来量
                self._relay_up(int((time.monotonic() - began) * 1000) if len(raw) <= 4096 else None)
                if said in ("0", "1"):  # 新中转收东西时也说那台电脑在不在（旧的不说）
                    self._heard("online" if said == "1" else "silent", wire.seen)
                return True
            if status == 403:
                self._revoked()
                return False
            if status >= 500:
                self._relay_down(f"relay_http_{status}")
            if status not in (0, 409, 502, 503, 504):
                return False
            time.sleep(1)
        return False

    def request(self, method: str, path: str, body: bytes = b"", timeout: float = 660, on_stage=None):
        """向另一台电脑上的同桥发一个请求，等它的回应：(状态码, 内容类型, 正文)。
        on_stage 给了就报这个请求走到哪了："relay" 中转收下了；"host" 另一台电脑收到了（对方是旧版就没有这一步）。"""
        box: queue.Queue = queue.Queue(1)
        tell = _in_order(on_stage) if on_stage else None
        with self._lock:
            if self._session is None:
                raise RemoteError(self.problem() or "还没连上另一台电脑")
            self._asked += 1
            number = self._asked
            self._waiting[number] = box
            if tell:
                self._stages[number] = tell
        try:
            head = {"t": "req", "i": number, "m": method, "p": path}
            if method == "POST":
                head["a"] = 1           # 请对方收到就回一声。旧版不认识这个字段，不回，照样往下走
            self._send(head, body)
            if tell:
                tell("relay")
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
                self._stages.pop(number, None)

    # ---------- 收 ----------
    def _receive(self):
        ack, backoff, host_online, finish = 0, 1.0, True, None
        wire = self._recv_wire = self._wire(60)
        while self._running:
            try:
                now = time.monotonic()
                if self._session is None and host_online and now - self._hello_at > 8:
                    first, finish = M.hello(self.psk, self.ids)
                    self._hello_at = now
                    hello_wire = self._wire(20)
                    try:
                        status, _, said = hello_wire.post("/dev/send", M.pack([first]))
                    finally:
                        hello_wire.close()
                    if status == 403:
                        return self._revoked()
                    if status == 204 and said == "0":
                        # 新中转收下问候时就说了：那台电脑登记过，但好久没来。马上说出来，不用等收信那条连接挂满二十几秒。
                        # 问候留在中转里，它一回来就能应；这期间不再重复问候（收信那边说它回来了，才重新问）
                        host_online = False
                        self._heard("silent", hello_wire.seen)
                    elif status == 204:     # 中转收下了：它通着，也认识那台电脑。旧中转不说那台在不在线，等收信那边说
                        self._heard("online" if said == "1" else "maybe", hello_wire.seen)
                elif self._session is not None and now - self._pinged_at > 45:
                    self._ping_host()       # 没人看着的时候也隔一阵问一声（有人看着时另有更勤的，见 _watch）
                if self._rewire:
                    self._rewire = False
                    wire.close()
                    wire = self._recv_wire = self._wire(60)
                status, raw, host = wire.post(f"/dev/recv?ack={ack}")
                if not self._running:
                    return
                if status == 403:
                    return self._revoked()
                if status == 409:           # 中转不认识那台电脑：它没开，或中转刚重启
                    host_online = True
                    self._heard("unknown")
                    self._reset()
                    time.sleep(3)
                    continue
                if status != 200:
                    raise _BadStatus(status)
                backoff = 1.0
                online = host != "0"
                if online and not host_online:
                    self._hello_at = 0.0
                host_online = online
                self._heard("online" if online else "silent", wire.seen)
                at = 0
                while len(raw) - at >= 12:
                    number, size = struct.unpack_from("!QI", raw, at)
                    if size < 1 or size > len(raw) - at - 12:
                        break
                    ack, frame = number, raw[at + 12:at + 12 + size]
                    at += 12 + size
                    finish = self._frame(frame, finish)
            except (OSError, http.client.HTTPException, ValueError, struct.error) as e:
                if not self._running:
                    return
                self._relay_down(_code(e))  # 一次明确的失败就说出来，不攒到第几次
                self._wake.wait(backoff)    # 歇一会儿再试；探测发现中转又通了会提前叫醒
                self._wake.clear()
                backoff = min(30.0, backoff * 2)
                if self._running:
                    self._recheck()
        wire.close()

    def _frame(self, frame: bytes, finish):
        session = self._session
        if frame[0] == M.WELCOME and session is None and finish is not None:
            try:
                fresh = finish(frame)
            except ValueError:
                return finish               # 给上一次握手的回应，不理
            with self._lock:
                self._session, self._ok_at, self._wait_from = fresh, _now_ms(), None
                if self._host in (None, "maybe"):
                    self._host = "online"   # 它回了话，当然在线
                self._judge()
            self._poke.set()                # 有人看着的话，马上量一次快慢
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
        if plain:
            self._mark_ok()                 # 解得开、编号也对：确实是另一台电脑刚发来的
        if not message:
            return finish
        head, body = message
        kind = head.get("t")
        if kind == "pong":
            with self._lock:
                ping, number = self._ping, head.get("n")
                if ping and (number is None or number == ping[0]):     # 旧版回的不带编号：反正同一时刻只等一个
                    self._ping, self._host_ms = None, max(0, int((time.monotonic() - ping[1]) * 1000))
        elif kind == "got":
            with self._lock:
                tell = self._stages.get(head["i"]) if type(head.get("i")) is int else None
            if tell:
                tell("host")
        elif kind == "res":
            with self._lock:
                box = self._waiting.pop(head.get("i"), None)
            if box:
                box.put((int(head.get("s") or 502), str(head.get("c") or ""), body))
        elif kind == "rekey" and isinstance(head.get("k"), str) and len(head["k"]) == 64:
            fresh = bytes.fromhex(head["k"])
            self.on_rekey(fresh)            # 先存好新密钥，再告诉对方「换好了」：绑定码从此作废
            # 等手上正发着的那一包发完再换：别的线程（量快慢的、页面的请求）可能正用着发信的连接。
            # 不等的话，它用旧口令建的连接会在这里清掉之后才放回去，对方一作废旧密钥，这条绑定就被当成失效了
            with self._out:
                self.psk = fresh
                self._rewire = True
                old, self._send_wire = self._send_wire, None
                if old:
                    old.close()             # 之后和中转说话要用新密钥算的口令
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
        self._side = threading.Lock()   # 管下面三样；不和 self.lock 混用，免得绑定那几秒里页面问不到状况
        self._stages: dict[str, str] = {}       # 页面给请求起的标记 → 这个请求走到哪了（见 STAGES）；请求一结束就删
        self._asked, self._idle = 0.0, None     # 页面最近一次来问连接状况的时刻；到点看还有没有人问的定时器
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
                    "problem": link.problem() if link and state != ONLINE else ""}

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

    # ---------- 连接状况（给页面：本机的设置页、切过去以后对方的页面都来问） ----------
    def health(self) -> dict | None:
        """现在连得怎么样。只是看一眼，不算「有人看着」（设置页、侧栏的切换条隔几秒就来取一次，窗口藏起来也取）。"""
        link = self.link
        return link.health() if link else None

    def _watching(self, link):
        """页面专门来问连接状况，才当窗口开着：让通道勤快点量。半分钟没人问了再回到省事的节奏。"""
        with self._side:
            self._asked = time.monotonic()
            timer = None
            if self._idle is None:
                self._idle = timer = threading.Timer(FORE_SECONDS + 1, self._rest)
                timer.daemon = True
        if timer:
            timer.start()
        link.active(True)

    def _rest(self):
        with self._side:
            left = FORE_SECONDS - (time.monotonic() - self._asked)
            self._idle = timer = threading.Timer(left + 1, self._rest) if left > 0 else None
            if timer:
                timer.daemon = True
        if timer:
            return timer.start()
        link = self.link
        if link:
            link.active(False)

    def pulse(self) -> dict:
        """页面每两秒来取的那一份：连接状况 + 在途的请求各走到哪了。里面没有密钥、口令、房间和设备编号。"""
        link = self.link
        if link:
            self._watching(link)
        health = link.health() if link else None
        with self._side:
            stages = dict(self._stages)
        return {"health": health, "stages": stages, "label": self.cfg.get("label", "")}

    def probe(self):
        link = self.link
        if link:
            link.probe()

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
            if not self.link.usable():      # 不因为状态一时不是「在线」就拦着：进去以后真不通，窗口里会一步步说卡在哪
                raise RemoteError(self.link.problem() or "还没连上另一台电脑")
            self._secret = secrets.token_urlsafe(24)
            return self._secret

    def leave(self):
        with self.lock:
            self._secret = ""

    def inside(self, cookie: str) -> bool:
        with self.lock:
            return bool(self._secret) and hmac.compare_digest(cookie or "", self._secret)

    def request(self, method: str, path: str, body: bytes = b"", tag: str = ""):
        """tag 是页面给这个请求起的标记：给了就记下它走到哪了，页面拿着标记来查（pulse）。"""
        link = self.link
        if not link:
            raise RemoteError("还没有绑定另一台电脑")
        if not tag:
            return link.request(method, path, body)
        with self._side:
            self._stages.pop(tag, None)
            self._stages[tag] = STAGES[0]
            while len(self._stages) > 64:       # 标记是页面随手起的：只留最近的这些，免得被灌满
                del self._stages[next(iter(self._stages))]

        def stage(now):
            with self._side:
                if tag in self._stages:
                    self._stages[tag] = now
        try:
            return link.request(method, path, body, on_stage=stage)
        finally:
            with self._side:
                self._stages.pop(tag, None)

    def close(self):
        if self.link:
            self.link.stop()
