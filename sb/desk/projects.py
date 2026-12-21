"""新建项目文件夹：在用户选的上级目录里按名字建一个空文件夹，再顺手 git init。

照 Antigravity 的 CreateScratchProjectFolder(name) → {folder_uri, is_git_repo, error_message} 的思路自己写的：
同桥的每轮快照和「从这里重来」要 Git，所以新建的项目直接是一个空的 Git 仓库（不提交任何东西）。
上级目录本来就在某个 Git 仓库里时不再套一层仓库：外面那个仓库的快照照样管得到它，也不会多出一个嵌套仓库。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_HIDE = 0x08000000 if os.name == "nt" else 0


def _name(name) -> str:
    if not isinstance(name, str):
        raise ValueError("项目名要是一段文字")
    name = name.strip()
    if not name:
        raise ValueError("先给项目起个名字")
    if len(name) > 80:
        raise ValueError("项目名太长了，80 个字以内")
    if _BAD.search(name):
        raise ValueError('项目名里不能有 \\ / : * ? " < > | 这些字符')
    if name in (".", "..") or name.endswith("."):
        raise ValueError("项目名不能以句点结尾")
    if name.split(".")[0].upper() in _RESERVED:
        raise ValueError(f"「{name}」是 Windows 保留的名字，换一个")
    return name


def _parent(parent) -> Path:
    if not isinstance(parent, str) or not parent.strip():
        raise ValueError("先选好放在哪个文件夹里")
    raw = parent.strip().strip('"')
    if raw.startswith(("\\\\", "//")):
        raise ValueError("不支持网络路径，选本机上的文件夹")
    path = os.path.normpath(raw)
    if not os.path.isabs(path):
        raise ValueError("上级目录要写本机的完整路径，比如 D:\\项目")
    if not os.path.isdir(path):
        raise ValueError("上级目录不存在")
    return Path(path)


def _git(*args, cwd):
    # 只认 -C 指定的目录，不继承启动同桥时可能带着的仓库环境变量
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")}
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, stdin=subprocess.DEVNULL, env=env,
                          encoding="utf-8", errors="replace", timeout=30, creationflags=_HIDE)


def _make_repo(target: Path) -> dict:
    if not shutil.which("git"):
        return {"git": "missing", "note": "这台电脑上没找到 Git：文件夹建好了，但没初始化成 Git 仓库，快照和「从这里重来」用不了"}
    try:
        inside = _git("rev-parse", "--show-toplevel", cwd=target)
        if inside.returncode == 0 and inside.stdout.strip():
            root = os.path.normpath(inside.stdout.strip())
            return {"git": "inside", "repo": root, "note": f"它在已有的 Git 仓库 {root} 里，没再套一层仓库"}
        done = _git("init", "-q", cwd=target)
    except (OSError, subprocess.SubprocessError) as e:
        return {"git": "failed", "note": f"文件夹建好了，但 git init 没成功：{e}"}
    if done.returncode != 0:
        line = next((s.strip() for s in (done.stderr or done.stdout or "").splitlines() if s.strip()), "")
        return {"git": "failed", "note": "文件夹建好了，但 git init 没成功" + (f"：{line[:160]}" if line else "")}
    return {"git": "init"}


def create(parent, name) -> dict:
    """在 parent 里建 name 这个文件夹。已经有同名的就不动它，让用户直接选。"""
    base, name = _parent(parent), _name(name)
    target = base / name
    try:
        target.mkdir()   # 上级目录必须已经在，不顺手建一串中间目录；同名的文件或文件夹已经在就报错
    except FileExistsError:
        raise ValueError(f"{base} 里已经有「{name}」了：要用它的话直接选这个文件夹") from None
    except OSError as e:
        raise ValueError(f"建不了这个文件夹：{e.strerror or e}") from None
    return {"path": str(target), **_make_repo(target)}
