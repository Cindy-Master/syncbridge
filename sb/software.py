"""软件清单：用 Windows 自带的 winget 导出「本机装了什么」，
和对面的清单对比，列出对面有、本机没有的，勾选后一键安装。

只同步「装了哪些软件」，不同步软件本体和它的内部数据。
winget 认不出来的软件（绿色版、某些国产软件的安装包）不会出现在清单里。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

NOWIN = 0x08000000 if os.name == "nt" else 0


def _short(path: str) -> str:
    """取 Windows 的 8.3 短路径（纯英文字符）。取不到就原样返回。"""
    if os.name != "nt":
        return path
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024)
    return buf.value if 0 < n < 1024 else path


def _ascii_workdir() -> Path:
    """winget 写不进带中文等非英文字符的路径（实测报 0x80070003 找不到路径），
    所以先导出到一个纯英文的临时目录，再挪到真正的位置。"""
    for base in (tempfile.gettempdir(), os.environ.get("ProgramData", r"C:\ProgramData")):
        try:
            d = Path(tempfile.mkdtemp(prefix="sbwg-", dir=base))
        except OSError:
            continue
        s = _short(str(d))
        if s.isascii():
            return Path(s)
        shutil.rmtree(d, ignore_errors=True)
    raise RuntimeError("找不到纯英文字符的临时目录，winget 无法导出清单")


def export(dst: Path, timeout: int = 300) -> int:
    """导出本机清单到 dst，返回软件个数。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    work = _ascii_workdir()
    try:
        out = work / "software.json"
        r = subprocess.run(["winget", "export", "-o", str(out), "--accept-source-agreements", "--disable-interactivity"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, creationflags=NOWIN)
        if not out.exists():
            raise RuntimeError("winget 没有导出清单：" + (r.stdout + r.stderr).decode("utf-8", "replace")[-300:])
        ids = read(out)
        tmp = dst.with_suffix(".tmp")
        shutil.copyfile(out, tmp)
        os.replace(tmp, dst)
        return len(ids)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def read(path: Path) -> dict[str, str]:
    """清单文件 → {软件编号: 来源}"""
    try:
        d = json.loads(Path(path).read_text("utf-8-sig"))
    except Exception:
        return {}
    out: dict[str, str] = {}
    for src in d.get("Sources", []):
        name = (src.get("SourceDetails") or {}).get("Name", "")
        for p in src.get("Packages", []):
            pid = p.get("PackageIdentifier")
            if pid:
                out[pid] = name
    return out


def missing(mine: Path, theirs: Path) -> list[dict]:
    a, b = read(mine), read(theirs)
    low = {k.lower() for k in a}
    return [{"id": k, "source": v} for k, v in sorted(b.items(), key=lambda kv: kv[0].lower()) if k.lower() not in low]


class Installer:
    """后台逐个安装，界面轮询进度。"""

    def __init__(self, say):
        self.say = say
        self.busy = False
        self.results: dict[str, str] = {}
        self.current = ""

    def start(self, items: list[dict]) -> bool:
        if self.busy or not items:
            return False
        self.busy = True
        threading.Thread(target=self._run, args=(items,), daemon=True).start()
        return True

    def _run(self, items):
        try:
            for it in items:
                pid = it["id"]
                self.current = pid
                self.results[pid] = "安装中"
                cmd = ["winget", "install", "--id", pid, "-e", "--accept-package-agreements",
                       "--accept-source-agreements", "--disable-interactivity"]
                if it.get("source"):
                    cmd += ["--source", it["source"]]
                try:
                    r = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=1800, creationflags=NOWIN)
                    ok = r.returncode == 0
                    tail = (r.stdout + r.stderr).decode("utf-8", "replace").strip().splitlines()
                    self.results[pid] = "已装好" if ok else "没装成：" + (tail[-1][:120] if tail else f"退出码 {r.returncode}")
                except subprocess.TimeoutExpired:
                    self.results[pid] = "没装成：超过 30 分钟"
                except Exception as e:
                    self.results[pid] = f"没装成：{e}"
                self.say(f"安装 {pid}：{self.results[pid]}")
        finally:
            self.current = ""
            self.busy = False
            self.finished = time.time()
