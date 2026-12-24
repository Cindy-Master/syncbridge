"""主体逻辑：把引擎、规则、占位、数据库合并串成「一台电脑上的 SyncBridge」。

几个概念：
  同步项   一个要同步的文件夹（某个软件的数据目录，或用户自己加的项目文件夹）
  交换目录 两台电脑之间始终同步的一个小目录，各写各的子目录，互相告知
           「我这边开了哪些同步项」，数据库快照也经它传递
  配对码   一串文字，含本机编号和中转服务器设置，贴到另一台即可配对
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path

from . import apps, context, dbsync, ghost, rules, software, xagent
from .engine import Engine, EngineError, cloud_url, relay_url
from .paths import ROOT, Env

VERSION = "1.0"
META_ID = "sb-meta"
CODE_PREFIX = "SB1."


class UserError(Exception):
    """要原样讲给用户听的错误。"""


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _inside(child, parent) -> bool:
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


class SizeCache:
    """文件夹大小算起来慢，放后台线程里算，界面先显示「计算中」。"""

    def __init__(self):
        self.data: dict[str, tuple[int, int, float]] = {}
        self.q: queue.Queue = queue.Queue()
        self.pending: set[str] = set()
        threading.Thread(target=self._run, daemon=True).start()

    def get(self, path: Path, ttl: float = 600):
        k = _norm(path)
        v = self.data.get(k)
        if v and time.time() - v[2] < ttl:
            return v[0], v[1]
        if k not in self.pending:
            self.pending.add(k)
            self.q.put(k)
        return (v[0], v[1]) if v else None

    def _run(self):
        while True:
            k = self.q.get()
            total = files = 0
            stack = [k]
            try:
                while stack:
                    d = stack.pop()
                    try:
                        with os.scandir(d) as it:
                            for e in it:
                                try:
                                    if e.is_symlink():
                                        continue
                                    if e.is_dir(follow_symlinks=False):
                                        stack.append(e.path)
                                    else:
                                        total += e.stat(follow_symlinks=False).st_size
                                        files += 1
                                except OSError:
                                    pass
                    except OSError:
                        pass
            finally:
                self.data[k] = (total, files, time.time())
                self.pending.discard(k)


class App:
    def __init__(self, env: Env, engine: Engine | None = None, auto_software: bool = True):
        self.env = env
        self.auto_software = auto_software  # 测试里关掉，免得每个假电脑都去跑一遍 winget
        self.lock = threading.RLock()
        self.cfg_path = env.state / "config.json"
        self.cfg = self._load()
        self.engine = engine or Engine(env.state / "engine")
        self.meta = env.state / "meta"
        self.sizes = SizeCache()
        self.log: deque = deque(maxlen=120)
        self.dbs = dbsync.DbSync(env.home, env.state, self.meta)
        self.xagent = xagent.XAgentBridge(env.home, env.state)
        self._last_xagent = 0.0
        self.ctx = context.Installer(env.home, env.state, ROOT)
        self._codex_trust: tuple[float, str | None] = (0.0, None)
        self.conflicts: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_db = 0.0
        self._last_conflict = 0.0
        self._db_force: set[str] = set()
        self._peer_cat: tuple[float, dict | None] = (0.0, None)
        self._status_cache: dict = {}
        self.icon: Path | None = None
        self._desk = None
        self._terminals = None
        self._project_scripts = None
        self._desk_lock = threading.RLock()
        self.installer = software.Installer(self.say)
        self._sw_exporting = False
        self._sw_was_installing = False

    # ---------- 配置 ----------
    def _load(self) -> dict:
        cfg = {
            "machine_name": socket.gethostname(),
            "relay": {"host": "", "port": 22067, "id": "", "token": ""},
            "peer": None,
            "cloud": None,
            "show_ghosts": False,
            "db_safe_mode": True,
            "xagent_enabled": True,
            "usage_access": {"claude": False, "codex": False, "antigravity": False},
            "quota_access": {"antigravity": False},
            "usage_prices": {},
            "context_budget": context.DEFAULT_BUDGET,
            "items": {},
            "ghosts": {},
        }
        try:
            cfg.update(json.loads(self.cfg_path.read_text("utf-8")))
        except Exception:
            pass
        for p in apps.PRESETS:
            cfg["items"].setdefault(p["id"], {
                "id": p["id"], "kind": p["kind"], "app": p["app"], "label": p["label"],
                "path_token": p["path"], "local_path": None, "enabled": False,
                "user_excludes": [], "user_includes": [], "rules_ts": 0,
            })
        return cfg

    def save(self) -> None:
        with self.lock:
            t = self.cfg_path.with_suffix(".tmp")
            t.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=1), "utf-8")
            os.replace(t, self.cfg_path)

    def say(self, text: str) -> None:
        self.log.appendleft({"t": time.time(), "text": text})

    # ---------- 基本信息 ----------
    @staticmethod
    def short(device_id: str) -> str:
        return device_id[:7]

    def me(self) -> str:
        return self.engine.my_id()

    def peer_id(self) -> str | None:
        p = self.cfg.get("peer")
        return p["device_id"] if p else None

    def peers(self) -> list[str]:
        p = self.peer_id()
        return [p] if p else []

    def relay(self) -> str:
        r = self.cfg["relay"]
        if not r.get("host"):
            return ""
        return relay_url(r["host"], r.get("port") or 22067, r.get("id", ""), r.get("token", ""))

    def item_rules(self, it: dict):
        p = apps.PRESET_BY_ID.get(it["id"])
        if p:
            return apps.COMMON_NEVER + p["never"], it["user_excludes"], it["user_includes"], p["base"]
        return apps.COMMON_NEVER, it["user_excludes"], it["user_includes"], apps.PROJECT_BASE

    def local_path(self, it: dict) -> Path:
        if it.get("local_path"):
            return Path(it["local_path"])
        return self.env.from_token(it["path_token"])

    @staticmethod
    def fid(item_id: str) -> str:
        return "sb-" + item_id

    # ---------- 启停 ----------
    def start(self, background: bool = True) -> None:
        self.engine.start()
        self.icon = ghost.ensure_icon(self.env.state)
        self.engine.apply_relay_only(self.relay())
        self.engine.apply_cloud(self.cfg["cloud"], self._folder_labels())
        if self.cfg.get("peer"):
            self.engine.set_peer(self.cfg["peer"]["device_id"], self.cfg["peer"].get("name", "对面的电脑"), self.relay())
        self._ensure_meta()
        for it in self.cfg["items"].values():
            if it.get("enabled"):
                try:
                    self._apply_item(it)
                except Exception as e:
                    self.say(f"「{it['label']}」启动同步失败：{e}")
        self.publish()
        if background:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            threading.Thread(target=self._resume_desk, daemon=True).start()

    desk_port = None   # 本机页面服务的端口（make_server 填）：重启后续跑的那一轮也要能用内置浏览器

    def _resume_desk(self) -> None:
        """同桥重启后，接着做上次退出时被打断的那一轮（设置 → 聊天里能关）。没有要接的就不提前创建对话台。"""
        if self._stop.wait(2):   # 等本机页面服务起来
            return
        try:
            from .desk.store import has_cut_turns
            if not has_cut_turns(self.env.state / "desk.sqlite"):
                return
            desk = self.desk
            if self.desk_port:
                from .desk.tool_api import bind_browser
                bind_browser(desk, self.desk_port)
            desk.resume_interrupted()
        except UserError:
            pass   # 刚启动就在关了
        except Exception as e:
            self.say(f"重启后没能接着做被打断的对话：{type(e).__name__}: {e}")

    @property
    def desk(self):
        """对话台：第一次用到时才创建（会去找 Claude SDK、启动 Codex 本机服务）。"""
        # 多个页面可能同时发起第一个请求，只能有一个调度器执行启动恢复。
        with self._desk_lock:
            if self._stop.is_set():
                raise UserError("同桥正在关闭")
            if self._desk is None:
                from .desk.runner import Desk
                self._desk = Desk(self.env.state, settle_hook=self._settle_thread)
            return self._desk

    @property
    def terminals(self):
        with self._desk_lock:
            if self._stop.is_set():
                raise UserError("同桥正在关闭")
            if getattr(self, "_terminals", None) is None:
                from .desk.terminal import TerminalManager
                self._terminals = TerminalManager()
            return self._terminals

    @property
    def project_scripts(self):
        with self._desk_lock:
            if self._project_scripts is None:
                from .desk.project_scripts import ProjectScripts
                self._project_scripts = ProjectScripts(self.env.state, self.terminals)
            return self._project_scripts

    def _settle_thread(self, tid, project_root, workspace=None):
        terminals = self.terminals
        try:
            self.project_scripts.settle(tid, project_root, workspace)
        finally:
            for number in terminals.list(tid):
                try:
                    terminal = terminals.get(tid, number)
                except KeyError:  # 页面可能已关掉这个终端
                    continue
                if not terminal.alive:
                    terminals.close(tid, number)

    def open_terminal(self, tid, cols, rows):
        # 从查对话到登记进程都与 stop 互斥，不能在 close_all 之后才启动。
        with self._desk_lock:
            thread = self.desk.store.thread(tid)
            if not thread:
                raise KeyError(tid)
            cwd = thread["cwd"]
            if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
                raise UserError("找不到这个对话的项目目录")
            return self.terminals.open(tid, cwd, cols=cols, rows=rows)

    def desk_native(self, cwd: str) -> list[dict]:
        """某个项目在三家里已有的对话，供导入对话台。"""
        from .desk.runner import import_metadata

        p = Path(os.path.normpath((cwd or "").strip().strip('"')))
        if not p.is_absolute() or not p.is_dir():
            raise UserError("这个路径不是本机上已有的文件夹")
        out = []
        sessions, errors = context.collect(self.env.home, str(p), "none", self.env.state)
        for s in sessions:
            title, _, updated = import_metadata(s)
            out.append({"source": s.source, "id": s.source_id, "title": title, "turns": len(s.turns),
                        "updated": updated, "cwd": s.cwd, "mirror": bool(s.marker)})
        return out

    def desk_import(self, source: str, sid: str, cwd: str) -> dict:
        p = Path(os.path.normpath((cwd or "").strip().strip('"')))
        sessions, _ = context.collect(self.env.home, str(p), "none", self.env.state)
        s = next((x for x in sessions if x.source == source and x.source_id == sid), None)
        if not s:
            raise UserError("找不到这个对话了，刷新一下再试")
        return self.desk.import_session(s)

    def stop(self, stop_engine: bool = True) -> None:
        self._stop.set()
        with self._desk_lock:
            desk = self._desk
            terminals = getattr(self, "_terminals", None)
        try:
            if desk is not None:
                result = desk.shutdown()
                if result["timed_out"]:
                    self.say("退出时这些对话还没收完尾：" + "、".join(result["timed_out"]))
                for ad in desk.adapters.values():
                    close = getattr(ad, "close", None)
                    if close:
                        try:
                            close()
                        except Exception:
                            pass
        finally:
            if terminals is not None:
                try:
                    terminals.close_all()
                except Exception as e:
                    self.say(f"退出时关闭终端失败：{e}")
        if self._thread:
            self._thread.join(timeout=20)
        if stop_engine:
            self.engine.stop()

    def _loop(self) -> None:
        while not self._stop.wait(4):
            try:
                self.tick()
            except Exception as e:
                self.say(f"后台巡检出错：{type(e).__name__}: {e}")

    def tick(self, db: bool | None = None) -> None:
        """一轮巡检：公布本机清单 → 读对面清单 → 跟进规则 → 摆占位 → 合并数据库。"""
        with self.lock:
            self.publish()
            self._adopt_peer_rules()
            self._sync_ghosts()
        now = time.time()
        if db is True or (db is None and (now - self._last_db > 60 or self._db_force)):
            self._last_db = now
            self.db_tick()
        if self.cfg["xagent_enabled"] and now - self._last_xagent >= 45:
            self.xagent_tick()
        if now - self._last_conflict > 300:
            self._last_conflict = now
            self._scan_conflicts()
        # 软件清单：配对后自动导出一次，之后每天更新；装完一批后也更新
        if self.peer_id() and self.auto_software:
            f = self._sw_file(self.me())
            stale = not f.exists() or now - f.stat().st_mtime > 86400
            done = self._sw_was_installing and not self.installer.busy
            self._sw_was_installing = self.installer.busy
            if stale or done:
                self.software_refresh()

    def xagent_tick(self):
        return self.xagent_sync_now(force=False)

    def xagent_sync_now(self, force: bool = True):
        self._last_xagent = time.time()
        result = self.xagent.sync(force=force, safe_mode=self.cfg["db_safe_mode"])
        if result["created"] or result["updated"]:
            self.say(f"跨 AI 串联新增 {result['created']} 条，更新 {result['updated']} 条")
        for message in result["errors"][:3]:
            self.say(message)
        return result

    def db_tick(self) -> None:
        enabled = {i for i, it in self.cfg["items"].items() if it.get("enabled")}
        peer = self.peer_id()
        pc = self.peer_catalog() or {}
        force, self._db_force = self._db_force, set()
        before = {k: v.get("last", 0) for k, v in self.dbs.status.items()}
        self.dbs.tick(self.short(self.me()), self.short(peer) if peer else None, enabled,
                      bool(self.cfg.get("db_safe_mode", True)), pc.get("home", ""), force)
        for k, v in self.dbs.status.items():
            if v.get("last", 0) != before.get(k, 0):
                self.say(f"{v['label']} 的记录：{v['msg']}")
        try:
            self.engine.scan(META_ID)
        except EngineError:
            pass

    # ---------- 交换目录 ----------
    def _ensure_meta(self) -> None:
        (self.meta / self.short(self.me())).mkdir(parents=True, exist_ok=True)
        self.engine.set_folder(META_ID, "同桥交换目录", self.meta, self.peers(),
                               rescan_s=120, cloud=self.cfg["cloud"])
        self.engine.set_ignores(META_ID, ["*.tmp", "*.sbtmp"])

    def catalog(self) -> dict:
        items = []
        for it in self.cfg["items"].values():
            if not it.get("enabled"):
                continue
            st = self._status_cache.get(it["id"], {})
            items.append({
                "id": it["id"], "kind": it["kind"], "app": it.get("app", ""), "label": it["label"],
                "path_token": it["path_token"],
                "user_excludes": it["user_excludes"], "user_includes": it["user_includes"],
                "rules_ts": it.get("rules_ts", 0),
                "bytes": st.get("localBytes", 0), "files": st.get("localFiles", 0),
            })
        return {"v": 1, "tool": VERSION, "device_id": self.me(), "name": self.cfg["machine_name"],
                "home": str(self.env.home), "items": items}

    def publish(self) -> None:
        d = self.meta / self.short(self.me())
        d.mkdir(parents=True, exist_ok=True)
        f = d / "catalog.json"
        text = json.dumps(self.catalog(), ensure_ascii=False, sort_keys=True)
        try:
            if f.read_text("utf-8") == text:
                return
        except OSError:
            pass
        t = d / "catalog.json.tmp"
        t.write_text(text, "utf-8")
        os.replace(t, f)
        try:
            self.engine.scan(META_ID)
        except EngineError:
            pass

    def peer_catalog(self) -> dict | None:
        peer = self.peer_id()
        if not peer:
            return None
        f = self.meta / self.short(peer) / "catalog.json"
        try:
            m = f.stat().st_mtime
        except OSError:
            return None
        if self._peer_cat[0] != m:
            try:
                self._peer_cat = (m, json.loads(f.read_text("utf-8")))
            except Exception:
                return self._peer_cat[1]
        return self._peer_cat[1]

    def peer_items(self) -> dict[str, dict]:
        pc = self.peer_catalog()
        return {i["id"]: i for i in pc["items"]} if pc else {}

    def _adopt_peer_rules(self) -> None:
        """对面改了「同步哪些」，本机跟着改（以后改的为准），免得两边规则不一致。"""
        changed = False
        for pid, pi in self.peer_items().items():
            it = self.cfg["items"].get(pid)
            if not it or not it.get("enabled"):
                continue
            if pi.get("rules_ts", 0) > it.get("rules_ts", 0):
                it["user_excludes"] = list(pi.get("user_excludes", []))
                it["user_includes"] = list(pi.get("user_includes", []))
                it["rules_ts"] = pi["rules_ts"]
                self.engine.set_ignores(self.fid(pid), rules.build(*self.item_rules(it)))
                self.say(f"「{it['label']}」的同步范围已按对面的修改更新")
                changed = True
        if changed:
            self.save()

    # ---------- 云端存储 ----------
    def _folder_labels(self) -> dict[str, str]:
        return {META_ID: "同桥交换目录", **{
            self.fid(it["id"]): it["label"] for it in self.cfg["items"].values() if it.get("enabled")
        }}

    def set_cloud(self, enabled: bool, host="", device_id="", password="", confirm="") -> None:
        with self.lock:
            old = self.cfg["cloud"]
            cloud = None
            if enabled:
                if not all(isinstance(v, str) for v in (host, device_id, password, confirm)):
                    raise UserError("请检查云端设置")
                host = host.strip() or self.cfg["relay"]["host"]
                try:
                    cloud_url(host)
                except ValueError:
                    raise UserError("云端地址只填域名或 IP，不带端口和路径") from None
                dev = self.engine.canonical_id(device_id.strip())
                if not dev or dev in (self.me(), self.peer_id()):
                    raise UserError("请填 syncbridge-cloud id 显示的服务器设备编号，不能填电脑编号")
                if password != confirm:
                    raise UserError("两次输入的云端密码不一样")
                if not password and old and dev == old["device_id"]:
                    password = old["password"]
                if not password.strip() or any(ord(c) < 32 for c in password):
                    raise UserError("请填两遍云端密码，不要用空白或换行")
                cloud = {"device_id": dev, "host": host, "password": password}
            labels = self._folder_labels()
            self.engine.apply_cloud(cloud, labels)
            self.cfg["cloud"] = cloud
            try:
                self.save()
            except Exception:
                self.cfg["cloud"] = old
                self.engine.apply_cloud(old, labels)
                raise
        self.say("云端存储设置已保存" if enabled else "已关闭本机云端存储，文件原样保留")

    def _cloud_state(self, conns: dict) -> dict:
        cloud = self.cfg["cloud"] or {}
        dev = cloud.get("device_id", "")
        name = shlex.quote(" ".join(self.cfg["machine_name"].splitlines()))
        connected = bool(conns.get(dev, {}).get("connected"))
        folders = []
        if cloud:
            for fid, label in self._folder_labels().items():
                comp = {}
                if connected:
                    try:
                        comp = self.engine.completion(fid, dev)
                    except EngineError:
                        pass
                valid = comp.get("remoteState") == "valid"
                pending = {k: comp.get(k, 0) for k in ("needBytes", "needItems", "needDeletes")}
                folders.append({"id": fid, "label": label, "valid": valid, **pending,
                                "latest": valid and comp.get("completion") == 100 and not any(pending.values())})
        return {"enabled": bool(cloud), "host": cloud.get("host", ""), "device_id": dev,
                "password_set": bool(cloud.get("password")), "connected": connected, "folders": folders,
                "command": f"sudo syncbridge-cloud add {self.me()} {name}"}

    # ---------- 中转与配对 ----------
    def set_relay(self, host: str, port, relay_id: str = "", token: str = "") -> None:
        host = (host or "").strip()
        try:
            port = int(port or 22067)
        except (TypeError, ValueError):
            raise UserError("端口要填数字") from None
        if not (0 < port < 65536):
            raise UserError("端口要在 1 到 65535 之间")
        if host and any(c in host for c in " /\\?#@"):
            raise UserError("地址只填域名或 IP，不要带 http:// 或路径")
        with self.lock:
            self.cfg["relay"] = {"host": host, "port": port, "id": (relay_id or "").strip(), "token": (token or "").strip()}
            self.save()
            self.engine.apply_relay_only(self.relay())
            if self.cfg.get("peer"):
                self.engine.set_peer(self.cfg["peer"]["device_id"], self.cfg["peer"].get("name", ""), self.relay())
        self.say(f"中转服务器已设为 {host}:{port}" if host else "已清空中转服务器设置")

    def pair_code(self) -> str:
        d = {"id": self.me(), "name": self.cfg["machine_name"], "relay": self.cfg["relay"]}
        return CODE_PREFIX + base64.urlsafe_b64encode(json.dumps(d, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")

    def pair(self, code: str) -> dict:
        code = "".join((code or "").split())
        if not code.startswith(CODE_PREFIX):
            raise UserError("这不是同桥的配对码（应以 SB1. 开头）")
        raw = code[len(CODE_PREFIX):]
        try:
            d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
            dev, name, relay = d["id"], d.get("name", "对面的电脑"), d.get("relay") or {}
        except Exception:
            raise UserError("配对码不完整或已损坏，请重新复制") from None
        if dev == self.me():
            raise UserError("这是本机自己的配对码，要贴的是另一台电脑的")
        if relay.get("host"):
            self.set_relay(relay["host"], relay.get("port"), relay.get("id", ""), relay.get("token", ""))
        elif not self.relay():
            raise UserError("配对码里没带中转服务器设置，本机也还没设置；先在任意一台填好中转服务器")
        self._set_peer(dev, name)
        return {"name": name}

    def _set_peer(self, dev: str, name: str) -> None:
        with self.lock:
            dev = self.engine.canonical_id(dev)
            if not dev or dev in (self.me(), (self.cfg["cloud"] or {}).get("device_id")):
                raise UserError("请用另一台电脑的设备编号配对，不能用本机或云端编号")
            old = self.peer_id()
            if old and old != dev:
                self.engine.remove_peer(old)
            self.cfg["peer"] = {"device_id": dev, "name": name}
            self.save()
            self.engine.set_peer(dev, name, self.relay())
            self._ensure_meta()
            for it in self.cfg["items"].values():
                if it.get("enabled"):
                    self._apply_item(it)
        self.say(f"已和「{name}」配对")

    def pending_devices(self) -> list[dict]:
        """有哪些还没登记的电脑正通过中转来敲门。"""
        try:
            raw = self.engine.get("/rest/cluster/pending/devices") or {}
        except EngineError:
            return []
        return [{"device_id": k, "name": v.get("name") or "未命名的电脑", "time": v.get("time", "")}
                for k, v in raw.items() if k != self.peer_id()]

    def accept_device(self, device_id: str) -> None:
        cand = {d["device_id"]: d for d in self.pending_devices()}
        if device_id not in cand:
            raise UserError("这台电脑已经不在等待名单里了")
        self._set_peer(device_id, cand[device_id]["name"])

    def unpair(self) -> None:
        with self.lock:
            old = self.peer_id()
            if not old:
                return
            self.cfg["peer"] = None
            self.save()
            self._ensure_meta()
            for it in self.cfg["items"].values():
                if it.get("enabled"):
                    self._apply_item(it)
            self.engine.remove_peer(old)
        self.say("已解除配对；两边各自的文件都原样保留")

    # ---------- 同步项 ----------
    def _apply_item(self, it: dict) -> None:
        path = self.local_path(it)
        if ghost.is_ghost(path):
            ghost.clear_marker(path)
            self.cfg["ghosts"].pop(it["id"], None)
        path.mkdir(parents=True, exist_ok=True)
        fid = self.fid(it["id"])
        lines = rules.build(*self.item_rules(it))
        if fid not in self.engine.folders():
            # 先以「暂停」登记、把规则放好再放行，免得规则生效前先传走不该传的
            self.engine.set_folder(fid, it["label"], path, self.peers(), paused=True, cloud=self.cfg["cloud"])
            self.engine.set_ignores(fid, lines)
            self.engine.pause_folder(fid, False)
        else:
            self.engine.set_folder(fid, it["label"], path, self.peers(), cloud=self.cfg["cloud"])
            self.engine.set_ignores(fid, lines)

    def _overlap(self, path: Path, skip_id: str = "") -> str | None:
        for it in self.cfg["items"].values():
            if it["id"] == skip_id or not (it.get("enabled") or it["kind"] == "folder"):
                continue
            other = self.local_path(it)
            if _inside(path, other) or _inside(other, path):
                return it["label"]
        return None

    def _validate_sync_path(self, p: Path) -> None:
        if not p.is_absolute():
            raise UserError("存放位置要填完整路径")
        p = Path(str(p.resolve()).removeprefix(xagent.PREFIX))
        if p.parent == p:
            raise UserError("不能把整个盘符设成同步项，请选里面的某个文件夹")
        if _norm(p) == _norm(self.env.home.resolve()):
            raise UserError("不能把整个用户主目录设成同步项，请选里面的某个文件夹")
        state = self.env.state.resolve()
        if _inside(p, state) or _inside(state, p):
            raise UserError("这个位置包含本工具自己的数据目录，不能同步")

    def add_folder(self, path: str) -> dict:
        p = Path(os.path.normpath(path.strip().strip('"')))
        self._validate_sync_path(p)
        if not p.is_dir():
            raise UserError("这个路径不是本机上已有的文件夹")
        token = self.env.to_token(p)
        iid = "f-" + hashlib.sha1(token.lower().encode("utf-8")).hexdigest()[:12]
        with self.lock:
            if iid in self.cfg["items"]:
                return self.cfg["items"][iid]
            clash = self._overlap(p)
            if clash:
                raise UserError(f"这个文件夹和已有的同步项「{clash}」互相包含，不能重复同步")
            it = {"id": iid, "kind": "folder", "app": "", "label": p.name, "path_token": token, "local_path": None,
                  "enabled": False, "user_excludes": [], "user_includes": [], "rules_ts": 0}
            self.cfg["items"][iid] = it
            self.save()
        return it

    def set_enabled(self, item_id: str, on: bool, local_path: str | None = None) -> None:
        with self.lock:
            it = self.cfg["items"].get(item_id)
            pi = self.peer_items().get(item_id)
            if not it:
                if not pi:
                    raise UserError("找不到这个同步项")
                it = {"id": item_id, "kind": pi["kind"], "app": pi.get("app", ""), "label": pi["label"],
                      "path_token": pi["path_token"], "local_path": None, "enabled": False,
                      "user_excludes": [], "user_includes": [], "rules_ts": 0}
                self.cfg["items"][item_id] = it
            if not on:
                self.engine.remove_folder(self.fid(item_id))
                it["enabled"] = False
                self.save()
                self.publish()
                self.say(f"已停止同步「{it['label']}」；本机的文件原样保留")
                return
            path = Path(os.path.normpath(local_path.strip().strip('"'))) if local_path else self.local_path(it)
            self._validate_sync_path(path)
            if not path.exists() and not path.parent.exists() and path.anchor and not Path(path.anchor).exists():
                raise UserError(f"本机没有 {path.anchor} 这个盘，请为它另选一个存放位置")
            clash = self._overlap(path, skip_id=item_id)
            if clash:
                raise UserError(f"存放位置和已有的同步项「{clash}」互相包含，请另选位置")
            if local_path:
                it["local_path"] = None if _norm(path) == _norm(self.env.from_token(it["path_token"])) else str(path)
            if pi and pi.get("rules_ts", 0) >= it.get("rules_ts", 0):
                # 对面先开的：沿用对面定好的同步范围
                it["user_excludes"] = list(pi.get("user_excludes", []))
                it["user_includes"] = list(pi.get("user_includes", []))
                it["rules_ts"] = pi.get("rules_ts", 0)
            it["enabled"] = True
            try:
                self._apply_item(it)
            except Exception:
                it["enabled"] = False
                raise
            self.save()
            self.publish()
            self._db_force = set(self._db_force)  # 触发下一轮尽快做数据库巡检
            self._last_db = 0
        self.say(f"已开启同步「{it['label']}」→ {path}")

    def remove_item(self, item_id: str) -> None:
        with self.lock:
            it = self.cfg["items"].get(item_id)
            if not it:
                return
            if it["kind"] != "folder":
                raise UserError("内置的同步项不能移除，关掉开关即可")
            self.engine.remove_folder(self.fid(item_id))
            del self.cfg["items"][item_id]
            self.save()
            self.publish()
        self.say(f"已从清单移除「{it['label']}」；磁盘上的文件没有动")

    def toggle_rule(self, item_id: str, rel: str, on: bool) -> None:
        """界面上勾选/取消某个子文件夹或文件。"""
        rel = rel.strip("/\\").replace("\\", "/")
        if not rel or not rules.is_plain_name(rel):
            raise UserError("这个名字里带特殊符号，不能单独勾选")
        with self.lock:
            it = self.cfg["items"].get(item_id)
            if not it:
                raise UserError("找不到这个同步项")
            never, uex, uin, base = self.item_rules(it)
            cur = rules.why(rel, never, uex, uin, base)
            if cur == "off-never":
                raise UserError("这一项属于绝不同步的内容（凭据、锁、缓存或正在使用的数据库）")
            low = rel.lower()

            def under(x: str) -> bool:
                return x.lower() == low or x.lower().startswith(low + "/")

            if on:
                parent_off = [x for x in uex if low.startswith(x.lower() + "/")]
                if parent_off:
                    raise UserError(f"它的上一级「{parent_off[0]}」已被取消，先把上一级勾上")
                it["user_excludes"] = [x for x in uex if not under(x)]
                if not rules.synced(rel, never, it["user_excludes"], uin, base):
                    it["user_includes"] = [x for x in uin if not under(x)] + [rel]
            else:
                it["user_includes"] = [x for x in uin if not under(x)]
                it["user_excludes"] = [x for x in uex if not under(x)]
                if rules.synced(rel, never, it["user_excludes"], it["user_includes"], base):
                    it["user_excludes"].append(rel)
            it["rules_ts"] = time.time()
            self.save()
            if it.get("enabled"):
                self.engine.set_ignores(self.fid(item_id), rules.build(*self.item_rules(it)))
                self.publish()

    def tree(self, item_id: str, rel: str = "") -> dict:
        it = self.cfg["items"].get(item_id)
        if not it:
            raise UserError("找不到这个同步项")
        root = self.local_path(it)
        rel = rel.strip("/\\").replace("\\", "/")
        d = root / rel if rel else root
        if not _inside(d, root):
            raise UserError("路径越界")
        never, uex, uin, base = self.item_rules(it)
        out = []
        waiting = False
        try:
            entries = sorted(os.scandir(d), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        except OSError:
            entries = []
        for e in entries[:800]:
            if e.name in (".stfolder", ".stignore", ".stversions"):
                continue
            r = (rel + "/" if rel else "") + e.name
            is_dir = e.is_dir(follow_symlinks=False)
            if is_dir:
                sz = self.sizes.get(Path(e.path))
                if sz is None:
                    waiting = True
                size, files = sz if sz else (None, None)
            else:
                try:
                    size, files = e.stat().st_size, 1
                except OSError:
                    size, files = 0, 1
            low = r.lower() + "/"
            out.append({
                "name": e.name, "rel": r, "dir": is_dir, "size": size, "files": files,
                "state": rules.why(r, never, uex, uin, base),
                "plain": rules.is_plain_name(r),
                "custom_below": any(x.lower().startswith(low) for x in uex + uin),
            })
        return {"rel": rel, "entries": out, "waiting": waiting, "truncated": len(entries) > 800}

    # ---------- 占位 ----------
    def set_ghosts(self, on: bool) -> None:
        with self.lock:
            self.cfg["show_ghosts"] = bool(on)
            self.save()
            self._sync_ghosts()
        self.say("已开启：未拉取的文件夹以虚化占位显示" if on else "已关闭占位显示，空的占位已撤掉")

    def _sync_ghosts(self) -> None:
        want: dict[str, Path] = {}
        if self.cfg.get("show_ghosts"):
            for pid, pi in self.peer_items().items():
                it = self.cfg["items"].get(pid)
                if it and it.get("enabled"):
                    continue
                path = self.local_path(it) if it else self.env.from_token(pi["path_token"])
                want[pid] = path
        changed = False
        rec = self.cfg["ghosts"]
        for gid in list(rec):
            g = rec[gid]
            if gid in want and _norm(want[gid]) == _norm(g["path"]):
                continue
            it = self.cfg["items"].get(gid)
            if not (it and it.get("enabled")):
                try:
                    ghost.remove(Path(g["path"]), g.get("parents"))
                except OSError as e:
                    self.say(f"占位 {g['path']} 没撤掉：{e}")
            del rec[gid]
            changed = True
        for gid, path in want.items():
            if gid in rec:
                if not ghost.is_ghost(path) and not path.exists():
                    del rec[gid]  # 被用户手动删了，下面重建
                else:
                    continue
            try:
                parents = ghost.make(path, gid, self.peer_items()[gid]["label"], self.icon)
            except OSError as e:
                self.say(f"占位 {path} 没建成：{e}")
                continue
            if parents is not None:
                rec[gid] = {"path": str(path), "parents": parents}
                changed = True
        if changed:
            self.save()

    # ---------- 冲突 ----------
    def _scan_conflicts(self) -> None:
        found: list[str] = []
        for it in list(self.cfg["items"].values()):
            if not it.get("enabled"):
                continue
            root = self.local_path(it)
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".venv", ".stversions")]
                for n in filenames:
                    if ".sync-conflict-" in n:
                        found.append(os.path.join(dirpath, n))
                        if len(found) >= 200:
                            break
                if len(found) >= 200:
                    break
        self.conflicts = found

    # ---------- 自动发现项目 ----------
    def discover(self) -> list[dict]:
        """从各软件的记录里找出「它们用过的项目文件夹」，供用户一键加入。"""
        cand: dict[str, dict] = {}

        def add(p: str, src: str):
            if not p:
                return
            p = p.replace("\\\\?\\", "")
            try:
                path = Path(os.path.normpath(p))
            except Exception:
                return
            if len(str(path)) >= 2 and str(path)[1] == ":":
                path = Path(str(path)[0].upper() + str(path)[1:])
            k = _norm(path)
            if k in cand:
                if src not in cand[k]["sources"]:
                    cand[k]["sources"].append(src)
                return
            cand[k] = {"path": str(path), "sources": [src]}

        home = self.env.home
        st = dbsync._latest(home / ".codex", "state") if (home / ".codex").is_dir() else None
        if st:
            try:
                con = dbsync.open_live_ro(st)
                try:
                    for (p,) in con.execute("select path from project_roots"):
                        add(p, "Codex")
                finally:
                    con.close()
            except sqlite3.Error:
                pass
        sm = home / ".gemini" / "antigravity" / "conversation_summaries.db"
        if sm.exists():
            try:
                con = dbsync.open_live_ro(sm)
                try:
                    for (w,) in con.execute("select distinct workspace_uris from conversation_summaries"):
                        for u in json.loads(w or "[]"):
                            if u.startswith("file:///"):
                                add(urllib.parse.unquote(u[8:]), "Antigravity")
                finally:
                    con.close()
            except (sqlite3.Error, ValueError):
                pass
        cj = home / ".claude.json"
        if cj.exists():
            try:
                for p in (json.loads(cj.read_text("utf-8")).get("projects") or {}):
                    add(p, "Claude Code")
            except Exception:
                pass

        out = []
        app_roots = [self.env.from_token(p["path"]) for p in apps.PRESETS]
        for k, c in cand.items():
            p = Path(c["path"])
            if not p.is_dir() or p.parent == p or _norm(p) == _norm(home):
                continue
            if any(_inside(p, r) for r in app_roots) or _inside(p, self.env.state):
                continue
            if _inside(home, p):
                continue
            covered = None
            for it in self.cfg["items"].values():
                if it["kind"] == "folder" and _inside(p, self.local_path(it)):
                    covered = it["label"]
            c["covered"] = covered
            c["name"] = p.name
            out.append(c)
        out.sort(key=lambda c: (c["covered"] is not None, -len(c["sources"]), c["path"].lower()))
        return out

    # ---------- 开机自启 ----------
    def _autostart_file(self, name: str = "同桥.cmd") -> Path:
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / name

    def _autostart_old(self) -> Path:
        return self._autostart_file("SyncBridge.cmd")   # 改名「同桥」之前用的文件名

    def autostart(self) -> bool:
        return self._autostart_file().exists() or self._autostart_old().exists()

    def set_autostart(self, on: bool) -> None:
        f = self._autostart_file()
        old = self._autostart_old()
        if old.exists():
            old.unlink()
        if not on:
            if f.exists():
                f.unlink()
            return
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        runner = pyw if pyw.exists() else exe
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'@echo off\r\nstart "" "{runner}" "{ROOT / "syncbridge.py"}" --no-browser\r\n', "mbcs")

    # ---------- 给界面的全貌 ----------
    def state(self) -> dict:
        me = self.me()
        peer = self.peer_id()
        conns = {}
        relay_ok, relay_err = False, ""
        try:
            conns = self.engine.connections()
            ss = self.engine.get("/rest/system/status").get("connectionServiceStatus") or {}
            r = self.relay()
            if r and r in ss:
                relay_err = ss[r].get("error") or ""
                relay_ok = not relay_err
        except EngineError as e:
            relay_err = str(e)
        pconn = dict(conns.get(peer, {})) if peer else {}
        # 「连上」不等于「对面已接受配对」：对面没接受时，连接会被它反复掐断，
        # 中间有一瞬间看起来是连着的。要以「对面也把交换目录共享给了本机」为准。
        touching = bool(pconn.get("connected"))
        accepted = False
        if touching:
            try:
                accepted = self.engine.completion(META_ID, peer).get("remoteState") == "valid"
            except EngineError:
                pass
        pconn["connected"] = touching and accepted
        pc = self.peer_catalog()
        pitems = self.peer_items()
        folders = {}
        try:
            folders = self.engine.folders()
        except EngineError:
            pass

        items = []
        ids = list(self.cfg["items"])
        ids += [i for i in pitems if i not in self.cfg["items"]]
        for iid in ids:
            it = self.cfg["items"].get(iid)
            pi = pitems.get(iid)
            src = it or {"id": iid, "kind": pi["kind"], "app": pi.get("app", ""), "label": pi["label"],
                         "path_token": pi["path_token"], "local_path": None, "enabled": False,
                         "user_excludes": [], "user_includes": []}
            preset = apps.PRESET_BY_ID.get(iid, {})
            path = self.local_path(src)
            is_ghost = ghost.is_ghost(path)
            exists = path.is_dir() and not is_ghost
            v = {
                "id": iid, "kind": src["kind"], "app": src.get("app", ""), "label": src["label"],
                "desc": preset.get("desc", ""), "never_note": preset.get("never_note", ""),
                "path": str(path), "default_path": str(self.env.from_token(src["path_token"])),
                "exists": exists, "ghost": is_ghost,
                "enabled": bool(src.get("enabled")), "peer_enabled": pi is not None,
                "custom": len(src["user_excludes"]) + len(src["user_includes"]),
                "peer_bytes": (pi or {}).get("bytes", 0), "peer_files": (pi or {}).get("files", 0),
                "status": "off", "pct": None, "need_bytes": 0, "bytes": None, "files": None, "errors": 0,
            }
            if v["enabled"] and self.fid(iid) in folders:
                try:
                    fs = self.engine.folder_status(self.fid(iid))
                except EngineError:
                    fs = {}
                self._status_cache[iid] = fs
                v["bytes"], v["files"] = fs.get("localBytes", 0), fs.get("localFiles", 0)
                v["need_bytes"] = fs.get("needBytes", 0)
                v["errors"] = fs.get("pullErrors", 0) + fs.get("errors", 0)
                g = fs.get("globalBytes", 0)
                st = fs.get("state", "")
                if fs.get("error") or st == "error":
                    v["status"], v["error"] = "error", fs.get("error") or "引擎报告出错"
                elif not peer:
                    v["status"] = "no-peer"
                elif not pi:
                    v["status"] = "waiting-peer"
                elif not pconn.get("connected"):
                    v["status"] = "offline"
                elif st in ("scanning", "scan-waiting"):
                    v["status"] = "scanning"
                elif v["need_bytes"] > 0 or st in ("syncing", "sync-preparing", "sync-waiting"):
                    v["status"] = "pulling"
                    v["pct"] = round(100 * (1 - v["need_bytes"] / g), 1) if g else 0
                else:
                    try:
                        comp = self.engine.completion(self.fid(iid), peer)
                    except EngineError:
                        comp = {}
                    if comp.get("needBytes", 0) > 0:
                        v["status"], v["pct"], v["need_bytes"] = "pushing", round(comp.get("completion", 0), 1), comp["needBytes"]
                    else:
                        v["status"] = "synced"
            else:
                if exists:
                    sz = self.sizes.get(path)
                    if sz:
                        v["bytes"], v["files"] = sz
                v["status"] = "available" if pi else "off"
            items.append(v)

        order = {"app": 0, "secret": 1, "folder": 2}
        items.sort(key=lambda v: (order.get(v["kind"], 9), v["label"].lower()))
        db = []
        for app, st in self.dbs.status.items():
            if st.get("state") != "off":
                db.append({"app": app, **{k: st.get(k) for k in ("label", "state", "msg", "pending", "last", "running", "item")}})
        return {
            "version": VERSION,
            "machine": {"name": self.cfg["machine_name"], "id": me, "home": str(self.env.home)},
            "cloud": self._cloud_state(conns),
            "relay": {**self.cfg["relay"], "configured": bool(self.relay()), "ok": relay_ok, "error": relay_err},
            "peer": ({"device_id": peer, "name": self.cfg["peer"].get("name", ""), "connected": bool(pconn.get("connected")),
                      "waiting_accept": not accepted and (touching or pc is None),
                      "via": pconn.get("type", ""), "address": pconn.get("address", ""),
                      "tool": (pc or {}).get("tool"), "home": (pc or {}).get("home"),
                      "catalog": pc is not None} if peer else None),
            "pending_devices": self.pending_devices() if not peer else [],
            "pair_code": self.pair_code(),
            "show_ghosts": bool(self.cfg.get("show_ghosts")),
            "db_safe_mode": bool(self.cfg.get("db_safe_mode", True)),
            "xagent_enabled": bool(self.cfg["xagent_enabled"]),
            "xagent": self.xagent.status,
            "context": self.context_state(),
            "autostart": self.autostart(),
            "items": items,
            "db": db,
            "software": self.software_state(),
            "conflicts": self.conflicts[:50],
            "log": list(self.log)[:40],
        }

    # ---------- 软件清单 ----------
    def _sw_file(self, device_id: str) -> Path:
        return self.meta / self.short(device_id) / "software.json"

    def software_refresh(self, wait: bool = False) -> None:
        """重新导出本机的软件清单（要十几秒，放后台做）。"""
        if self._sw_exporting:
            return
        self._sw_exporting = True

        def run():
            try:
                n = software.export(self._sw_file(self.me()))
                self.say(f"本机软件清单已更新：共 {n} 个")
                try:
                    self.engine.scan(META_ID)
                except EngineError:
                    pass
            except Exception as e:
                self.say(f"软件清单没导出来：{e}")
            finally:
                self._sw_exporting = False

        if wait:
            run()
        else:
            threading.Thread(target=run, daemon=True).start()

    def software_state(self) -> dict:
        mine = self._sw_file(self.me())
        peer = self.peer_id()
        theirs = self._sw_file(peer) if peer else None

        def info(p: Path | None):
            if not p or not p.exists():
                return None
            return {"count": len(software.read(p)), "time": p.stat().st_mtime}

        miss = software.missing(mine, theirs) if (theirs and theirs.exists() and mine.exists()) else []
        for m in miss:
            m["result"] = self.installer.results.get(m["id"], "")
        return {"mine": info(mine), "peer": info(theirs), "missing": miss,
                "exporting": self._sw_exporting, "installing": self.installer.busy, "current": self.installer.current}

    def software_install(self, ids: list[str]) -> None:
        if self.installer.busy:
            raise UserError("上一批还在安装，等它装完")
        allowed = {m["id"]: m for m in self.software_state()["missing"]}
        todo = [allowed[i] for i in ids if i in allowed]  # 只允许装「对面清单里有、本机没有」的
        if not todo:
            raise UserError("没有选中可安装的软件")
        self.installer.start(todo)
        self.say(f"开始安装 {len(todo)} 个软件（逐个进行，可能弹出系统的权限确认窗口）")

    def merge_now(self, app: str) -> None:
        self._db_force = self._db_force | {app}
        self.db_tick()

    # ---------- 项目上下文互通 ----------
    CONTEXT_BUDGETS = (20_000, 60_000, 150_000)

    def context_state(self) -> dict:
        tools = {}
        for t in context.TOOLS:
            tools[t] = {"installed": self.ctx.installed(t)}
        if tools["codex"]["installed"]:
            tools["codex"]["trust"] = self._codex_trust[1]
            tools["codex"]["trust_checked"] = self._codex_trust[0]
        log = self.env.state / "context-hook.log"
        errors = 0
        try:
            errors = sum(1 for line in log.read_text("utf-8", "replace").splitlines() if line[:2] == "20")
        except OSError:
            pass
        return {"budget": int(self.cfg.get("context_budget") or context.DEFAULT_BUDGET), "tools": tools,
                "hook_errors": errors, "log": str(log)}

    def context_set(self, tool: str, on: bool) -> None:
        if tool not in context.TOOLS:
            raise UserError("未知的工具")
        name = context.NAMES[tool]
        if on:
            self.ctx.install(tool, int(self.cfg.get("context_budget") or context.DEFAULT_BUDGET))
            self.say(f"已在 {name} 装好开场钩子：在项目里新开会话时，自动附上另外两家在同一项目的上下文")
        else:
            self.ctx.uninstall(tool)
            self.say(f"已从 {name} 移除开场钩子；它的其他设置没有动")
        if tool == "codex":
            self._codex_trust = (0.0, None)

    def context_budget(self, budget) -> None:
        try:
            budget = int(budget)
        except (TypeError, ValueError):
            raise UserError("预算要填数字") from None
        if budget not in self.CONTEXT_BUDGETS:
            raise UserError("预算只能选 2 万、6 万或 15 万字")
        self.cfg["context_budget"] = budget
        self.save()
        for t in context.TOOLS:   # 预算变了，已装的钩子重装（Claude 的分片数随之变化）
            if self.ctx.installed(t):
                self.ctx.install(t, budget)
        self._codex_trust = (0.0, None)   # Codex 按内容哈希记信任，命令一变就要重新确认

    def context_check_codex(self) -> str | None:
        status = context.codex_trust(self.env.home)
        self._codex_trust = (time.time(), status)
        return status

    def context_preview(self, cwd: str, tool: str) -> dict:
        if tool not in context.TOOLS:
            raise UserError("未知的工具")
        p = Path(os.path.normpath((cwd or "").strip().strip('"')))
        if not p.is_absolute() or not p.is_dir():
            raise UserError("这个路径不是本机上已有的文件夹")
        r = context.build(self.env.home, self.env.state, str(p), tool,
                          int(self.cfg.get("context_budget") or context.DEFAULT_BUDGET), use_cache=False)
        parts = len(context.split_parts(r["text"])) if tool == "claude" else 1
        return {k: r[k] for k in ("cwd", "tool", "took", "full_path", "full_chars", "errors", "sessions", "rules")} | {
            "chars": len(r["text"]), "parts": parts, "text": r["text"]}

    def set_option(self, key: str, value) -> None:
        if key in ("db_safe_mode", "xagent_enabled"):
            self.cfg[key] = bool(value)
            if key == "xagent_enabled":
                self._last_xagent = 0
            self.save()
        elif key == "autostart":
            self.set_autostart(bool(value))
        elif key == "machine_name":
            name = str(value).strip()[:40]
            if not name:
                raise UserError("名字不能为空")
            self.cfg["machine_name"] = name
            self.save()
            self.publish()
        else:
            raise UserError("未知的设置项")

    def open_in_explorer(self, path: str) -> None:
        p = Path(path)
        allowed = [self.local_path(it) for it in self.cfg["items"].values()] + [Path(c).parent for c in self.conflicts]
        if not any(_inside(p, a) for a in allowed) and not any(_inside(a, p) for a in allowed):
            raise UserError("只能打开同步项所在的位置")
        target = p if p.exists() else p.parent
        subprocess.Popen(["explorer.exe", str(target)])
