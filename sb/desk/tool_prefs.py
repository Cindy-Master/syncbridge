"""工具接入页上每家的设置：在同桥里用不用、用哪个程序、默认模型和思考等级。

存在同桥自己的数据目录（tool-prefs.json），不改各家自己的配置。
对话台启动时 bind() 数据目录；没绑定（比如单独测某个驱动）时一律当默认值，不去读真实的设置。
"""
import json
import threading
from pathlib import Path

TOOLS = ("claude", "codex", "antigravity", "dsh")
DEFAULT = {"enabled": True, "exe": "", "model": "", "effort": ""}
# Claude 的 SDK 只认真正的 claude.exe（npm 的 claude.cmd 外壳它不接）
_SUFFIXES = {"claude": (".exe",), "codex": (".exe", ".cmd"), "antigravity": (".exe",),
             "dsh": (".cmd", ".exe")}   # npm 全局装的 dsh 是 dsh.cmd
_LOCK = threading.Lock()
_state: Path | None = None


def bind(state) -> None:
    global _state
    _state = Path(state)


def _path():
    return _state / "tool-prefs.json" if _state else None


def load() -> dict:
    out = {tool: dict(DEFAULT) for tool in TOOLS}
    path = _path()
    if path is None:
        return out
    try:
        saved = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return out
    for tool in TOOLS:
        row = saved.get(tool) if isinstance(saved, dict) else None
        if isinstance(row, dict):
            for key, default in DEFAULT.items():
                if type(row.get(key)) is type(default):
                    out[tool][key] = row[key]
    return out


def get(tool: str) -> dict:
    return load().get(tool, dict(DEFAULT))


def enabled(tool: str) -> bool:
    return get(tool)["enabled"]


def exe(tool: str) -> str:
    """用户指定的程序位置；文件不在了就当没指定，退回自动查找。"""
    value = get(tool)["exe"]
    return value if value and Path(value).is_file() else ""


def _text(value, what):
    if not isinstance(value, str) or len(value) > 64 or any(ord(c) < 32 for c in value):
        raise ValueError(f"{what}不对")
    return value.strip()


def save(tool: str, *, enabled: bool, exe: str, model: str, effort: str) -> dict:
    if tool not in TOOLS:
        raise ValueError("不认识的工具")
    if not isinstance(enabled, bool):
        raise ValueError("「在同桥里使用」应为开或关")
    if not isinstance(exe, str) or len(exe) > 1000 or any(ord(c) < 32 for c in exe):
        raise ValueError("程序位置不对")
    exe = exe.strip().strip('"')
    if exe:
        p = Path(exe)
        if not p.is_absolute() or str(p).startswith(("\\\\", "//")):
            raise ValueError("程序位置要写本机的完整路径（例如 C:\\…\\codex.exe）")
        if p.suffix.lower() not in _SUFFIXES[tool]:
            raise ValueError("程序要是 " + " 或 ".join(_SUFFIXES[tool]) + " 文件")
        if not p.is_file():
            raise ValueError("这个位置没有这个程序")
    row = {"enabled": enabled, "exe": exe, "model": _text(model, "默认模型"), "effort": _text(effort, "默认思考等级")}
    path = _path()
    if path is None:
        raise ValueError("对话台还没启动，存不了设置")
    with _LOCK:
        data = load()
        data[tool] = row
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(path)
    return row
