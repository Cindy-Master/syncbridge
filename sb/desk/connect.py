"""工具接入：Claude Code、Codex、Antigravity 装没装、登没登录，以及打开各家自己的登录窗口。

只跑各家自带的查询命令（查版本、查登录状态），不改它们的任何设置。
显示账号时只说是哪种账号，不显示邮箱、密钥这些。
"""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

_HIDE = 0x08000000 if os.name == "nt" else 0          # 查询时不弹黑窗口
_NEW_CONSOLE = 0x00000010 if os.name == "nt" else 0   # 登录时开一个新的命令窗口，让用户照提示操作

LABELS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
INSTALL = {
    "claude": {"note": "同桥用的是 Claude 的 Python SDK，里面自带 Claude Code，不用另外装。在终端里运行：",
               "command": "python -m pip install --user claude-agent-sdk",
               "url": "https://github.com/anthropics/claude-agent-sdk-python"},
    "codex": {"note": "在微软应用商店里装 Codex（装好后打开一次）；或者装了 Node.js 后在终端里运行：",
              "command": "npm install -g @openai/codex",
              "url": "https://github.com/openai/codex"},
    "antigravity": {"note": "同桥用的是 Antigravity 命令行版 agy（不需要开着桌面版）。在 PowerShell 里运行：",
                    "command": "irm https://antigravity.google/cli/install.ps1 | iex",
                    "url": "https://antigravity.google/docs"},
}
_LOGIN_ARGS = {"claude": ["auth", "login"], "codex": ["login"], "antigravity": ["login"]}
_logins: dict[str, subprocess.Popen] = {}
_lock = threading.Lock()


def _claude_cmd() -> list[str]:
    """和对话台一样：SDK 自带的 Claude Code 优先，其次是本机装的。"""
    try:
        import claude_agent_sdk
    except ImportError:
        return []
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
    if bundled.is_file():
        return [str(bundled)]
    found = shutil.which("claude")
    return [found] if found else []


def _codex_cmd() -> list[str]:
    from ..context import codex_exe
    exe = codex_exe()
    return [exe] if exe else []


def _agy_cmd() -> list[str]:
    from .acp import _command
    return _command()


COMMANDS = {"claude": _claude_cmd, "codex": _codex_cmd, "antigravity": _agy_cmd}


def _run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                           creationflags=_HIDE, encoding="utf-8", errors="replace")
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)


def _version(text):
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:40] if "@" not in line else ""


def _account(tool, code, out):
    """返回（登没登录，账号种类）。查不出来时登录状态是 None。"""
    if code is None:
        return None, ""
    if tool == "claude":
        try:
            data = json.loads(out[out.index("{"): out.rindex("}") + 1])
        except ValueError:
            return None, ""
        kinds = {"claude.ai": "Claude 账号", "console": "API Key", "api_key": "API Key", "apiKey": "API Key"}
        provider = {"bedrock": "Amazon Bedrock", "vertex": "Google Vertex"}.get(str(data.get("apiProvider")))
        return bool(data.get("loggedIn")), provider or kinds.get(str(data.get("authMethod")), "")
    if code != 0:
        return False, ""
    low = out.lower()
    if tool == "codex":
        return True, "ChatGPT 账号" if "chatgpt" in low else ("API Key" if "api key" in low else "")
    return True, "Google 账号" if "google" in low else ""


def check(tool: str) -> dict:
    label = LABELS[tool]
    cmd = COMMANDS[tool]()
    row = {"id": tool, "label": label, "install": INSTALL[tool], "logging_in": _login_running(tool)}
    if not cmd:
        return {**row, "state": "missing", "why": f"这台电脑上没找到 {label}"}
    status_args = {"claude": ["auth", "status"], "codex": ["login", "status"], "antigravity": ["login", "--status"]}[tool]
    results = {}
    threads = [threading.Thread(target=lambda k, a: results.__setitem__(k, _run(cmd + a)), args=(k, a))
               for k, a in (("version", ["--version"]), ("status", status_args))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    vcode, vout = results["version"]
    if vcode is None:
        return {**row, "state": "error", "why": f"{label} 启动不了：{vout[:200]}"}
    logged, account = _account(tool, *results["status"])
    detail = " · ".join(x for x in (_version(vout), account) if x)
    if logged is None:
        return {**row, "state": "error", "detail": detail, "why": f"查不出 {label} 的登录状态"}
    if not logged:
        return {**row, "state": "login", "detail": detail, "why": f"{label} 还没登录"}
    return {**row, "state": "ready", "detail": detail}


def status() -> list[dict]:
    rows = {}
    threads = [threading.Thread(target=lambda t: rows.__setitem__(t, check(t)), args=(t,)) for t in LABELS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return [rows[t] for t in LABELS]


def _login_running(tool):
    with _lock:
        p = _logins.get(tool)
        return bool(p and p.poll() is None)


def login(tool: str) -> dict:
    """开一个新的命令窗口跑这家自己的登录命令（会打开浏览器），用户照提示登完窗口自己关。"""
    if tool not in LABELS:
        raise ValueError("不认识的工具")
    cmd = COMMANDS[tool]()
    if not cmd:
        raise ValueError(f"这台电脑上没找到 {LABELS[tool]}，先按卡片上的说明装好")
    with _lock:
        p = _logins.get(tool)
        if p and p.poll() is None:
            return {"started": False, "running": True}
        _logins[tool] = subprocess.Popen(cmd + _LOGIN_ARGS[tool], creationflags=_NEW_CONSOLE)
    return {"started": True, "running": True}
