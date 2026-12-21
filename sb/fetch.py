"""首次运行时取回同步引擎（Syncthing 官方发行包）。

版本和校验值写死在这里：下载到的文件必须和校验值一字不差才会被使用，
所以即使下载链路被动了手脚，也不会运行到被改过的程序。
"""
from __future__ import annotations

import hashlib
import io
import urllib.request
import zipfile
from pathlib import Path

from .paths import bin_dir

VERSION = "v2.2.0"
URL = f"https://github.com/syncthing/syncthing/releases/download/{VERSION}/syncthing-windows-amd64-{VERSION}.zip"
# 来源：winget 官方清单里登记的值，与 2026-12-14 实际下载所得一致
SHA256 = "b1d231de3656f3f0160f0cac88c6652da8e568827971a7b418b2c07de3184315"


def ensure_engine(say=print) -> Path:
    exe = bin_dir() / "syncthing.exe"
    if exe.exists():
        return exe
    say(f"首次运行：正在下载同步引擎 Syncthing {VERSION}（约 13 MB）…")
    req = urllib.request.Request(URL, headers={"User-Agent": "syncbridge"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    got = hashlib.sha256(data).hexdigest()
    if got != SHA256:
        raise RuntimeError(f"下载到的引擎校验不通过，已丢弃。\n  期望 {SHA256}\n  实得 {got}\n"
                           f"可手动从 {URL} 下载，解压出 syncthing.exe 放到 {bin_dir()}")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next(n for n in z.namelist() if n.endswith("/syncthing.exe") or n == "syncthing.exe")
        bin_dir().mkdir(parents=True, exist_ok=True)
        tmp = exe.with_suffix(".part")
        tmp.write_bytes(z.read(name))
        tmp.replace(exe)
    say("同步引擎就绪。")
    return exe
