"""路径相关：本机各个关键位置，以及「路径令牌」的换算。

路径令牌是让同一个文件夹在两台电脑上各自落到正确位置的办法：
    C:\\Users\\alice\\Desktop\\foo  →  {DESKTOP}\\foo
传到另一台后，再按那台机器自己的桌面位置展开。

Env 把「这台电脑」的几个位置收在一起。测试时传入假的主目录和数据目录，
就能在一台电脑上模拟出两台互不相干的机器。
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

APP_NAME = "SyncBridge"
ROOT = Path(__file__).resolve().parent.parent


def bin_dir() -> Path:
    return ROOT / "bin"


def _known_folder(csidl: int) -> Path | None:
    """问 Windows 要「桌面」「文档」的真实位置（可能被挪到别的盘或网盘目录里）。"""
    if sys.platform != "win32":
        return None
    buf = ctypes.create_unicode_buffer(520)
    try:
        if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return None


class Env:
    def __init__(self, home: str | os.PathLike | None = None, state: str | os.PathLike | None = None):
        real = home is None
        self.home = Path(home) if home else Path.home()
        if state:
            self.state = Path(state)
        else:
            base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            self.state = Path(base) / APP_NAME
        self.state.mkdir(parents=True, exist_ok=True)
        self.desktop = (_known_folder(0x0010) if real else None) or self.home / "Desktop"
        self.documents = (_known_folder(0x0005) if real else None) or self.home / "Documents"
        table = [("{DESKTOP}", self.desktop), ("{DOCUMENTS}", self.documents), ("{HOME}", self.home)]
        # 越具体（路径越长）的排越前，换算时先匹配它
        table.sort(key=lambda kv: len(str(kv[1])), reverse=True)
        self.tokens = table

    def to_token(self, path: str | os.PathLike) -> str:
        """本机绝对路径 → 可携带写法。不在任何已知位置下面的，原样返回。"""
        p = os.path.normpath(str(path))
        low = p.lower()
        for name, base in self.tokens:
            b = os.path.normpath(str(base))
            bl = b.lower()
            if low == bl:
                return name
            if low.startswith(bl + os.sep):
                return name + p[len(b):]
        return p

    def from_token(self, text: str) -> Path:
        """可携带写法 → 本机绝对路径。"""
        for name, base in self.tokens:
            if text == name:
                return Path(base)
            if text.startswith(name + "\\") or text.startswith(name + "/"):
                return Path(os.path.normpath(str(base) + text[len(name):]))
        return Path(os.path.normpath(text))


def has_token(text: str) -> bool:
    return text.startswith("{")
