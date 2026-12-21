"""同步引擎（Syncthing）的启停与控制。

本工具不自己实现传输，而是带一份独立的 Syncthing：
  - 用自己的配置目录，不碰系统里别的 Syncthing；
  - 关掉自动发现，只用指定的中转和可选的加密存储服务器；
  - 通过它的本机接口（只监听 127.0.0.1）下指令、读状态。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import paths

# 本机回环地址绝不能走系统代理（本机代理会把 localhost 截成 502）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class EngineError(RuntimeError):
    pass


# 还没配置中转服务器时用的「哑」监听地址：只在本机回环上开一个随机端口，外面谁也连不进来。
# 不能留空——留空引擎会回退到出厂默认（监听所有网卡）。
INERT_LISTEN = "tcp://127.0.0.1:0"


def cloud_url(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host and "%" not in host:
        host = f"[{ipaddress.IPv6Address(host)}]"
    else:
        host = host.encode("idna").decode("ascii")
        if not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
                   for part in host.rstrip(".").split(".")):
            raise ValueError("无效的服务器地址")
    return f"tcp://{host}:22000"


def relay_url(host: str, port: int | str, relay_id: str = "", token: str = "") -> str:
    """拼出中转服务器地址。只有地址和端口是必填的。"""
    host = host.strip()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6
    q = {}
    if relay_id.strip():
        q["id"] = relay_id.strip()
    if token.strip():
        q["token"] = token.strip()
    url = f"relay://{host}:{int(port)}"
    if q:
        url += "/?" + urllib.parse.urlencode(q)
    return url


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Engine:
    def __init__(self, home: Path, exe: Path | None = None):
        self.home = Path(home)
        self.exe = Path(exe) if exe else paths.bin_dir() / "syncthing.exe"
        self.proc: subprocess.Popen | None = None
        self.api_key = ""
        self.gui = ""
        self._my_id = ""

    # ---------- 进程 ----------
    def _runtime_file(self) -> Path:
        return self.home / "syncbridge-runtime.json"

    def start(self, timeout: float = 60.0) -> None:
        if not self.exe.exists():
            raise EngineError(f"找不到同步引擎程序：{self.exe}")
        self.home.mkdir(parents=True, exist_ok=True)
        # 上次启动的引擎如果还活着，直接接上，不重复起
        rt = self._runtime_file()
        if rt.exists():
            try:
                old = json.loads(rt.read_text("utf-8"))
                self.api_key, self.gui = old["api_key"], old["gui"]
                self.get("/rest/system/ping", timeout=2)
                return
            except Exception:
                pass
        self._first_time_lockdown()
        self.api_key = secrets.token_hex(16)
        self.gui = f"127.0.0.1:{_free_port()}"
        env = dict(os.environ)
        env["STNODEFAULTFOLDER"] = "1"
        cmd = [
            str(self.exe), "serve",
            f"--home={self.home}",
            f"--gui-address=http://{self.gui}",
            f"--gui-apikey={self.api_key}",
            "--no-browser", "--no-restart", "--no-upgrade", "--no-port-probing",
            f"--log-file={self.home / 'engine.log'}",
        ]
        flags = 0x08000000 if os.name == "nt" else 0  # 不弹黑窗口
        self.proc = subprocess.Popen(
            cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=flags,
        )
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise EngineError(f"同步引擎启动后立刻退出了（退出码 {self.proc.returncode}），日志见 {self.home / 'engine.log'}")
            try:
                self.get("/rest/system/ping", timeout=2)
                rt.write_text(json.dumps({"api_key": self.api_key, "gui": self.gui, "pid": self.proc.pid}), "utf-8")
                return
            except Exception as e:  # 还没起来
                last = e
                time.sleep(0.4)
        raise EngineError(f"同步引擎 {timeout:.0f} 秒内没有就绪：{last}")

    def _first_time_lockdown(self) -> None:
        """第一次启动前先生成配置并锁死联网方式。
        引擎出厂默认会向公网的发现服务器报到、监听局域网端口；
        必须在它第一次真正跑起来之前就关掉，否则会有一小段时间「漏」出去。"""
        cfg = self.home / "config.xml"
        if cfg.exists():
            return
        flags = 0x08000000 if os.name == "nt" else 0
        r = subprocess.run([str(self.exe), "generate", f"--home={self.home}", "--no-port-probing"],
                           capture_output=True, text=True, creationflags=flags, timeout=120)
        if not cfg.exists():
            raise EngineError(f"生成引擎配置失败：{(r.stdout + r.stderr)[-400:]}")
        import xml.etree.ElementTree as ET
        tree = ET.parse(cfg)
        root = tree.getroot()
        opts = root.find("options")
        if opts is None:
            opts = ET.SubElement(root, "options")
        for el in list(opts.findall("listenAddress")):
            opts.remove(el)
        ET.SubElement(opts, "listenAddress").text = INERT_LISTEN
        wanted = {
            "globalAnnounceEnabled": "false", "localAnnounceEnabled": "false",
            "natEnabled": "false", "relaysEnabled": "true", "urAccepted": "-1",
            "autoUpgradeIntervalH": "0", "crashReportingEnabled": "false", "startBrowser": "false",
        }
        for k, v in wanted.items():
            el = opts.find(k)
            if el is None:
                el = ET.SubElement(opts, k)
            el.text = v
        # 出厂自带的「默认文件夹」不要
        for f in list(root.findall("folder")):
            root.remove(f)
        tree.write(cfg, encoding="utf-8", xml_declaration=True)

    def stop(self) -> None:
        try:
            self.post("/rest/system/shutdown")
        except Exception:
            pass
        if self.proc:
            try:
                self.proc.wait(timeout=15)
            except Exception:
                self.proc.kill()
        try:
            self._runtime_file().unlink()
        except OSError:
            pass
        self.proc = None

    # ---------- 本机接口 ----------
    def _req(self, method: str, path: str, body=None, timeout: float = 30, raw: bool = False):
        data = None
        headers = {"X-API-Key": self.api_key}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://{self.gui}{path}", data=data, method=method, headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                txt = r.read()
        except urllib.error.HTTPError as e:
            # 写配置时引擎的错误正文可能包含请求里的加密密码。
            sensitive = method == "PUT" and (path == "/rest/config" or path.startswith("/rest/config/folders/"))
            detail = "" if sensitive else e.read().decode("utf-8", "replace")[:300]
            raise EngineError(f"引擎拒绝了 {method} {path}：{e.code} {detail}") from None
        if raw:
            return txt
        return json.loads(txt) if txt.strip() else None

    def get(self, path, **kw):
        return self._req("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self._req("POST", path, body=body, **kw)

    def put(self, path, body=None, **kw):
        return self._req("PUT", path, body=body, **kw)

    def patch(self, path, body=None, **kw):
        return self._req("PATCH", path, body=body, **kw)

    def delete(self, path, **kw):
        return self._req("DELETE", path, **kw)

    # ---------- 身份 ----------
    def my_id(self) -> str:
        if not self._my_id:
            self._my_id = self.get("/rest/system/status")["myID"]
        return self._my_id

    # ---------- 只走中转 ----------
    def apply_relay_only(self, relay: str) -> None:
        """把引擎锁成「只通过这一台中转服务器」：
        关掉公网发现、局域网发现、打洞和端口映射，只监听中转地址。
        relay 为空时不对外监听，仍可主动连接指定的云端。"""
        opts = {
            "listenAddresses": [relay] if relay else [INERT_LISTEN],
            "globalAnnounceEnabled": False,
            "localAnnounceEnabled": False,
            "relaysEnabled": True,
            "natEnabled": False,
            "urAccepted": -1,
            "autoUpgradeIntervalH": 0,
            "crashReportingEnabled": False,
            "startBrowser": False,
            "relayReconnectIntervalM": 1,
            "reconnectionIntervalS": 20,
        }
        self.patch("/rest/config/options", opts)

    def set_peer(self, device_id: str, name: str, relay: str) -> None:
        """登记（或更新）对面那台电脑，地址固定写成中转服务器。"""
        dev = {
            "deviceID": device_id,
            "name": name,
            "addresses": [relay] if relay else ["dynamic"],
            "compression": "metadata",
            "introducer": False,
            "paused": False,
            "autoAcceptFolders": False,
        }
        self.put(f"/rest/config/devices/{device_id}", dev)

    def remove_peer(self, device_id: str) -> None:
        self.delete(f"/rest/config/devices/{device_id}")

    def peers(self) -> list[dict]:
        me = self.my_id()
        return [d for d in self.get("/rest/config/devices") if d["deviceID"] != me]

    def connections(self) -> dict:
        return self.get("/rest/system/connections").get("connections", {})

    def canonical_id(self, value: str) -> str:
        return self.get("/rest/svc/deviceid?" + urllib.parse.urlencode({"id": value})).get("id", "")

    @staticmethod
    def _cloud_share(cloud: dict) -> dict:
        if not cloud["password"]:
            raise EngineError("云端密码不能为空")
        return {"deviceID": cloud["device_id"], "encryptionPassword": cloud["password"]}

    def apply_cloud(self, cloud: dict | None, labels: dict[str, str]) -> None:
        """独立引擎里只有云端是不受信任的设备。设备和加密分享一次提交。"""
        cfg = self.get("/rest/config")
        old = {d["deviceID"] for d in cfg["devices"] if d["untrusted"]}
        if not old and not cloud:
            return
        cfg["devices"] = [d for d in cfg["devices"] if d["deviceID"] not in old]
        if cloud:
            cfg["devices"].append({
                "deviceID": cloud["device_id"], "name": "云端存储",
                "addresses": [cloud_url(cloud["host"])], "untrusted": True,
                "introducer": False, "autoAcceptFolders": False, "compression": "metadata",
            })
        for folder in cfg["folders"]:
            fid = folder["id"]
            folder["devices"] = [d for d in folder["devices"] if d["deviceID"] not in old]
            if fid in labels:
                # Syncthing 会把文件夹显示名发给对端，项目名仅在本机界面展示。
                folder["label"] = fid if cloud else labels[fid]
                if cloud:
                    folder["devices"].append(self._cloud_share(cloud))
        self.put("/rest/config", cfg)

    # ---------- 同步文件夹 ----------
    def folders(self) -> dict[str, dict]:
        return {f["id"]: f for f in self.get("/rest/config/folders")}

    def set_folder(self, folder_id: str, label: str, path: Path, peer_ids: list[str],
                   paused: bool = False, rescan_s: int = 3600, cloud: dict | None = None) -> None:
        """登记一个双向同步的文件夹。两边都是「收发」，谁改了都会传给对方。"""
        devices = [{"deviceID": self.my_id()}] + [{"deviceID": d} for d in peer_ids]
        if cloud:
            devices.append(self._cloud_share(cloud))
            label = folder_id
        cur = self.folders().get(folder_id)
        cfg = dict(cur) if cur else {}
        cfg.update({
            "id": folder_id,
            "label": label,
            "path": str(path),
            "type": "sendreceive",
            "devices": devices,
            "paused": paused,
            "fsWatcherEnabled": True,
            "fsWatcherDelayS": 5,
            "rescanIntervalS": rescan_s,
            "ignorePerms": True,
            "maxConflicts": 10,
            "markerName": ".stfolder",
        })
        self.put(f"/rest/config/folders/{folder_id}", cfg)

    def remove_folder(self, folder_id: str) -> None:
        """只是取消同步登记，磁盘上的文件一个都不删。"""
        if folder_id in self.folders():
            self.delete(f"/rest/config/folders/{folder_id}")

    def pause_folder(self, folder_id: str, paused: bool) -> None:
        self.patch(f"/rest/config/folders/{folder_id}", {"paused": paused})

    def set_ignores(self, folder_id: str, lines: list[str]) -> None:
        self.post(f"/rest/db/ignores?folder={urllib.parse.quote(folder_id)}", {"ignore": lines})

    def get_ignores(self, folder_id: str) -> list[str]:
        r = self.get(f"/rest/db/ignores?folder={urllib.parse.quote(folder_id)}")
        return (r or {}).get("ignore") or []

    def folder_status(self, folder_id: str) -> dict:
        return self.get(f"/rest/db/status?folder={urllib.parse.quote(folder_id)}")

    def completion(self, folder_id: str, device_id: str) -> dict:
        q = urllib.parse.urlencode({"folder": folder_id, "device": device_id})
        return self.get(f"/rest/db/completion?{q}")

    def scan(self, folder_id: str) -> None:
        self.post(f"/rest/db/scan?folder={urllib.parse.quote(folder_id)}")

    def errors(self, folder_id: str) -> list[dict]:
        r = self.get(f"/rest/folder/errors?folder={urllib.parse.quote(folder_id)}")
        return (r or {}).get("errors") or []
