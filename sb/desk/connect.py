"""工具接入：Claude Code、Codex、Antigravity、DeepSeek Harness 装没装、登没登录，打开各家自己的登录窗口，或者退出登录。

只跑各家自带的命令（查版本、查登录状态、登录、退出登录），不改它们的设置文件。
同桥自己的设置（停用、程序位置、默认模型和思考等级）在 tool_prefs 里。
显示账号时只说是哪种账号，不显示邮箱、密钥这些。
"""
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

_HIDE = 0x08000000 if os.name == "nt" else 0          # 查询时不弹黑窗口
_NEW_CONSOLE = 0x00000010 if os.name == "nt" else 0   # 登录时开一个新的命令窗口，让用户照提示操作

LABELS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "dsh": "DeepSeek Harness"}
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
    "dsh": {"note": "DeepSeek Harness 要 Node.js 24.22.3 以上（或 26.13.1 以上）。装好 Node.js 后在终端里运行：",
            "command": "npm install -g @deepseek-ai/dsh",
            "url": "https://github.com/deepseek-ai/deepseek-harness"},
}
# dsh 没有登录这一步：模型和密钥写在它自己的配置里（DeepSeek 官方 API 密钥，或者自定义的模型网关）
_NO_LOGIN = {"dsh": "DeepSeek Harness 没有登录这一步：模型和密钥在它自己的配置里，点「打开配置文件夹」去改"}
_DSH_CONFIG = ("同桥用的是 dsh 的 acp 配置。写在 dsh 家目录的 cordis.patch.yml（所有配置共用）"
               "或 profiles\\acp\\cordis.patch.yml 里的模型，同桥都能用；只在 dsh 网页版「设置 → 模型」里加的，"
               "按 dsh 的文档存在网页版自己的配置里，同桥看不到。")
_LOGIN_ARGS = {"claude": ["auth", "login"], "codex": ["login"], "antigravity": ["login"]}
_LOGOUT_ARGS = {"claude": ["auth", "logout"], "codex": ["logout"], "antigravity": ["logout"]}
_logins: dict[str, subprocess.Popen] = {}
_lock = threading.Lock()


def _claude_cmd() -> list[str]:
    """和对话台一样：工具接入页里指定的优先，其次是 SDK 自带的 Claude Code，再其次是本机装的。"""
    from . import tool_prefs
    custom = tool_prefs.exe("claude")
    if custom:
        return [custom]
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
    from . import tool_prefs
    exe = tool_prefs.exe("codex") or codex_exe()
    return [exe] if exe else []


def _agy_cmd() -> list[str]:
    from .acp import _command
    return _command()


def _dsh_cmd() -> list[str]:
    from .dsh import _command
    return _command()


COMMANDS = {"claude": _claude_cmd, "codex": _codex_cmd, "antigravity": _agy_cmd, "dsh": _dsh_cmd}


def dsh_home() -> Path:
    """和 dsh 自己的规则一样：$DSH_HOME（空白当没设），否则 ~/.dsh。"""
    home = os.environ.get("DSH_HOME", "").strip()
    return Path(home).expanduser().resolve() if home else Path.home() / ".dsh"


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
    from . import tool_prefs
    if tool not in LABELS:
        raise ValueError("不认识的工具")
    label = LABELS[tool]
    cmd = COMMANDS[tool]()
    prefs = tool_prefs.get(tool)
    row = {"id": tool, "label": label, "install": INSTALL[tool], "logging_in": _login_running(tool),
           "prefs": prefs, "path": cmd[0] if cmd else "", "login": tool not in _NO_LOGIN,
           # 指定过程序位置，但那里的文件不在了：这时用的是自动找到的那份
           "exe_missing": bool(prefs["exe"]) and not tool_prefs.exe(tool)}
    if not cmd:
        return {**row, "state": "missing", "why": f"这台电脑上没找到 {label}"}
    if tool in _NO_LOGIN:
        vcode, vout = _run(cmd + ["--version"], timeout=30)
        if vcode is None:
            return {**row, "state": "error", "why": f"{label} 启动不了：{vout[:200]}"}
        if vcode != 0:
            return {**row, "state": "error", "why": f"{label} 启动不了：{vout.strip()[-200:]}"}
        return {**row, "state": "ready", "detail": _version(vout), "config": _DSH_CONFIG}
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


def logout(tool: str) -> dict:
    """跑这家自己的退出登录命令。退的是这台电脑上这个工具的登录，不只是同桥里的。"""
    if tool not in LABELS:
        raise ValueError("不认识的工具")
    if tool in _NO_LOGIN:
        raise ValueError(_NO_LOGIN[tool])
    cmd = COMMANDS[tool]()
    if not cmd:
        raise ValueError(f"这台电脑上没找到 {LABELS[tool]}")
    if _login_running(tool):
        raise ValueError("登录窗口还开着，先把它关掉")
    code, out = _run(cmd + _LOGOUT_ARGS[tool], timeout=30)
    if code == 0:
        return {"ok": True}
    # 失败时给一句原话，去掉里面可能有的邮箱
    line = next((s.strip() for s in (out or "").splitlines() if s.strip()), "")
    line = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "（账号）", line)[:160]
    raise ValueError(f"{LABELS[tool]} 没能退出登录" + (f"：{line}" if line else ""))


def login(tool: str) -> dict:
    """开一个新的命令窗口跑这家自己的登录命令（会打开浏览器），用户照提示登完窗口自己关。"""
    if tool not in LABELS:
        raise ValueError("不认识的工具")
    if tool in _NO_LOGIN:
        raise ValueError(_NO_LOGIN[tool])
    cmd = COMMANDS[tool]()
    if not cmd:
        raise ValueError(f"这台电脑上没找到 {LABELS[tool]}，先按卡片上的说明装好")
    with _lock:
        p = _logins.get(tool)
        if p and p.poll() is None:
            return {"started": False, "running": True}
        _logins[tool] = subprocess.Popen(cmd + _LOGIN_ARGS[tool], creationflags=_NEW_CONSOLE)
    return {"started": True, "running": True}


def reveal_config(tool: str) -> dict:
    """在资源管理器里打开 dsh 放配置的文件夹：acp 配置在就选中它，不在就打开家目录。只看不改。"""
    if tool != "dsh":
        raise ValueError("只有 DeepSeek Harness 的配置在它自己的文件夹里")
    home = dsh_home()
    patch = home / "profiles" / "acp" / "cordis.patch.yml"
    if patch.is_file():
        subprocess.Popen(["explorer.exe", "/select," + str(patch)])
        return {"path": str(patch)}
    if home.is_dir():
        subprocess.Popen(["explorer.exe", str(home)])
        return {"path": str(home)}
    raise ValueError("还没有 dsh 的配置文件夹：先在终端里运行一次 dsh")
