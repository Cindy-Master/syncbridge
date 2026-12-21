"""给工作区拍快照。只用临时暂存区，不切分支，只有 restore 会写回工作区。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

MAX_FILE = 50 * 1024 * 1024
MAX_PATCH = 1536 * 1024
MAX_PREVIEW = 1024 * 1024


def _text(data):
    return data.decode("utf-8", "replace")


class _Git:
    def __init__(self, cwd, tmp):
        self.root = Path(cwd)
        self.tmp = tmp
        hooks = tmp / "hooks"
        hooks.mkdir()
        self.cmd = ["git", "-c", f"core.hooksPath={hooks.as_posix()}", "-c", "submodule.recurse=false",
                    "-c", "core.quotepath=false", "-c", "core.fsmonitor=false", "-c", "core.splitIndex=false",
                    "-c", "i18n.commitEncoding=UTF-8"]
        self.env = os.environ.copy()
        # 从别的 Git 进程启动时，也只操作对话选中的仓库。
        for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            self.env.pop(key, None)
        self.env.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
                        GIT_AUTHOR_NAME="SyncBridge", GIT_COMMITTER_NAME="SyncBridge",
                        GIT_AUTHOR_EMAIL="syncbridge@localhost", GIT_COMMITTER_EMAIL="syncbridge@localhost")

    def run(self, *args, data=b"", out=subprocess.PIPE, missing=False, probe=False):
        try:
            p = subprocess.run([*self.cmd, *args], cwd=self.root, env=self.env, input=data, stdout=out,
                               stderr=subprocess.PIPE, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Git {args[0]} 超过 120 秒还没完成") from None
        except FileNotFoundError:
            if probe:
                return None
            raise RuntimeError("找不到 Git 或项目目录") from None
        if p.returncode:
            if missing and p.returncode == 1:
                return None
            reason = _text(p.stderr).strip()
            if probe and ("not a git repository" in reason or "must be run in a work tree" in reason):
                return None
            raise RuntimeError(f"Git {args[0]} 失败：{reason[-1000:] or p.returncode}")
        return p.stdout

    def line(self, *args, **kwargs):
        result = self.run(*args, **kwargs)
        return _text(result).rstrip("\r\n") if result is not None else None

    def git_path(self, name):
        return Path(self.line("rev-parse", "--path-format=absolute", "--git-path", name))

    def head(self):
        return self.line("rev-parse", "--verify", "--quiet", "HEAD", missing=True)

    def empty_tree(self):
        return self.line("hash-object", "-t", "tree", "--stdin")

    def snapshot(self, parent, label):
        index = self.tmp / "index"
        original = self.git_path("index")
        if original.is_file():
            # 保留 index 时间，否则 Git 可能把刚暂存后同秒、同长度的修改误判成没变。
            shutil.copy2(original, index)
        self.env["GIT_INDEX_FILE"] = str(index)
        if not index.exists() and parent:
            self.run("read-tree", parent)

        paths = self.run("ls-files", "--cached", "--others", "--exclude-standard", "-z")
        large = []
        for path in paths.split(b"\0"):
            if not path:
                continue
            try:
                if (self.root / _text(path)).lstat().st_size > MAX_FILE:
                    large.append(path)
            except (FileNotFoundError, NotADirectoryError):
                pass  # 已删除的文件交给 add --all 处理
        if large:
            # 先从临时清单去掉已暂存的大文件。路径按原样传，方括号等不当通配符。
            self.run("update-index", "--force-remove", "-z", "--stdin", data=b"\0".join(large) + b"\0")
            specs = b":/\0" + b"".join(b":(top,exclude,literal)" + path + b"\0" for path in large)
            self.run("add", "--all", "--pathspec-from-file=-", "--pathspec-file-nul", data=specs)
        else:
            self.run("add", "--all", "--", ":/")
        tree = self.line("write-tree")
        parents = ["-p", parent] if parent else []
        return self.line("commit-tree", tree, *parents, "-m", f"SyncBridge 快照：{label}")


@contextmanager
def _repo(cwd):
    try:
        with tempfile.TemporaryDirectory(prefix="syncbridge-") as tmp:
            git = _Git(cwd, Path(tmp))
            root = git.line("rev-parse", "--show-toplevel", probe=True) if cwd and git.root.is_dir() else None
            if root:
                git.root = Path(root)
            yield git if root else None
    except OSError as e:
        raise RuntimeError(f"读写快照文件失败：{e}") from e


def repo_root(cwd):
    with _repo(cwd) as git:
        return str(git.root) if git else None


def commits(cwd):
    with _repo(cwd) as git:
        if not git:
            raise ValueError("这个项目不在 Git 仓库里")
        if not git.head():
            return []
        log = git.run("log", "-100", "--no-show-signature", "-z", "--format=%h%x00%s%x00%an%x00%at", "HEAD", "--")
        fields = iter(_text(log).split("\0"))
        return [{"ref": ref, "title": title, "author": author, "time": int(ts)}
                for ref, title, author, ts in zip(fields, fields, fields, fields)]


def _project_path(cwd, path):
    # 按 Windows 规则检查输入，再逐层解析链接和目录联接。项目可能只是仓库里的一个子目录。
    rel = PureWindowsPath(path)
    if not cwd or not Path(cwd).is_absolute() or rel.anchor or ":" in path or "\0" in path:
        raise ValueError("请用项目目录里的相对路径")
    try:
        root = target = Path(cwd).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("找不到项目目录")
        for part in rel.parts:
            reserved = os.path.isreserved(part) if hasattr(os.path, "isreserved") else PureWindowsPath(part).is_reserved()
            if part.endswith((" ", ".")) or part.lower() == ".git" or reserved:
                raise ValueError("请用项目目录里的普通文件或文件夹路径")
            target = (target / part).resolve(strict=True)
            if not target.is_relative_to(root) or any(p.lower() == ".git" for p in target.relative_to(root).parts):
                raise ValueError("这个路径指向项目目录以外或不能浏览的位置")
        return target
    except (OSError, RuntimeError):
        raise ValueError("找不到这个路径，或没有权限打开") from None


def list_directory(cwd, path):
    folder = _project_path(cwd, path)
    try:
        entries = [{"name": p.name, "dir": p.is_dir(), "ignored": False}
                   for p in folder.iterdir() if p.name.lower() != ".git"]
    except OSError:
        raise ValueError("打不开这个文件夹") from None
    entries.sort(key=lambda e: (not e["dir"], e["name"].casefold()))
    if entries:
        with _repo(folder) as git:
            if git:
                git.root = folder
                names = b"".join(e["name"].encode() + b"\0" for e in entries)
                raw = git.run("check-ignore", "--stdin", "-z", data=names, missing=True)
                ignored = set(_text(raw or b"").split("\0"))
                for entry in entries:
                    entry["ignored"] = entry["name"] in ignored
    return entries


def read_file(cwd, path):
    target = _project_path(cwd, path)
    try:
        if not target.is_file():
            raise ValueError("请选择普通文件")
        with target.open("rb") as f:
            data = f.read(MAX_PREVIEW + 1)
    except OSError:
        raise ValueError("打不开这个文件") from None
    if len(data) > MAX_PREVIEW:
        return {"reason": "文件超过 1 MB，不显示内容"}
    # Windows 工具保存的文字也可能带 UTF-16 字节序标记。
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(encoding)
        if not re.search(r"[\x00-\x08\x0e-\x1f]", text):
            return {"text": text}
    except UnicodeDecodeError:
        pass
    return {"reason": "这是二进制文件或文字编码无法识别，不显示内容"}


def capture(cwd, ref_name=None, label=""):
    with _repo(cwd) as git:
        if not git:
            return None
        commit = git.snapshot(git.head(), label)
        if ref_name is not None:
            git.run("update-ref", "--no-deref", f"refs/syncbridge/checkpoints/{ref_name}", commit)
        return commit


def _changed(git, a, b):
    # 改名拆成「删旧文件、写新文件」，保留 Git 原始路径字节。
    raw = git.run("diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-relative",
                  "--ignore-submodules=none", "-z", a, b, "--")
    return set(raw.split(b"\0")) - {b""}


def _ignored(git, paths):
    if not paths:
        return set()
    raw = git.run("check-ignore", "--stdin", "-z", data=b"\0".join(paths) + b"\0", missing=True)
    return set((raw or b"").split(b"\0")) - {b""}


def restore_paths(cwd, target, current, only=None):
    """事先检查路径。撤销也只碰实际允许退回的文件，即使 .gitignore 中途发生变化。"""
    for oid in (target, current):
        if not oid or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise ValueError("快照编号不对")
    with _repo(cwd) as git:
        if not git or not current:
            raise ValueError("找不到项目的 Git 仓库")
        paths = _changed(git, current, target)
        if only is not None:
            paths.intersection_update(p.encode() for p in only)
        ignored = _ignored(git, paths)
        # 退回时可能把 .gitignore 一起改了。撤销时允许同时找回被这条规则挡住、
        # 已经由我们删掉的文件，绝不覆盖仍在磁盘上的忽略文件。
        if only is not None and any(Path(p.decode()).name == ".gitignore" for p in paths):
            ignored = {p for p in ignored if os.path.lexists(git.root / p.decode())}
        paths -= ignored
        for name in paths:
            # 快照不包含超大文件。不能覆盖它们，也不能让 Git 为写入同名文件而清空目录。
            path = git.root / name.decode("utf-8")
            if not path.is_relative_to(git.root) or ".." in path.parts:
                raise ValueError("快照里有项目以外的路径")
            parent = path.parent
            while parent != git.root:
                if parent.is_file() or parent.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(parent)):
                    raise ValueError(f"路径经过同名文件或目录链接，不能恢复：{_text(name)}")
                parent = parent.parent
            if not path.is_symlink() and (path.is_dir() or (path.is_file() and path.stat().st_size > MAX_FILE)):
                raise ValueError(f"这里有同名目录或超过 50 MB 的文件，不能覆盖：{_text(name)}")
        return sorted(p.decode() for p in paths)


def restore(cwd, target, current=None, *, only=None):
    """恢复后重新拍照，核对整个工作区。撤销只核对本次退回涉及的路径。"""
    current = current or capture(cwd)
    paths = restore_paths(cwd, target, current, only)
    with _repo(cwd) as git:
        if not git:
            raise ValueError("找不到项目的 Git 仓库")
        ignored = _changed(git, current, target) - {p.encode() for p in paths}
        if any(Path(p).name == ".gitignore" for p in paths):
            ignored.update(git.run("ls-files", "--others", "--ignored", "--exclude-standard", "-z").split(b"\0"))
        if paths:
            # 用「现在」填临时 index，让 Git 也能删除后来新增、从未暂存过的文件。
            git.env["GIT_INDEX_FILE"] = str(git.tmp / "restore-index")
            git.env["GIT_LITERAL_PATHSPECS"] = "1"
            git.run("read-tree", current)
            git.run("restore", "--source=" + target, "--worktree", "--pathspec-from-file=-",
                    "--pathspec-file-nul", data=b"".join(p.encode() + b"\0" for p in paths))
    # 换回以真实 index 为起点的新快照，防止临时 index 掩盖差异。
    actual = capture(cwd)
    with _repo(cwd) as git:
        if not git or not actual:
            raise RuntimeError("找不到项目，没法核对文件")
        remaining = _changed(git, actual, target) - ignored
        if only is not None:
            remaining.intersection_update(p.encode() for p in only)
        remaining -= _ignored(git, remaining)
        if remaining:
            raise RuntimeError(f"核对后还有 {len(remaining)} 个文件和快照不一致，例如 {_text(min(remaining))}")


def _files(raw):
    # 同一次 diff 先给出状态和路径，再按相同顺序给出行数。改名有两个路径。
    fields = iter(raw.split(b"\0"))
    files = []
    field = next(fields)
    while field.startswith(b":"):
        kind = field.split()[-1][:1]
        old = _text(next(fields)) if kind == b"R" else None
        path = _text(next(fields))
        status = {b"A": "新增", b"D": "删除", b"R": "改名"}.get(kind, "改动")
        files.append({"path": path, "old_path": old, "status": status})
        field = next(fields)
    for f in files:
        add, delete, path = field.split(b"\t", 2)
        if not path:
            next(fields)
            path = next(fields)
        if _text(path) != f["path"]:
            raise RuntimeError("Git 返回的改动路径和行数对不上")
        binary = add == b"-"
        f.update({"add": 0 if binary else int(add), "del": 0 if binary else int(delete), "binary": binary})
        field = next(fields)
    return files


def _diff(git, a, b, patch):
    if not git:
        raise RuntimeError("找不到项目的 Git 仓库")
    args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--submodule=short", "-M"]
    files = _files(git.run(*args, "--raw", "--numstat", "-z", a, b, "--"))
    result = {"files": files, "add": sum(f["add"] for f in files), "del": sum(f["del"] for f in files)}
    if patch:
        # 让 Git 写临时文件，避免一次把整个项目的差异读进内存。
        with tempfile.TemporaryFile() as out:
            git.run(*args, "--patch", a, b, "--", out=out)
            out.seek(0)
            data = out.read(MAX_PATCH + 1)
        # 非 UTF-8 的字节换成替代字符后可能更长。按实际返回的字节数截，末尾不留半个汉字。
        encoded = _text(data).encode("utf-8")
        result["patch"] = encoded[:MAX_PATCH].decode("utf-8", "ignore")
        if len(encoded) > MAX_PATCH:
            result["truncated"] = True
    return result


def diff(cwd, a, b, *, patch=True):
    with _repo(cwd) as git:
        return _diff(git, a, b, patch)


def _working(git, head, patch):
    # 查询时，连未挂引用的提交和文件内容也只写进临时目录。
    objects = git.tmp / "objects"
    objects.mkdir()
    git.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(git.git_path("objects"))
    git.env["GIT_OBJECT_DIRECTORY"] = str(objects)
    now = git.snapshot(head, "现在")
    return _diff(git, head or git.empty_tree(), now, patch)


def status(cwd):
    with _repo(cwd) as git:
        if not git:
            return {"root": None}
        head = git.head()
        return {"root": str(git.root), "branch": git.line("symbolic-ref", "--short", "-q", "HEAD", missing=True),
                "head": git.line("rev-parse", "--short", head) if head else None,
                "uncommitted": _working(git, head, False)}


def repo_diff(cwd, kind, ref=""):
    if kind not in ("uncommitted", "commit"):
        raise ValueError("请选择未提交改动或一次提交")
    if (kind == "commit" or ref) and not re.fullmatch(r"[0-9a-fA-F]{4,64}", ref):
        raise ValueError("提交编号只能用 4 到 64 位十六进制字符")
    with _repo(cwd) as git:
        if not git:
            raise ValueError("这个项目不在 Git 仓库里")
        if kind == "uncommitted":
            return _working(git, git.head(), True)
        # 合并提交和第一个父提交比较，第一次提交和空目录比较。
        ids = git.line("rev-list", "--parents", "-1", ref, "--").split()
        if not ids:
            raise ValueError("找不到这个提交")
        return _diff(git, ids[1] if len(ids) > 1 else git.empty_tree(), ids[0], True)
