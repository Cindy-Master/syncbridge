"""本机网页界面的后端。

只监听 127.0.0.1，另加两道防线，防止你浏览的别的网页偷偷操作本工具：
  1. 请求的 Host 必须是本机地址（挡「域名改绑到本机」的把戏）；
  2. 所有会改动东西的请求必须带页面里才有的一次性口令（挡跨站请求）。
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import secrets
import select
import shutil
import socket
import subprocess
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import quota, usage
from .core import App, UserError
from .desk import checkpoints, connect, local_links, projects, tool_prefs, vcs
from .desk.project_scripts import ProjectScripts
from .desk.tool_api import bind_browser, check_browser_url, supports_browser
from .desk.tools_config import ToolsConfig
from .engine import EngineError
from .mobile import Mobile, MobileError
from .remote import COOKIE as REMOTE_COOKIE, Remote, RemoteError

UI = Path(__file__).resolve().parent / "ui" / "index.html"
DESK_UI = Path(__file__).resolve().parent / "ui" / "desk.html"
# 手机端一条消息最多 48 MiB（sb/mobile.py 和安卓端 Proto.java 的 MESSAGE_LIMIT），给请求头留出余量
MOBILE_FILE_LIMIT = 40 * 1024 * 1024
TERMINAL_POSTS = {"desk/terminal_open", "desk/terminal_write", "desk/terminal_resize", "desk/terminal_close"}
TERMINAL_WRITE_LIMIT = 64 * 1024

PICK_PS = r"""
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object System.Windows.Forms.Form
$f.TopMost = $true; $f.ShowInTaskbar = $false; $f.Opacity = 0; $f.StartPosition = 'CenterScreen'
$f.Show(); $f.Activate()
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = '选择文件夹（需要的话可以点「新建文件夹」）'
$d.ShowNewFolderButton = $true
$r = $d.ShowDialog($f)
$f.Close()
if ($r -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; [Console]::Out.Write($d.SelectedPath) }
"""


def pick_folder() -> str:
    """弹出系统自带的「选择文件夹」窗口。"""
    import base64
    enc = base64.b64encode(PICK_PS.encode("utf-16-le")).decode("ascii")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-EncodedCommand", enc],
                       capture_output=True, timeout=600, creationflags=0x08000000 if os.name == "nt" else 0)
    return r.stdout.decode("utf-8", "replace").strip()


def find_editor() -> str | None:
    # Windows 的 bin/code.cmd 和 bin/code 都是脚本，直接启动同一安装目录下的 Code.exe。
    for name in ("code.cmd", "code"):
        launcher = shutil.which(name)
        if not launcher:
            continue
        if os.name != "nt" or launcher.lower().endswith(".exe"):
            return launcher
        exe = Path(launcher).parent.parent / "Code.exe"
        if exe.is_file():
            return str(exe)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        exe = Path(local) / "Programs" / "Microsoft VS Code" / "Code.exe"
        if exe.is_file():
            return str(exe)
    return None


def open_folder(cwd: str) -> None:
    os.startfile(cwd)


def open_editor(cwd: str) -> None:
    editor = find_editor()
    if not editor:
        raise UserError("找不到 VS Code，请先安装它")
    subprocess.Popen([editor, cwd], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _is_disconnect(exc: OSError) -> bool:
    return (isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
            or getattr(exc, "winerror", None) in (10053, 10054))


def _terminal_size(cols, rows):
    if type(cols) is not int or type(rows) is not int or not (2 <= cols <= 500 and 2 <= rows <= 200):
        raise UserError("终端列数须为 2–500，行数须为 2–200，且均为整数")
    return cols, rows


def _desk_send(desk, body, client=None):
    tid, text = body.get("thread", ""), body.get("text", "")
    provider, composer = body.get("provider", ""), body.get("composer")
    files = body.get("attachments") or []
    if not isinstance(text, str):
        raise ValueError("消息须为文字")
    command = desk.parse_command(text)
    # 引用和评审会排在正文前面，不能让它们把内置命令变成发给工具的普通消息。
    if isinstance(composer, dict) and (composer.get("quotes") or composer.get("reviews")):
        raw = composer.get("body", "")
        if not isinstance(raw, str):
            raise ValueError("消息须为文字")
        original = desk.parse_command(raw)
        if original and original[0] == "model":
            command = original
        elif original:
            raise ValueError("请先去掉引用和评审，再用内置命令")
    if not command:
        return {"item": desk.send(tid, text, provider, body.get("model") or "", body.get("mode") or "default",
                                  files, "queue" if body.get("follow") == "queue" else "steer", composer,
                                  effort=body.get("effort"), effort_reset=body.get("effort_reset") is True,
                                  client=client)}
    if files and command[0] != "model":
        raise ValueError("内置命令不能带附件")
    name, arg = command
    result = {"command": name}
    if name == "clear":
        result["item"] = desk.clear_session(tid)
    elif name == "compact":
        result["item"] = desk.compact(tid)
    elif name == "side":
        result["side_id"] = desk.start_side(tid, arg, provider or None, body.get("model"), body.get("effort"))["id"]
    elif name == "model":
        result["model"] = arg
    return result


# 每个地址只接收声明过的字段。文件选择也只传状态列表中的编号。
# 工具还在跑时再发消息，默认插进这一轮：手上这一步做完就读到，和各家自己的命令行一样。
# mode 是长期记住的权限档：空着表示每个对话各记各的；选了就所有对话都用它，直到用户再改。
# resume：同桥重启后，接着做被打断的那一轮（on / off）。默认开，和 T3 Code 的 continueThreadsAfterServerUpdate 一致。
_CHAT_DEFAULTS = {"follow": "steer", "sendKey": "enter", "theme": "system", "mode": "", "resume": "on"}
_SETTINGS = {
    "about": {}, "tools": {}, "preferences": {}, "connect": {}, "connect_login": {"tool": str},
    "connect_one": {"tool": str}, "connect_logout": {"tool": str}, "connect_config": {"tool": str},
    "connect_prefs": {"tool": str, "enabled": bool, "exe": str, "model": str, "effort": str},
    "save_preferences": {"keys": dict, "tools": str, **dict.fromkeys(_CHAT_DEFAULTS, str)},
    "open_web": {"url": str},
    "server_add": {"name": str, "config": dict},
    "server_update": {"name": str, "config": dict},
    "server_remove": {"name": str},
    "server_enabled": {"name": str, "enabled": bool},
    "skill_hidden": {"provider": str, "name": str, "hidden": bool},
    "server_hidden": {"provider": str, "name": str, "hidden": bool},
    "scripts": {"thread": str},
    "script_run": {"thread": str, "name": str},
    "script_confirm": {"thread": str, "fingerprint": str},
    "vcs_status": {"thread": str},
    "vcs_commit": {"thread": str, "snapshot": str, "message": str, "files": list},
    "vcs_push": {"thread": str, "snapshot": str},
    "vcs_pull": {"thread": str, "snapshot": str},
    "vcs_pr": {"thread": str, "snapshot": str, "title": str, "body": str},
    "open_pr": {"thread": str, "ticket": str},
    "vcs_create": {"thread": str, "snapshot": str, "name": str},
    "vcs_switch": {"thread": str, "snapshot": str, "name": str},
}


def _version():
    package = Path(__file__).resolve().parent
    # git archive 会替换 VERSION 里的占位符，安装目录不需要 .git 或 Git 程序。
    try:
        version = (package / "VERSION").read_text(encoding="ascii").strip()
        if re.fullmatch(r"[0-9a-fA-F]{4,40}", version):
            return version
    except (OSError, UnicodeError):
        pass
    root = package.parent
    try:
        if (root / ".git").exists():
            return vcs._git(root, f"--git-dir={root / '.git'}", "rev-parse", "--short", "HEAD")
    except vcs.VcsError:
        pass
    return "未知（没有可用的 Git 版本信息）"


def _vcs_view(cwd):
    try:
        info = vcs.status(cwd)
    except vcs.VcsError as exc:
        if "not a git repository" in str(exc):
            return {"repo": False}
        raise
    branches = vcs.branches(cwd)
    branch = info["branch"]
    remotes = vcs._git(cwd, "remote").splitlines()
    remote, target = "origin", branch
    if branch:
        merge = vcs._git(cwd, "config", "--get-all", f"branch.{branch}.merge", missing=True)
        if merge:
            remote = vcs._git(cwd, "config", "--get", f"branch.{branch}.remote", missing=True)
            target = merge.removeprefix("refs/heads/")
    if remote not in remotes or remote.startswith("-") or not target or "\n" in target:
        remote = None
    # gh 自动选择仓库。多个远程时不能用推送目标猜测它的选择。
    pr_remote = remotes[0] if len(remotes) == 1 else None
    urls = {}
    for name in {remote, pr_remote} - {None}:
        urls[name] = vcs._git(cwd, "remote", "get-url", "--", name)
    prefix = vcs._git(cwd, "rev-parse", "--show-prefix")
    files = sorted({p for key in ("staged", "unstaged", "untracked")
                    for p in info[key] if p.startswith(prefix)})
    view = dict(info, repo=True, files=files, branches=branches["branches"], base=branches["default"],
                remote=remote, target=target, pr_remote=pr_remote)
    # 不把带凭据的地址发给页面。确认期间切换仓库、目标或提交后必须刷新。
    head = vcs._git(cwd, "rev-parse", "--verify", "--quiet", "HEAD", missing=True)
    raw = json.dumps([str(cwd), view, urls, head], sort_keys=True)
    view["snapshot"] = hashlib.sha256(raw.encode()).hexdigest()
    return view


def _vcs_action(cwd, action, b):
    view = _vcs_view(cwd)
    if action == "vcs_status":
        return view
    if not view["repo"] or view["snapshot"] != b["snapshot"]:
        raise UserError("仓库状态变了，请刷新后重新确认")
    if action == "vcs_commit":
        files, ids = view["files"], b["files"]
        if not ids or any(type(i) is not int or not 0 <= i < len(files) for i in ids):
            raise UserError("请勾选本项目里有改动的文件")
        prefix = vcs._git(cwd, "rev-parse", "--show-prefix")
        paths = [files[i].removeprefix(prefix) for i in sorted(set(ids))]
        return {"commit": vcs.commit(cwd, b["message"], None if len(paths) == len(files) else paths)}
    if action == "vcs_push":
        if view["behind"]:
            raise UserError("本地分支落后，请先拉取再推送")
        if not view["remote"]:
            raise UserError("请先配置上游或 origin 远程仓库")
        return {"target": vcs.push(cwd)}
    if action == "vcs_pull":
        if not view["upstream"] or not view["remote"]:
            raise UserError("请先配置上游分支")
        return {"conflicts": vcs.pull_rebase(cwd)}
    if action == "vcs_pr":
        if not view["pr_remote"] or not view["branch"]:
            raise UserError("需要一个明确的远程仓库和当前分支")
        return {"url": vcs.pull_request(cwd, b["title"], b["body"], view["base"])}
    if action == "vcs_create":
        vcs.create_branch(cwd, b["name"])
    elif action == "vcs_switch":
        vcs.switch_branch(cwd, b["name"])
    return {"ok": True}


_KEYS = {"find": "Ctrl+F", "model": "Ctrl+Shift+M", "effort": "Ctrl+Shift+E", "permission": "Ctrl+Shift+A",
         "background": "Ctrl+Enter", "new": "Ctrl+Alt+N", "usage": "Ctrl+U", "next": "Ctrl+Alt+ArrowDown", "previous": "Ctrl+Alt+ArrowUp"}
_SHORTCUT = re.compile(r"(?:(?:Ctrl\+(?:Alt\+)?|Alt\+)(?:Shift\+)?(?:[A-Z0-9]|Enter|Arrow(?:Up|Down|Left|Right)|F(?:[1-9]|1[0-2]))|F(?:[1-9]|1[0-2]))")


def _preferences(data):
    if not isinstance(data, dict) or data.get("tools") not in ("expanded", "line", "successful", "hidden", "zen"):
        raise ValueError("请选择工具调用怎么显示")
    data = {**_CHAT_DEFAULTS, **data}
    if data["follow"] not in ("queue", "steer"):
        raise ValueError("请选择排队或插话")
    if data["sendKey"] not in ("enter", "ctrl"):
        raise ValueError("请选择发送键")
    if data["theme"] not in ("light", "dark", "system"):
        raise ValueError("请选择主题")
    if data["mode"] not in ("", "default", "ask", "edits", "auto", "full"):
        raise ValueError("请选择权限")
    if data["resume"] not in ("on", "off"):
        raise ValueError("请选择重启后要不要接着做")
    keys = data.get("keys")
    if not isinstance(keys, dict) or not keys.keys() <= _KEYS.keys():
        raise ValueError("不认识这个命令")
    assigned = {"Ctrl+Shift+Enter", "Ctrl+K", "Ctrl+S", "Ctrl+Z", "Ctrl+Shift+V"}
    for key in {**_KEYS, **keys}.values():
        if key == "":
            continue
        if not isinstance(key, str) or not _SHORTCUT.fullmatch(key):
            raise ValueError("快捷键格式不对")
        if key in assigned:
            raise ValueError("快捷键已经被占用")
        assigned.add(key)
    return {k: data[k] for k in _SETTINGS["save_preferences"]}


class _DeskSettings:
    def __init__(self, app, port):
        self.app = app
        self.port = port
        self.scripts = None
        self.lock = threading.Lock()
        self.git_locks = {}
        self.pr_links = {}

    def handle(self, action, b):
        schema = _SETTINGS[action]
        if action == "save_preferences" and isinstance(b, dict):
            # 旧页面（升级前打开的、手机上没刷新的）不知道新加的项：没带的沿用已存的，不能把它们冲回默认
            try:
                saved = json.loads((self.app.env.state / "desk-preferences.json").read_text("utf-8"))
                kept = {k: saved[k] for k in _CHAT_DEFAULTS if isinstance(saved, dict) and isinstance(saved.get(k), str)}
            except (OSError, ValueError, RecursionError):
                kept = {}
            b = {**_CHAT_DEFAULTS, **kept, **b}
        if (not isinstance(b, dict) or b.keys() != schema.keys()
                or any(type(b[k]) is not kind for k, kind in schema.items())):
            raise UserError("参数不对，项目和工作区只能由后台根据对话确定")
        if action == "open_web":
            url = b["url"]
            check_browser_url(url, (self.port,))
            if re.search(r'[\s"<>]', url):
                raise UserError("网址里有不支持的字符")
            try:
                os.startfile(url)
            except OSError:
                raise UserError("没能打开系统默认浏览器") from None
            return {"ok": True}
        env = self.app.env
        if action in ("preferences", "save_preferences"):
            path = env.state / "desk-preferences.json"
            with self.lock:
                if action == "preferences":
                    try:
                        saved = json.loads(path.read_text("utf-8"))
                        keys = saved.get("keys") if isinstance(saved, dict) else None
                        if isinstance(keys, dict) and "effort" not in keys and _KEYS["effort"] in keys.values():
                            keys["effort"] = ""  # 老用户已自定义这个键，保留原绑定。
                        return _preferences(saved)
                    except (FileNotFoundError, ValueError, RecursionError):
                        return {"keys": {}, "tools": "line", **_CHAT_DEFAULTS}
                prefs = _preferences(b)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(prefs), "utf-8")
                tmp.replace(path)
                return prefs
        if action == "about":
            return {"version": _version(), "state": str(env.state)}
        if action == "connect":   # 工具接入页：各家装没装、登没登录
            return {"tools": connect.status()}
        if action in ("connect_one", "connect_logout", "connect_prefs", "connect_config"):
            try:
                if action == "connect_one":   # 一家一家查，页面先画出卡片，查好一家填一家
                    return connect.check(b["tool"])
                if action == "connect_logout":
                    return connect.logout(b["tool"])
                if action == "connect_config":   # DeepSeek Harness 的模型写在它自己的配置里
                    return connect.reveal_config(b["tool"])
                return tool_prefs.save(b["tool"], enabled=b["enabled"], exe=b["exe"], model=b["model"], effort=b["effort"])
            except ValueError as e:
                raise UserError(str(e)) from None
        if action == "connect_login":
            try:
                return connect.login(b["tool"])
            except ValueError as e:
                raise UserError(str(e)) from None
            except OSError as e:
                raise UserError(f"没能打开登录窗口：{e.strerror or e}") from None
        if "thread" not in b:
            tools = ToolsConfig(env.state, env.home)
            if action == "tools":
                issues = []
                return dict(servers=tools.list_servers(), discovered=tools.discover_servers(issues=issues),
                            skills=tools.list_skills(issues=issues), issues=issues,
                            hidden_servers={p: tools.hidden_servers(p) for p in ("claude", "codex")})
            change = {"server_add": tools.add_server, "server_update": tools.update_server,
                      "server_remove": tools.remove_server, "server_enabled": tools.set_enabled,
                      "skill_hidden": tools.set_skill_hidden, "server_hidden": tools.set_server_hidden}
            change[action](**b)
            return {"ok": True}

        tid = b["thread"]
        thread = self.app.desk.store.thread(tid)
        if not thread or thread["archived"]:
            raise UserError("找不到对话或对话已归档")
        if action == "open_pr":
            # 系统浏览器只打开该对话最近一次由 gh 返回并经 vcs 检查的 PR 地址。
            with self.lock:
                ticket, url = self.pr_links.get(tid, (None, None))
            if ticket != b["ticket"]:
                raise UserError("PR 链接已过期")
            os.startfile(url)
            return {"ok": True}
        cwd = thread["cwd"]
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise UserError("找不到这个对话的项目目录")
        if action.startswith("vcs_"):
            # HTTP 服务器按请求分线程。这里只串行化同一目录的操作。
            directory = Path(cwd).resolve()
            with self.lock:
                lock = self.git_locks.setdefault(directory, threading.Lock())
            with lock:
                result = _vcs_action(cwd, action, b)
                if action == "vcs_pr":
                    result["ticket"] = secrets.token_urlsafe(24)
                    with self.lock:
                        self.pr_links[tid] = result["ticket"], result["url"]
                return result
        with self.lock:
            if self.scripts is None:
                self.scripts = getattr(self.app, "project_scripts", None)
                if self.scripts is None:  # 独立提供 Desk 和终端的嵌入方
                    self.scripts = ProjectScripts(env.state, self.app.terminals)
                    if self.app.desk.settle_hook is None:
                        self.app.desk.settle_hook = self.scripts.settle
        if action == "scripts":
            return self.scripts.describe(cwd)
        if action == "script_confirm":
            self.scripts.confirm(cwd, b["fingerprint"])
            return {"ok": True}
        return self.scripts.run_action(tid, cwd, b["name"])


# 手机端的绑定和开关，只给电脑上的页面用。
_REMOTE = {"remote/pair": {"code": str, "label": str}, "remote/unpair": {}, "remote/enter": {}, "remote/probe": {}}
_MOBILE = {"mobile/config": {"url": str, "on": bool}, "mobile/add": {}, "mobile/cancel": {}, "mobile/remove": {"dev": str}}

# 参数按白名单接收。多模型只认新建流程已经保存的对话编号。
_SIDEBAR_POST = {
    "unpin": {"thread": str}, "wake": {"thread": str}, "reorder_pinned": {"ids": list},
    "snooze": {"thread": str, "until": (int, float, str)}, "undo": {"token": str},
    "group_create": {"name": str}, "group_rename": {"group_id": str, "name": str},
    "group_delete": {"group_id": str}, "group_add": {"thread": str, "group_id": str},
    "group_remove": {"thread": str}, "group_pin": {"group_id": str}, "group_settle": {"group_id": str},
    "group_snooze": {"group_id": str, "until": (int, float, str)},
    "set_snooze_presets": {"presets": list}, "snooze_time": {"preset": dict},
    "suggestion_clear": {"thread": str}, "suggestions_enabled": {"on": bool},
    "send_multi": {"thread": str, "text": str, "models": list, "mode": str, "effort": str, "confirm": bool},
}


def _project_directory(cwd):
    path = os.path.normpath(str(cwd or "").strip().strip('"'))
    if not os.path.isabs(path) or not os.path.isdir(path):
        raise UserError("项目目录要选本机上已有的文件夹")
    return path


def _sidebar_post(desk, action, body):
    if not isinstance(body, dict):
        raise UserError("需要一组参数")
    if action == "send_multi":
        body = {"mode": "default", "effort": "", "confirm": False, **body}
    schema = _SIDEBAR_POST[action]
    if body.keys() != schema.keys() or any(
            type(body[k]) not in (kind if isinstance(kind, tuple) else (kind,)) for k, kind in schema.items()):
        raise UserError("参数不对，请勿指定项目路径")
    tid, gid = body.get("thread"), body.get("group_id")
    if action == "send_multi":
        thread = desk.store.thread(tid)
        if not thread or thread["archived"] or thread["kind"]:
            raise UserError("请先选择项目，新建对话")
        cwd = _project_directory(thread["cwd"])
        if len(body["models"]) < 2:
            raise UserError("请至少选择两个模型")
        return desk.send_multi(cwd, body["text"], body["models"], body["mode"], confirm=body["confirm"], effort=body["effort"])
    if action == "undo":
        return {"undone": desk.undo(body["token"])}
    if action == "unpin":
        return {"undo_token": desk.unpin(tid)}
    if action == "snooze":
        return {"undo_token": desk.snooze(tid, body["until"])}
    if action == "group_create":
        return {"group": desk.group_create(body["name"])}
    if action == "group_rename":
        return {"group": desk.group_rename(gid, body["name"])}
    if action == "group_add":
        return {"thread": desk.group_add(tid, gid)}
    if action == "group_remove":
        return {"thread": desk.group_remove(tid)}
    if action == "group_settle":
        return {"undo_token": desk.group_settle(gid)}
    if action == "group_snooze":
        return {"undo_token": desk.group_snooze(gid, body["until"])}
    if action == "snooze_time":
        return {"until": desk.snooze_time(body["preset"])}
    if action == "suggestions_enabled":
        return {"on": desk.suggestions_enabled(body["on"])}
    if action == "wake":
        desk.wake(tid)
    elif action == "reorder_pinned":
        desk.reorder_pinned(body["ids"])
    elif action == "group_delete":
        desk.group_delete(gid)
    elif action == "group_pin":
        desk.group_pin(gid)
    elif action == "set_snooze_presets":
        desk.set_snooze_presets(body["presets"])
    elif action == "suggestion_clear":
        desk.clear_suggestion(tid)
    return {}


# 转发对方的页面时写进去的一小段：告诉页面它是被远程打开的；再兜底给一个「回到本机」。
# 页面是对方那台电脑的同桥给的：它要是旧版，不认识「远程」，页面里就没有「回到本机」，托盘菜单的切换它也不理，
# 窗口会一直停在远程里。所以这个按钮由本机这边加，不看对方是什么版本（对方页面自己画了切换条就不加）。
_REMOTE_MARK = """<script>window.sbRemote=__INFO__;
addEventListener("load",function(){setTimeout(function(){
if(document.getElementById("remote-bar")||document.getElementById("remote-leave-fallback"))return;
var leave=function(){fetch("/api/remote/leave",{method:"POST"}).finally(function(){location.replace("/")})};
var b=document.createElement("button");b.id="remote-leave-fallback";b.textContent="回到本机";b.title="对方电脑上的同桥是旧版，装新版后这里会换成完整的切换条";
b.style.cssText="position:fixed;left:12px;bottom:56px;z-index:2147483647;padding:6px 14px;border-radius:8px;border:1px solid #888;background:#fff;color:#111;font:13px system-ui,sans-serif;cursor:pointer;box-shadow:0 2px 8px #0003";
b.onclick=leave;document.body.appendChild(b);
if(typeof remoteToggle==="undefined"&&window.sbDesktop&&sbDesktop.onRemoteToggle)sbDesktop.onRemoteToggle(leave);
},3000)});
(function(){
var raw=window.fetch,last=null,text="null",link;
function ask(){return raw.call(window,"/api/remote/health").then(function(r){return r.ok?r.json():null}).then(function(d){
if(d){var t=JSON.stringify(d.health===undefined?null:d.health);
if(t!==text){text=t;last=JSON.parse(t);if(typeof link.onhealth==="function"){try{link.onhealth(last)}catch(e){console.error(e)}}}}
return d},function(){return null})}
link=window.sbLink={kind:"pc",onhealth:null,health:function(){return last},
probe:function(){raw.call(window,"/api/remote/probe",{method:"POST"}).then(ask,function(){})}};
function look(){if(!document.hidden)ask()}
setInterval(look,2000);document.addEventListener("visibilitychange",look);ask();
window.fetch=function(input,init){
if(!init||typeof init.sbStage!=="function")return raw.apply(window,arguments);
var tell=init.sbStage,tag="",bytes=crypto.getRandomValues(new Uint8Array(12)),opts=Object.assign({},init),seen=0,done=false,i;
for(i=0;i<bytes.length;i++)tag+=(bytes[i]+256).toString(16).slice(1);
delete opts.sbStage;
opts.headers=new Headers(init.headers||(input instanceof Request?input.headers:undefined));opts.headers.set("X-SB-Req",tag);
var timer=setInterval(function(){ask().then(function(d){
var at=done||!d||!d.stages?0:d.stages[tag]==="host"?2:d.stages[tag]==="relay"?1:0;
while(seen<at){seen++;try{tell(seen===1?"relay":"host")}catch(e){console.error(e)}}})},400);
var stop=function(){done=true;clearInterval(timer)},going=raw.call(window,input,opts);
going.then(stop,stop);
return going};
})();</script>"""

# 窗口在「远程」里、对方连不上时给的那一页。四步从前往后列出来：过了的打勾，卡住的那一步下面写原因。
_REMOTE_DOWN = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>同桥 · 远程</title>
<style>body{font:15px/1.7 system-ui,"Microsoft YaHei",sans-serif;margin:0;display:grid;place-items:center;min-height:100vh;
background:#f6f6f7;color:#1c1c1f;--ok:#1a7f37;--bad:#c62828;--dim:#6b6b76;--line:#8884}
@media(prefers-color-scheme:dark){body{background:#0b0b0d;color:#e8e8ec;--ok:#4cc38a;--bad:#ff7b72;--dim:#9a9aa6}}
main{width:min(520px,100vw);box-sizing:border-box;padding:24px;text-align:center}button{font:inherit;padding:8px 18px;margin:8px 6px;border-radius:8px;
border:1px solid #8884;background:transparent;color:inherit;cursor:pointer}
ol{list-style:none;margin:18px 0;padding:0;text-align:left;border:1px solid var(--line);border-radius:10px}
li{display:grid;grid-template-columns:22px 1fr auto;gap:0 8px;padding:9px 14px;border-top:1px solid var(--line)}li:first-child{border-top:0}
li i{font-style:normal;font-weight:700}li em{font-style:normal;font-size:13px;color:var(--dim)}
li small{grid-column:2/4;font-size:13px;color:var(--dim)}
li.ok i{color:var(--ok)}li.bad i,li.bad em{color:var(--bad)}li.todo{color:var(--dim)}</style></head><body><main>
<h2>连不上「__LABEL__」</h2><p id="why">__WHY__</p><ol id="steps" hidden></ol>
<button onclick="location.reload()">再试一次</button>
<button id="back" onclick="fetch('/api/remote/leave',{method:'POST'}).finally(()=>location.replace('/'))">回到本机</button>
</main><script>(function(){
var first=__DATA__,down=false,order=["net","relay","host","handshake"],names=["这台电脑的网络","中转服务器","另一台电脑","建立连接"];
function took(n){return n==null?"":n<1000?n+" 毫秒":(n/1000).toFixed(1)+" 秒"}
function ready(h){return !!h&&h.state==="online"&&h.step==="ready"}
function draw(h){
var list=document.getElementById("steps"),p=document.getElementById("why");
if(!h||h.state==="revoked"||h.state==="off"){list.hidden=true;p.hidden=false;p.textContent=(h&&h.why)||first.why;return}
var at=h.step==="ready"?4:Math.max(0,order.indexOf(h.step));
list.textContent="";
names.forEach(function(name,i){
var li=document.createElement("li"),mark=document.createElement("i"),label=document.createElement("span"),note=document.createElement("em");
var trying=i===at&&(h.step==="handshake"||!h.code);
li.className=i<at?"ok":i>at?"todo":trying?"wait":"bad";
mark.textContent=i<at?"✓":i>at?"·":trying?"…":"✕";
label.textContent=name;
note.textContent=i<at?(i===1?took(h.relay_ms):i===2?took(h.host_ms):""):i>at?"":trying?"正在进行":"卡在这里";
li.append(mark,label,note);
if(i===at&&h.why){var why=document.createElement("small");why.textContent=h.why;li.appendChild(why)}
list.appendChild(li)});
list.hidden=false;p.hidden=at<4;p.textContent=first.why}
function look(){if(document.hidden)return;
fetch("/api/remote/health").then(function(r){if(r.status===403)location.replace("/");return r.ok?r.json():null}).then(function(d){
if(!d)return;
if(ready(d.health)){if(down)location.reload();return}
down=true;draw(d.health)}).catch(function(){})}
draw(first.health);down=!ready(first.health);
setInterval(look,3000);document.addEventListener("visibilitychange",look);
})();</script></body></html>"""


def _remote_down(label: str, why: str, health: dict | None = None) -> str:
    """窗口在「远程」里、对方连不上时给的一页：一步步列出走到了哪、卡在哪，能重试、能回本机；连上了它自己重新载入。"""
    import html as _html
    parts = {"LABEL": _html.escape(label or "另一台电脑"), "WHY": _html.escape(why),
             "DATA": json.dumps({"health": health, "why": why}, ensure_ascii=False).replace("<", "\\u003c")}
    return re.sub("__(LABEL|WHY|DATA)__", lambda m: parts[m.group(1)], _REMOTE_DOWN)


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(24)
    quit_event = threading.Event()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # 不往控制台刷访问日志
            pass

        def handle(self):
            # HTTP 长连接等下一条请求时，浏览器也可能直接断开。
            try:
                super().handle()
            except OSError as e:
                if not _is_disconnect(e):
                    raise

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", cookie: str = ""):
            self.send_response(code)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; img-src 'self' data:")
            # 响应头也会写入连接。断开后直接结束，避免接口再尝试发送 500。
            try:
                self.end_headers()
                self.wfile.write(body)
            except OSError as e:
                if not _is_disconnect(e):
                    raise
                self.close_connection = True

        # ---------- 远程：窗口切过去以后，请求全部转给另一台电脑（sb/remote.py） ----------
        def _remote_mode(self) -> bool:
            """带着本机发的口令（Cookie，只发给切到远程的那个窗口）的请求才转。别的程序、别的浏览器没有它。"""
            if not made_remote:
                return False
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == REMOTE_COOKIE:
                    return self._terminal_origin_ok() and made_remote[0].inside(value)
            return False

        def _forward(self, method: str):
            r = made_remote[0]
            path = urllib.parse.urlparse(self.path).path
            body = b""
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 40 * 1024 * 1024:
                    self.close_connection = True
                    return self._json({"error": "请求太大"}, 413)
                body = self.rfile.read(n) if n else b""
            if path == "/api/remote/leave":         # 切回本机：收回口令，窗口再刷新就是本机的页面
                r.leave()
                return self._send(200, b'{"ok": true}', cookie=f"{REMOTE_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            if path == "/api/remote":
                return self._json({**r.view(), "inside": True, "health": r.health()})
            # 连得怎么样、重新检测：问的是这台电脑到对方的这条路，本机自己答，不转给对方
            if path == "/api/remote/health" and method == "GET":
                return self._json(r.pulse())
            if path == "/api/remote/probe" and method == "POST":
                r.probe()
                return self._json({})
            page = method == "GET" and path in ("/", "/desk", "/desk.html")
            if page:            # 明知道这会儿不通，就不去试了（试要十几秒，窗口里一片空白）：直接说卡在哪，通了那一页自己会重新载入
                health = r.health()
                if health and health["state"] != "online":
                    return self._send(200, _remote_down(r.view().get("label", ""), health["why"], health).encode("utf-8"),
                                      "text/html; charset=utf-8")
            # 页面想知道这个请求走到哪了，就给它起个标记放在这个头里（只在本机用，不转给对方）
            tag = self.headers.get("X-SB-Req") or ""
            try:
                status, ctype, data = r.request(method, self.path, body, tag if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", tag) else "")
            except RemoteError as e:
                if page:        # 连不上：给一页说明，能重试、能回本机（不然窗口就卡在一片空白上）
                    return self._send(200, _remote_down(r.view().get("label", ""), str(e), r.health()).encode("utf-8"),
                                      "text/html; charset=utf-8")
                return self._json({"error": str(e)}, 502)
            if page and ctype.split(";")[0].strip() == "text/html":
                # 告诉对方的页面：它是被另一台电脑远程打开的（文件要下载过来、选文件夹的窗口不能用……）
                mark = _REMOTE_MARK.replace("__INFO__", json.dumps({"label": r.view().get("label", "")}, ensure_ascii=False).replace("<", "\\u003c"))
                html = data.decode("utf-8", "replace")
                at = html.find("<head>")
                data = (html[:at + 6] + mark + html[at + 6:] if at >= 0 else mark + html).encode("utf-8")
            self._send(status if 200 <= status <= 599 else 502, data, ctype or "application/octet-stream")

        def _android_update(self, apk):
            """手机自己更新用：android/build.py --publish 放进数据目录的最新安装包和它的版本号。"""
            folder = app.env.state / "android-update"
            try:
                meta = json.loads((folder / "app.json").read_text("utf-8"))
                if not isinstance(meta, dict) or type(meta.get("versionCode")) is not int:
                    raise ValueError
            except (OSError, ValueError):
                return self._json({"versionCode": 0})
            if not apk:
                return self._json({k: meta.get(k) for k in ("versionCode", "versionName", "size", "sha256")})
            try:
                data = (folder / "app.apk").read_bytes()
            except OSError:
                return self._json({"error": "安装包不见了"}, 404)
            return self._send(200, data, "application/vnd.android.package-archive")

        def _local_file(self, q):
            """对话里提到的本机文件：手机上点了就下载到手机，对话里的 ![图](路径) 也从这里取图。
            只读文件内容，不在电脑上打开、不执行。网页、SVG 这类文件按附件发，加上禁止执行脚本的限制。"""
            thread = app.desk.store.thread(q.get("thread", [""])[0])
            if not thread:
                return self._json({"error": "没有这个对话"}, 404)
            try:
                d = local_links.downloadable(q.get("href", [""])[0], thread["cwd"])
                size = os.path.getsize(d["path"])
            except local_links.LinkError as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": f"读不了这个文件：{e.strerror or e}"}, 400)
            if self.headers.get("X-SB-Mobile") and size > MOBILE_FILE_LIMIT:
                return self._json({"error": f"这个文件有 {size / 1048576:.0f} MB，手机上一次最多下 "
                                            f"{MOBILE_FILE_LIMIT // 1048576} MB"}, 413)
            import mimetypes
            ctype = mimetypes.guess_type(d["name"])[0] or "application/octet-stream"
            try:
                f = open(d["path"], "rb")
            except OSError as e:
                return self._json({"error": f"读不了这个文件：{e.strerror or e}"}, 400)
            with f:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(d["name"]))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                try:
                    self.end_headers()
                    left = size
                    while left > 0:
                        chunk = f.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except OSError as e:
                    if not _is_disconnect(e):
                        raise
                    self.close_connection = True

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            return host in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")

        def _terminal_origin_ok(self):
            origin = self.headers.get("Origin")
            return self.client_address[0] == "127.0.0.1" and (
                origin is None or origin.lower() == "http://" + self.headers["Host"].lower())

        def _local_page(self):
            # 绑定手机等于交出整台电脑的操作权：只认电脑上的页面，不认手机和对话里的 AI。
            return (self._terminal_origin_ok() and self.headers.get("X-SB-Thread") is None
                    and self.headers.get("X-SB-Mobile") is None)

        def _client_disconnected(self):
            # 页面切走时尽早退订。窥看连接，不消耗下一条 HTTP 请求。
            try:
                if not select.select([self.connection], [], [], 0)[0]:
                    return False
                return not self.connection.recv(1, socket.MSG_PEEK)
            except OSError as e:
                if not _is_disconnect(e):
                    raise
                return True

        def _terminal_events(self, terminal, after, timeout):
            deadline = time.monotonic() + timeout
            # 先订阅再查历史，队列只负责唤醒。所有页面都从同一份带序号的历史读取。
            stream = terminal.subscribe(replay=False)
            try:
                result = terminal.events_after(after)
                while not result["chunks"] and not result["exited"] and not result.get("reset"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        stream.get(timeout=min(0.25, remaining))
                    except queue.Empty:
                        if self._client_disconnected():
                            self.close_connection = True
                            return
                        continue
                    result = terminal.events_after(after)
            finally:
                terminal.unsubscribe(stream)
            return self._json(result)

        def _terminal_get(self, path, q):
            if not self._terminal_origin_ok():
                return self._json({"error": "只接受本机访问"}, 403)
            tid = q.get("thread", [""])[0]
            manager = app.terminals
            try:
                if path == "/api/desk/terminals":
                    items = []
                    for number in manager.list(tid):
                        terminal = manager.get(tid, number)
                        alive = terminal.alive
                        items.append({"id": number, "alive": alive, "shell": terminal.shell,
                                      "exit_code": None if alive else terminal.exit_code})
                    return self._json({"terminals": items})
                number = int(q.get("id", [""])[0])
                after = int(q.get("after", ["0"])[0])
                wait = float(q.get("wait", ["20"])[0])
                if number < 1 or after < 0 or not wait >= 0:
                    raise ValueError
                terminal = manager.get(tid, number)
            except ValueError:
                raise UserError("终端编号、输出序号或等待时间无效") from None
            except KeyError:
                return self._json({"error": "没有这个终端"}, 404)
            return self._terminal_events(terminal, after, min(20.0, wait))

        def _terminal_post(self, act, body):
            if not isinstance(body, dict) or not isinstance(body.get("thread"), str):
                raise UserError("请指定对话")
            tid = body["thread"]
            try:
                if act == "desk/terminal_open":
                    if body.keys() - {"thread", "cols", "rows"}:
                        raise UserError("打开终端只能指定对话和行列数")
                    cols, rows = _terminal_size(body.get("cols", 120), body.get("rows", 30))
                    return self._json({"id": app.open_terminal(tid, cols, rows)})
                number = body.get("id")
                if type(number) is not int or number < 1:
                    raise UserError("请指定有效的终端编号")
                terminal = app.terminals.get(tid, number)
                if act == "desk/terminal_write":
                    data = body.get("data")
                    if not isinstance(data, str) or len(data.encode("utf-8")) > TERMINAL_WRITE_LIMIT:
                        raise UserError("终端输入须为字符串，每次最多 64 KB")
                    terminal.write(data)
                elif act == "desk/terminal_resize":
                    terminal.resize(*_terminal_size(body.get("cols"), body.get("rows")))
                else:
                    # 保留退出状态和最后的输出，直到 App.stop 统一移除。
                    terminal.close()
            except KeyError:
                message = "没有这个对话" if act == "desk/terminal_open" else "没有这个终端"
                return self._json({"error": message}, 404)
            except (ValueError, RuntimeError, OSError) as e:
                raise UserError(str(e)) from None
            return self._json({"ok": True})

        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "只接受本机访问"}, 403)
            if self._remote_mode():
                return self._forward("GET")
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            try:
                if u.path in ("/", "/desk", "/desk.html"):   # 首页就是对话台；同步设置在里面打开（/sync）
                    html = DESK_UI.read_text("utf-8").replace("__SB_TOKEN__", token)
                    return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                if u.path == "/ui/vt.js":
                    return self._send(200, DESK_UI.with_name("vt.js").read_bytes(), "text/javascript; charset=utf-8")
                if u.path in ("/sync", "/index.html"):
                    html = UI.read_text("utf-8").replace("__SB_TOKEN__", token)
                    return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                if u.path == "/api/ping":
                    return self._json({"app": "syncbridge"})
                if u.path == "/ghost.png":
                    return self._send(200, (app.env.state / "ghost-folder.png").read_bytes(), "image/png")
                # 图片缩略图由 <img> 加载，浏览器不会带自定义请求头：只有这一个接口允许把口令放在地址里
                header_ok = self.headers.get("X-SB-Token") == token
                query_ok = (u.path in ("/api/desk/attachment", "/api/desk/local-file")
                            and secrets.compare_digest(q.get("t", [""])[0], token))
                if not (header_ok or query_ok):
                    return self._json({"error": "页面已过期，请刷新"}, 403)
                if u.path == "/api/state":
                    return self._json(app.state())
                if u.path == "/api/mobile":
                    if not self._local_page():
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    return self._json(mobile().view())
                if u.path == "/api/remote":
                    if not self._local_page():
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    return self._json({**remote().view(), "inside": False, "health": remote().health()})
                if u.path == "/api/remote/health":
                    if not self._local_page():
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    return self._json(remote().pulse())
                if u.path == "/api/usage/quota":
                    # ThreadingHTTPServer 每个连接单独处理，查询时不持有 app.lock。
                    result = quota.quotas(app)
                    with app.lock:
                        access = app.cfg.get("quota_access")
                        enabled = isinstance(access, dict) and access.get("antigravity") is True
                    # 无法识别的 CLI 原文只用于本机诊断，不交给页面。
                    data = {name: {k: v for k, v in group.items() if k in ("windows", "reason")}
                            for name, group in result.items()}
                    data["antigravity"]["enabled"] = enabled
                    return self._json(data)
                if u.path == "/api/desk/browser_status":
                    desk = app.desk
                    if not supports_browser(desk):
                        return self._json({"error": "没有可用的浏览器"}, 503)
                    tools = desk._tool_server
                    return self._json({"busy": bool(tools and tools.operation.locked())})
                if u.path == "/api/usage":
                    return self._json(usage.summary(app, q.get("range", ["7d"])[0]))
                if u.path == "/api/tree":
                    return self._json(app.tree(q.get("id", [""])[0], q.get("rel", [""])[0]))
                if u.path == "/api/desk/providers":
                    if u.query:
                        raise UserError("工具列表不接受参数")
                    desk = app.desk
                    bind_browser(desk, port)
                    list_providers = getattr(desk, "providers", None)
                    providers = list_providers() if callable(list_providers) else []
                    adapters = getattr(desk, "adapters", None) or {}
                    for row in providers:
                        adapter = adapters.get(row["id"])
                        row["tiers"] = adapter.tiers() if hasattr(adapter, "tiers") else []
                    return self._json({"providers": providers, "has_editor": bool(find_editor())})
                if u.path == "/api/desk/children":
                    return self._json({"children": app.desk.child_views(q.get("thread", [""])[0])})
                if u.path in ("/api/desk/commands", "/api/desk/side_result"):
                    try:
                        if u.path == "/api/desk/commands":
                            return self._json({"commands": app.desk.provider_commands(q.get("provider", [""])[0])})
                        return self._json({"text": app.desk.side_result(q.get("thread", [""])[0])})
                    except ValueError as e:
                        raise UserError(str(e)) from None
                if u.path in ("/api/desk/sidebar", "/api/desk/snooze_presets",
                              "/api/desk/suggestion", "/api/desk/suggestions_enabled"):
                    params = urllib.parse.parse_qs(u.query, keep_blank_values=True)
                    if any(len(values) != 1 for values in params.values()):
                        raise UserError("参数重复")
                    if u.path == "/api/desk/sidebar" and params.keys() <= {"offset", "limit"}:
                        try:
                            return self._json(app.desk.sidebar(int(params.get("offset", ["0"])[0]),
                                                               int(params.get("limit", ["50"])[0])))
                        except (ValueError, OverflowError):
                            raise UserError("分页位置或条数无效") from None
                    if u.path == "/api/desk/suggestion" and params.keys() == {"thread"}:
                        return self._json({"suggestion": app.desk.suggestion(params["thread"][0])})
                    if u.path == "/api/desk/suggestions_enabled" and not params:
                        return self._json({"on": app.desk.suggestions_enabled()})
                    if u.path == "/api/desk/snooze_presets" and not params:
                        return self._json({"presets": app.desk.get_snooze_presets()})
                    raise UserError("参数不对，请勿指定项目路径")
                if u.path == "/api/desk/threads":
                    return self._json({"threads": app.desk.threads()})
                if u.path in ("/api/desk/turn_diff", "/api/desk/repo", "/api/desk/diff",
                              "/api/desk/commits", "/api/desk/ls", "/api/desk/read"):
                    tid = q.get("thread", [""])[0]
                    thread = app.desk.store.thread(tid)
                    if not thread:
                        return self._json({"error": "没有这个对话"}, 404)
                    if u.path == "/api/desk/turn_diff":
                        item = app.desk.store.item(q.get("item", [""])[0])
                        if not item or item["thread_id"] != tid or item["kind"] != "user":
                            return self._json({"error": "这个对话里没有这条用户消息"}, 404)
                        cp = item["data"].get("turn", {}).get("checkpoint")
                        if not cp:
                            return self._json({"error": "这一轮没有快照"}, 404)
                        return self._json(checkpoints.diff(cp["root"], cp["before"], cp["after"]))
                    if u.path == "/api/desk/repo":
                        return self._json(checkpoints.status(thread["cwd"]))
                    try:
                        path = q.get("path", [""])[0]
                        if u.path == "/api/desk/commits":
                            return self._json({"commits": checkpoints.commits(thread["cwd"])})
                        if u.path == "/api/desk/ls":
                            return self._json({"entries": checkpoints.list_directory(thread["cwd"], path)})
                        if u.path == "/api/desk/read":
                            return self._json(checkpoints.read_file(thread["cwd"], path))
                        return self._json(checkpoints.repo_diff(thread["cwd"], q.get("kind", [""])[0],
                                                                q.get("ref", [""])[0]))
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                if u.path == "/api/desk/archived":
                    if u.query:
                        raise UserError("归档列表不接受参数")
                    return self._json({"threads": app.desk.store.threads(archived=True)})
                if u.path == "/api/desk/search":
                    return self._json({"threads": app.desk.store.search(q.get("q", [""])[0])})
                if u.path == "/api/desk/thread":
                    try:
                        tail = q.get("tail", ["0"])[0]
                        return self._json(app.desk.thread_view(q.get("id", [""])[0], int(tail) if tail.isdigit() else 0))
                    except KeyError:
                        return self._json({"error": "没有这个对话"}, 404)
                if u.path == "/api/desk/events":
                    return self._json(app.desk.wait_events(q.get("thread", [""])[0], int(q.get("after", ["0"])[0] or 0),
                                                           timeout=min(25.0, float(q.get("wait", ["25"])[0] or 25))))
                if u.path in ("/api/desk/terminals", "/api/desk/terminal_events"):
                    return self._terminal_get(u.path, q)
                if u.path == "/api/desk/attachment":
                    try:
                        f = app.desk.attachment_path(q.get("path", [""])[0])
                    except KeyError:
                        return self._json({"error": "不是对话台的附件"}, 404)
                    import mimetypes
                    return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                if u.path == "/api/desk/local-file":
                    return self._local_file(q)
                if u.path in ("/api/app/android", "/api/app/android.apk"):
                    return self._android_update(u.path.endswith(".apk"))
                if u.path == "/api/desk/native":
                    return self._json({"sessions": app.desk_native(q.get("cwd", [""])[0])})
                if u.path == "/api/context-preview":
                    return self._json(app.context_preview(q.get("cwd", [""])[0], q.get("tool", [""])[0]))
                if u.path == "/api/discover":
                    return self._json({"folders": app.discover()})
                return self._json({"error": "没有这个地址"}, 404)
            except UserError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                traceback.print_exc()
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        def do_POST(self):
            if not self._host_ok():
                return self._json({"error": "只接受本机访问"}, 403)
            if self._remote_mode():
                return self._forward("POST")
            if self.headers.get("X-SB-Token") != token:
                return self._json({"error": "页面已过期，请刷新"}, 403)
            try:
                act = urllib.parse.urlparse(self.path).path.removeprefix("/api/")
                n = int(self.headers.get("Content-Length") or 0)
                if act in TERMINAL_POSTS:
                    if not self._terminal_origin_ok():
                        self.close_connection = True
                        return self._json({"error": "只接受本机访问"}, 403)
                    # JSON 转义最多把一个 ASCII 字节写成六字节，另留字段开销。
                    if not 0 <= n <= TERMINAL_WRITE_LIMIT * 6 + 4096:
                        self.close_connection = True
                        return self._json({"error": "终端请求长度无效"}, 400)
                try:
                    raw = self.rfile.read(n) if n else b""
                except OSError as e:
                    if not _is_disconnect(e):
                        raise
                    self.close_connection = True
                    return
                try:
                    b = json.loads(raw.decode("utf-8") or "{}")
                except (ValueError, RecursionError):
                    raise UserError("请求内容不是有效的 JSON") from None
                out = {"ok": True}
                if act in ("desk/send", "desk/resume", "desk/queue_now", "desk/create"):
                    bind_browser(app.desk, port)
                if act.startswith("desk/") and act[5:] in _SIDEBAR_POST:
                    if not self._terminal_origin_ok() or self.headers.get("X-SB-Thread") is not None:
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    if urllib.parse.urlparse(self.path).query:
                        raise UserError("请勿在地址中指定参数")
                    try:
                        if act == "desk/send_multi":
                            bind_browser(app.desk, port)
                        out.update(_sidebar_post(app.desk, act[5:], b))
                    except KeyError:
                        raise UserError("找不到对话或分组") from None
                    except (ValueError, OSError, RuntimeError, OverflowError) as e:
                        raise UserError(str(e)) from None
                elif act.startswith("desk/") and act[5:] in _SETTINGS:
                    if not self._terminal_origin_ok() or self.headers.get("X-SB-Thread") is not None:
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    if urllib.parse.urlparse(self.path).query:
                        raise UserError("请勿在地址中指定参数")
                    try:
                        out = settings.handle(act[5:], b)
                    except KeyError:
                        raise UserError("找不到指定的服务或对话") from None
                    except (ValueError, OSError, RuntimeError) as e:
                        raise UserError(str(e)) from None
                elif act in _MOBILE:
                    if not self._local_page():
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    schema = _MOBILE[act]
                    if not isinstance(b, dict) or b.keys() != schema.keys() or any(type(b[k]) is not t for k, t in schema.items()):
                        raise UserError("参数不对")
                    try:
                        out = getattr(mobile(), act[7:].replace("config", "configure"))(**b)
                    except MobileError as e:
                        raise UserError(str(e)) from None
                elif act in _REMOTE:
                    # 绑定另一台电脑、把窗口切过去：只认这台电脑上的页面（手机、对话里的 AI、另一台电脑都不行）
                    if not self._local_page():
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    schema = _REMOTE[act]
                    if not isinstance(b, dict) or b.keys() != schema.keys() or any(type(b[k]) is not t for k, t in schema.items()):
                        raise UserError("参数不对")
                    try:
                        if act == "remote/enter":
                            secret = remote().enter()
                            return self._send(200, b'{"ok": true}',
                                              cookie=f"{REMOTE_COOKIE}={secret}; Path=/; HttpOnly; SameSite=Strict")
                        if act == "remote/probe":       # 设置页点「重新检测」
                            remote().probe()
                            return self._json({})
                        out = {"ok": True, **(remote().pair(**b) if act == "remote/pair" else remote().unpair())}
                    except RemoteError as e:
                        raise UserError(str(e)) from None
                    except OSError as e:
                        raise UserError("绑定信息没存下来：" + str(e)) from None
                elif act == "usage/quota_access":
                    if (not self._terminal_origin_ok() or self.headers.get("X-SB-Thread") is not None):
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    if not isinstance(b, dict) or set(b) != {"on"} or type(b["on"]) is not bool:
                        raise UserError("这里只能开关 Antigravity 额度查询")
                    quota.configure(app, b["on"])
                elif act in ("usage/access", "usage/price"):
                    usage.configure(app, act, b)
                elif act == "relay":
                    app.set_relay(b.get("host", ""), b.get("port"), b.get("id", ""), b.get("token", ""))
                elif act == "cloud":
                    if not isinstance(b.get("enabled"), bool):
                        raise UserError("请指定开启或关闭云端存储")
                    app.set_cloud(b["enabled"], b.get("host", ""), b.get("device_id", ""),
                                  b.get("password", ""), b.get("confirm", ""))
                elif act == "pair":
                    out.update(app.pair(b.get("code", "")))
                elif act == "accept":
                    app.accept_device(b.get("device_id", ""))
                elif act == "unpair":
                    app.unpair()
                elif act == "pick":
                    out["path"] = pick_folder()
                elif act == "add":
                    out["item"] = app.add_folder(b.get("path", ""))
                elif act == "enable":
                    app.set_enabled(b.get("id", ""), bool(b.get("on")), b.get("local_path") or None)
                elif act == "remove":
                    app.remove_item(b.get("id", ""))
                elif act == "rule":
                    app.toggle_rule(b.get("id", ""), b.get("rel", ""), bool(b.get("on")))
                elif act == "ghosts":
                    app.set_ghosts(bool(b.get("on")))
                elif act == "option":
                    app.set_option(b.get("key", ""), b.get("value"))
                elif act == "merge":
                    app.merge_now(b.get("app", ""))
                elif act == "desk/new_project":   # 新对话窗口里：在选好的上级目录下按名字新建项目文件夹
                    # 会在磁盘上建文件夹：只认用户在本机页面上点的，不认对话里带 X-SB-Thread 发来的
                    if not self._terminal_origin_ok() or self.headers.get("X-SB-Thread") is not None:
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    if not isinstance(b, dict) or set(b) != {"parent", "name"} or not all(isinstance(b[k], str) for k in b):
                        raise UserError("参数不对：要上级目录和项目名")
                    try:
                        out.update(projects.create(b["parent"], b["name"]))
                    except ValueError as e:
                        raise UserError(str(e)) from None
                elif act == "desk/move":      # 换项目文件夹；空对话就是选项目
                    if self.headers.get("X-SB-Thread") is not None:     # 对话里的工具不能替用户换
                        return self._json({"error": "只接受页面操作"}, 403)
                    try:
                        out["thread"] = app.desk.move(str(b.get("thread", "")), str(b.get("cwd", "")))
                    except (KeyError, ValueError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act == "desk/scratch":   # 不放进项目：建一个临时文件夹
                    if not self._terminal_origin_ok() or self.headers.get("X-SB-Thread") is not None:
                        return self._json({"error": "只接受本机页面操作"}, 403)
                    try:
                        out["path"] = app.desk.scratch()
                    except ValueError as e:
                        raise UserError(str(e)) from None
                elif act == "desk/create":
                    cwd = _project_directory(b.get("cwd"))
                    try:
                        options = {"group_id": b["group_id"]} if "group_id" in b else {}
                        if options and not isinstance(options["group_id"], str):
                            raise UserError("分组编号无效")
                        out["thread"] = app.desk.create(cwd, str(b.get("title") or "")[:80],
                                                        b.get("provider") or "claude", b.get("model") or "",
                                                        b.get("mode") or "default", effort=b.get("effort", ""), **options)
                    except (KeyError, ValueError) as e:
                        raise UserError(str(e)) from None
                elif act in TERMINAL_POSTS:
                    return self._terminal_post(act, b)
                elif act in ("desk/open_folder", "desk/open_editor"):
                    thread = app.desk.store.thread(b.get("thread", ""))
                    if not thread:
                        return self._json({"error": "没有这个对话"}, 404)
                    cwd = thread["cwd"]
                    if not os.path.isabs(cwd) or not os.path.isdir(cwd):
                        raise UserError("找不到这个对话的项目目录")
                    try:
                        if act == "desk/open_folder":
                            open_folder(cwd)
                        else:
                            open_editor(cwd)
                    except OSError as e:
                        raise UserError(f"打开项目目录失败：{e}") from None
                elif act == "desk/upload":
                    try:
                        out["file"] = app.desk.upload(b.get("thread", ""), b.get("name", ""), b.get("data", ""))
                    except (ValueError, KeyError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act == "desk/send":
                    try:
                        # 手机端的请求由手机中转那一头代发，带着 X-SB-Mobile（sb/mobile.py）
                        # 经中转来的请求：手机，或另一台电脑上的同桥（X-SB-Client 由 sb/mobile.py 按对面报的填）
                        client = None if not self.headers.get("X-SB-Mobile") else \
                            "pc" if self.headers.get("X-SB-Client") == "pc" else "phone"
                        out.update(_desk_send(app.desk, b, client))
                    except (ValueError, KeyError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act in ("desk/rewind", "desk/rewind_undo"):
                    try:
                        tid = b.get("thread", "")
                        if act == "desk/rewind":
                            out.update(app.desk.rewind(tid, b.get("item", ""), b.get("files", False)))
                        else:
                            out.update(app.desk.rewind_undo(tid, b.get("undo", "")))
                    except (ValueError, KeyError, RuntimeError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act == "desk/fork":
                    try:
                        out["thread"] = app.desk.fork(b.get("thread", ""), b.get("item", ""))
                    except (ValueError, KeyError, RuntimeError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act == "desk/stop":
                    out["stopped"] = app.desk.stop(b.get("thread", ""))
                elif act == "desk/decide":
                    try:
                        app.desk.decide(b.get("id", ""), b.get("decision", ""), b.get("answers"))
                    except (ValueError, KeyError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act in ("desk/queue_now", "desk/queue_remove", "desk/resume"):
                    try:
                        tid = b.get("thread", "")
                        if act == "desk/resume":
                            out["item"] = app.desk.resume(tid)
                        elif act == "desk/queue_now":
                            out["item"] = app.desk.queue_now(tid, b.get("id", ""))
                        else:
                            out["removed"] = app.desk.queue_remove(tid, b.get("id", ""))
                    except (KeyError, ValueError) as e:
                        raise UserError(str(e).strip("'")) from None
                elif act in ("desk/rename", "desk/archive", "desk/pin", "desk/settle"):
                    try:
                        if (not isinstance(b, dict) or b.keys() - {"thread", "on", "title"}
                                or not isinstance(b.get("thread"), str) or type(b.get("on", True)) is not bool
                                or urllib.parse.urlparse(self.path).query):
                            raise UserError("只能指定对话和整理选项")
                        out["thread"] = app.desk.organize(b["thread"], act[5:], b.get("on", True),
                                                          str(b.get("title") or ""))
                        if "undo_token" in out["thread"]:
                            out["undo_token"] = out["thread"]["undo_token"]
                    except KeyError:
                        raise UserError("没有这个对话") from None
                    except ValueError as e:
                        raise UserError(str(e)) from None
                elif act == "desk/local-link":
                    # 对话里指向本机文件的链接：看一看 / 在资源管理器中显示 / 用默认程序打开（只限白名单类型）
                    thread = app.desk.store.thread(str(b.get("thread", "")))
                    if not thread:
                        raise UserError("没有这个对话")
                    how = {"info": local_links.info, "reveal": local_links.reveal, "open": local_links.open_file}.get(b.get("action"))
                    if not how:
                        raise UserError("不认识的操作")
                    try:
                        out["link"] = how(str(b.get("href", "")), thread["cwd"])
                    except local_links.LinkError as e:
                        raise UserError(str(e)) from None
                    except OSError as e:
                        raise UserError(f"打不开：{e.strerror or e}") from None
                elif act == "desk/import":
                    out["thread"] = app.desk_import(b.get("source", ""), b.get("id", ""), b.get("cwd", ""))
                elif act == "context":
                    app.context_set(b.get("tool", ""), bool(b.get("on")))
                elif act == "context-budget":
                    app.context_budget(b.get("budget"))
                elif act == "context-check-codex":
                    out["trust"] = app.context_check_codex()
                elif act == "xagent-sync":
                    out["xagent"] = app.xagent_sync_now(force=True)
                elif act == "open":
                    app.open_in_explorer(b.get("path", ""))
                elif act == "rescan":
                    app.engine.scan(app.fid(b.get("id", "")))
                elif act == "software-refresh":
                    app.software_refresh()
                elif act == "software-install":
                    app.software_install([str(x) for x in (b.get("ids") or [])])
                elif act == "quit":
                    quit_event.set()
                else:
                    return self._json({"error": "没有这个操作"}, 404)
                return self._json(out)
            except UserError as e:
                return self._json({"error": str(e)}, 400)
            except EngineError as e:
                return self._json({"error": str(e)}, 502)
            except Exception as e:
                traceback.print_exc()
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    made = []

    made_remote = []

    def remote():
        # 用到才创建，和手机端一样；有数据目录的（正式运行）一启动就建，好把上次绑定的那台连上
        if not made_remote:
            made_remote.append(Remote(app.env.state, getattr(app, "say", lambda *_: None)))
        return made_remote[0]

    def mobile():
        # 用到才创建：只提供对话库的嵌入方没有数据目录，也用不到手机端。
        if not made:
            made.append(Mobile(app.env.state, port, token, lambda: (getattr(app, "cfg", None) or {}).get("relay", {}).get("token", ""),
                               lambda: getattr(app, "_desk", None), getattr(app, "say", lambda *_: None)))
        return made[0]

    class Server(ThreadingHTTPServer):
        mobile = property(lambda self: mobile())
        remote = property(lambda self: remote())

        def server_close(self):
            if made_remote:
                made_remote[0].close()
            super().server_close()

    srv = Server(("127.0.0.1", port), H)
    port = srv.server_port
    if isinstance(app, App):
        app.desk_port = port   # 重启后续跑不经页面请求，对话台要自己知道页面服务的端口
        try:
            if (app.env.state / "remote.json").exists():
                remote()       # 上次绑定过另一台电脑：一启动就连上，切过去时不用等
        except OSError:
            pass
    settings = _DeskSettings(app, port)
    existing = vars(app).get("_desk") or vars(app).get("desk")
    if existing is not None:
        bind_browser(existing, port)
    srv.daemon_threads = True
    srv.quit_event = quit_event  # type: ignore[attr-defined]
    srv.token = token            # type: ignore[attr-defined]
    return srv
