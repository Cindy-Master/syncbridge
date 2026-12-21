"""对话台的显式 Git 操作。查询只读本地引用，网络操作由调用方单独触发。

失败抛 VcsError。提交返回提交号或 None，拉取返回冲突路径列表（成功为空），
路径清单相对仓库根目录。普通提交保留用户的身份、签名设置和 Git 钩子。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path


class VcsError(RuntimeError):
    """可以直接展示给用户的操作错误。"""


def _run(cwd, program, *args, data=b""):
    exe = shutil.which(program + ".exe" if os.name == "nt" else program)
    # Windows 的 which 还可能找到启动目录中的同名程序或 .cmd 包装脚本。
    if not exe or not os.path.isabs(exe) or (os.name == "nt" and not exe.lower().endswith(".exe")):
        raise VcsError(f"找不到 {program}，请先安装并加入 PATH")
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
                "GIT_LITERAL_PATHSPECS", "GH_REPO", "GH_DEBUG"):
        env.pop(key, None)
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never", GIT_NO_LAZY_FETCH="1",
               GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", LC_ALL="C")
    if program == "git":
        env["GIT_LITERAL_PATHSPECS"] = "1"
    try:
        return subprocess.run([exe, *args], cwd=cwd, input=data, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise VcsError(f"{program} 操作超过 180 秒，请检查仓库当前状态") from None
    except FileNotFoundError:
        raise VcsError(f"找不到 {program} 或项目目录，请检查安装和路径") from None
    except (OSError, ValueError) as exc:
        raise VcsError(f"无法运行 {program}，请检查安装、目录和参数（{exc}）") from None


def _error(result):
    detail = (result.stderr or result.stdout).decode("utf-8", "replace")
    detail = re.sub(r"(://)[^/\s]+@", r"\1***@", detail)
    return VcsError(f"Git 操作失败，退出码 {result.returncode}\n{detail.strip()[-1200:]}")


def _git(cwd, *args, data=b"", missing=False):
    result = _run(cwd, "git", *args, data=data)
    if missing and result.returncode == 1:
        return None
    if result.returncode:
        raise _error(result)
    return result.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n")


def status(cwd):
    """同一文件可以同时有暂存和未暂存的修改。重命名列新路径。"""
    info = dict(branch=None, upstream=None, ahead=0, behind=0,
                staged=[], unstaged=[], untracked=[], conflicts=[])
    raw = _git(cwd, "--no-optional-locks", "-c", "core.fsmonitor=false",
               "status", "--porcelain=v2", "-z", "--branch",
               "--ahead-behind", "--untracked-files=all", "--ignore-submodules=none")
    records = iter(raw.split("\0"))
    for line in records:
        if line.startswith("# branch.head "):
            name = line.removeprefix("# branch.head ")
            if name not in ("(detached)", "(unknown)"):
                info["branch"] = name
        elif line.startswith("# branch.upstream "):
            info["upstream"] = line.removeprefix("# branch.upstream ")
        elif line.startswith("# branch.ab "):
            plus, minus = line.split()[-2:]
            info["ahead"], info["behind"] = int(plus), -int(minus)
        elif line.startswith("? "):
            info["untracked"].append(line[2:])
        elif line.startswith(("1 ", "2 ", "u ")):
            kind = line[0]
            fields = line.split(" ", {"1": 8, "2": 9, "u": 10}[kind])
            index, work = fields[1]
            path = fields[-1]
            if kind == "2":
                next(records)  # 原路径单独占一条，不能再当作状态记录解析
            if kind == "u":
                info["conflicts"].append(path)
            else:
                if index != ".":
                    info["staged"].append(path)
                if work != ".":
                    info["unstaged"].append(path)
    return info


def _require_clean(cwd):
    state = status(cwd)
    if any(state[k] for k in ("staged", "unstaged", "untracked", "conflicts")):
        raise VcsError("工作区有未提交的改动或未跟踪文件，请先提交或自行处理")


def _current(cwd):
    name = _git(cwd, "branch", "--show-current")
    if not name:
        raise VcsError("当前处于分离 HEAD 状态，请先切换到本地分支")
    return name


def branches(cwd):
    current = _git(cwd, "branch", "--show-current") or None
    names = _git(cwd, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/").splitlines()
    if current and current not in names:  # 还没有首次提交
        names.append(current)
    remotes = _git(cwd, "remote").splitlines()
    default = None
    if remotes:
        remote = "origin" if "origin" in remotes else remotes[0]
        prefix = f"refs/remotes/{remote}/"
        ref = _git(cwd, "rev-parse", "--verify", "--quiet", "--symbolic-full-name",
                   prefix + "HEAD", missing=True)
        if ref and ref.startswith(prefix) and ref != prefix + "HEAD":
            default = ref[len(prefix):]
    if not default:
        default = "master" if "master" in names and "main" not in names else "main"
    return {"current": current, "default": default,
            "branches": [{"name": n, "current": n == current} for n in names]}


def _branch_name(cwd, name):
    # --branch 会展开 @{-1}，不接受这种间接指定。
    if (not name or name.startswith("-") or "@{" in name or
            _run(cwd, "git", "check-ref-format", "--branch", name).returncode):
        raise VcsError("分支名无效，请使用合法的 Git 分支名")


def _revision(cwd, ref):
    if not ref or ref.startswith("-"):
        raise VcsError("起点引用无效")
    return _git(cwd, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def create_branch(cwd, name, from_ref="HEAD"):
    """只建分支，不切换，也不把基线分支设为推送目标。"""
    _branch_name(cwd, name)
    _git(cwd, "branch", "--no-track", "--", name, _revision(cwd, from_ref))


def switch_branch(cwd, name):
    _branch_name(cwd, name)
    _require_clean(cwd)
    _git(cwd, "switch", "--no-guess", "--", name)


def worktree_list(repo_root):
    raw = _git(repo_root, "worktree", "list", "--porcelain", "-z")
    items = []
    for block in raw.split("\0\0"):
        if not block:
            continue
        fields = {}
        for record in block.split("\0"):
            key, _, value = record.partition(" ")
            fields[key] = value
        items.append({"path": str(Path(fields["worktree"])),
                      "branch": fields.get("branch", "").removeprefix("refs/heads/") or None,
                      "head": fields.get("HEAD"), "locked": "locked" in fields,
                      "main": not items})
    return items


def _plain(path):
    """不要先 resolve 再检查，否则会把联接目标误当作用户指定的目录。"""
    if ".." in path.parts:
        raise VcsError("工作区路径不能含有上级目录")
    for part in (*reversed(path.parents), path):
        meta = part.lstat()
        if stat.S_ISLNK(meta.st_mode) or _reparse(meta):
            raise VcsError(f"工作区路径含有链接或重解析点，已拒绝操作（{part}）")


def _reparse(meta):
    return getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def worktree_add(repo_root, thread_id, base_branch):
    root = Path(repo_root).absolute()
    key = thread_id[:8]
    reserved = re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9]", key, re.IGNORECASE)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,8}", key) or reserved:
        raise VcsError("对话编号不能用作工作区目录名")
    if not root.name or Path(_git(root, "rev-parse", "--show-toplevel")) != root:
        raise VcsError("请从仓库根目录创建工作区")
    start = _revision(root, base_branch)
    parent = root.with_name(root.name + ".syncbridge-worktrees")
    dest = parent / key
    try:
        _plain(root)
        parent.mkdir(exist_ok=True)
        _plain(parent)
        if os.path.lexists(dest):
            raise VcsError("该对话的工作区目录已存在，不能覆盖")
        _git(root, "worktree", "add", "--no-track", "-b", f"syncbridge/{key}",
             "--", str(dest), start)
    except OSError as exc:
        raise VcsError(f"创建工作区失败（{exc}）") from None
    return str(dest)


def _windows_links(root):
    """旧版 Git for Windows 会穿过 NTFS 联接。只枚举实体目录，不递归删除。"""
    links = []
    if os.name == "nt":
        pending = [root]
        while pending:
            folder = pending.pop()
            _plain(folder)
            with os.scandir(folder) as entries:
                for entry in entries:
                    meta = entry.stat(follow_symlinks=False)
                    if _reparse(meta):
                        tag = meta.st_reparse_tag
                        if tag not in (stat.IO_REPARSE_TAG_MOUNT_POINT, stat.IO_REPARSE_TAG_SYMLINK):
                            raise VcsError("工作区含有未知重解析点，不能安全删除")
                        if (tag == stat.IO_REPARSE_TAG_MOUNT_POINT or
                                meta.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY):
                            links.append((Path(entry.path), tag))
                    elif stat.S_ISDIR(meta.st_mode):
                        pending.append(Path(entry.path))
    return links


def worktree_remove(path, force=False):
    """仅移除登记过的附加工作区，保留其分支。force 不能绕过路径和锁检查。"""
    target = Path(path).absolute()
    try:
        _plain(target)
        marker = target / ".git"
        if not marker.is_file():
            raise VcsError("只能删除已登记的附加工作区根目录")
        _plain(marker)
        admin = Path(_git(target, "rev-parse", "--absolute-git-dir"))
        common = Path(_git(target, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        _plain(admin)
        if admin.parent != common / "worktrees":
            raise VcsError("工作区管理目录与仓库不符")
        _plain(admin / "gitdir")
        back = (admin / "gitdir").read_text(encoding="utf-8").rstrip("\r\n")
        if Path(os.path.abspath(admin / back)) != marker:
            raise VcsError("工作区反向登记路径不符")
        trees = worktree_list(common)
        item = next((w for w in trees if not w["main"] and Path(w["path"]) == target), None)
        if not item or Path(_git(target, "rev-parse", "--show-toplevel")) != target:
            raise VcsError("该目录不是本仓库登记的附加工作区")
        if item["locked"]:
            raise VcsError("工作区已锁定，请先手动解锁")
        if _windows_links(admin):
            raise VcsError("工作区管理目录含有联接，已拒绝删除")
        links = _windows_links(target)
        if force is not True:
            if links:
                raise VcsError("工作区含有目录联接，请先处理或明确强制删除")
            _require_clean(target)
        for link, tag in links:
            _plain(link.parent)
            if getattr(link.lstat(), "st_reparse_tag", None) != tag:
                raise VcsError("目录联接已变化，已停止删除")
            link.rmdir()  # 仅解除联接，不接触其指向的目录或文件
        _plain(target)
        options = ["--force"] if force is True else []
        _git(common, f"--git-dir={common}", "-c", "core.fsmonitor=false",
             "worktree", "remove", *options, "--", str(target))
    except OSError as exc:
        raise VcsError(f"无法安全移除工作区（{exc}）") from None


def commit(cwd, message, paths=None):
    """paths 相对 cwd，按字面匹配。None 或空列表只提交 cwd 及其子目录。"""
    if not message.strip():
        raise VcsError("提交说明不能为空")
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    selection = []
    for path in paths or ():
        p = Path(path)
        if not os.fspath(path) or p.anchor or ".." in p.parts:
            raise VcsError("提交路径必须是当前目录内的相对路径")
        selection.append(p.as_posix())
    if status(cwd)["conflicts"]:
        raise VcsError("仍有未解决的冲突，请先手动处理")
    specs = selection or ["."]
    if selection:
        # 已经 git rm 的文件在索引中消失，不能再传给 add，但仍要传给 commit。
        files = _git(cwd, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                     "--", *specs)
        if files:
            _git(cwd, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
                 data=files.encode("utf-8", "surrogateescape"))
    else:
        _git(cwd, "add", "-A", "--", ".")
    # 根目录全量提交使用普通 commit，以便提交手动解决冲突后的合并结果。
    partial = bool(selection or _git(cwd, "rev-parse", "--show-prefix"))
    if (_git(cwd, "diff", "--cached", "--quiet", "--no-ext-diff", "--", *specs,
             missing=True) is not None and
            (partial or not _git(cwd, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", missing=True))):
        return None
    # 即使选择整个子目录也不能夹带别处已经暂存的改动。
    scope = ["--only", "--", *specs] if partial else []
    _git(cwd, "commit", "-m", message, *scope)
    return _git(cwd, "rev-parse", "--verify", "HEAD")


def push(cwd):
    """只允许向一个已配置的远程推送当前分支。没有上游时发布到 origin。"""
    branch = _current(cwd)
    source = "refs/heads/" + branch
    remote = _git(cwd, "config", "--get", f"branch.{branch}.remote", missing=True)
    merge = _git(cwd, "config", "--get-all", f"branch.{branch}.merge", missing=True)
    publish = not merge
    if publish:
        remote, merge = "origin", source
    if not remote or remote not in _git(cwd, "remote").splitlines() or remote.startswith("-"):
        raise VcsError("找不到可推送的上游远程仓库，请检查上游或 origin 配置")
    if not merge.startswith("refs/heads/") or _run(cwd, "git", "check-ref-format", merge).returncode:
        raise VcsError("当前分支的上游配置无效或有多个目标")
    if _git(cwd, "config", "--bool", "--get", f"remote.{remote}.mirror", missing=True) == "true":
        raise VcsError("已拒绝镜像推送，请检查远程配置")
    url = _git(cwd, "remote", "get-url", "--", remote)
    if _git(cwd, "remote", "get-url", "--push", "--all", "--", remote) != url:
        raise VcsError("拉取和推送地址不一致或有多个推送地址，无法确认目标")
    # 显式限制抓取的写入范围，不使用仓库自定义的 fetch/push 通配映射。
    prefix = f"refs/remotes/{remote}/"
    _git(cwd, "fetch", "--no-tags", "--no-prune", "--no-recurse-submodules",
         "--no-write-fetch-head", "--refmap=", "--", remote, f"refs/heads/*:{prefix}*")
    tracking = prefix + merge.removeprefix("refs/heads/")
    if _git(cwd, "show-ref", "--verify", "--quiet", tracking, missing=True) is not None:
        behind = int(_git(cwd, "rev-list", "--count", f"{source}..{tracking}", "--"))
        if behind:
            raise VcsError(f"本地分支落后远程 {behind} 个提交，请先拉取再推送")
    if _current(cwd) != branch:
        raise VcsError("当前分支已经改变，请重新确认后推送")
    options = ["--set-upstream"] if publish else []
    _git(cwd, "push", "--no-follow-tags", "--recurse-submodules=no", *options,
         "--", remote, f"{source}:{merge}")
    return tracking.removeprefix("refs/remotes/")


def pull_rebase(cwd):
    _current(cwd)
    _require_clean(cwd)
    result = _run(cwd, "git", "-c", "rerere.enabled=false", "-c", "rebase.updateRefs=false",
                  "pull", "--rebase", "--no-autostash", "--no-recurse-submodules")
    if result.returncode:
        conflicts = status(cwd)["conflicts"]
        if conflicts:
            return conflicts
        raise _error(result)
    return []


def _pr_url(url):
    if isinstance(url, str) and re.fullmatch(r"https://[\w.:-]+/[^/\s]+/[^/\s]+/pull/\d+", url):
        return url
    raise VcsError("gh 未返回有效的拉取请求地址，请先检查 GitHub 上的结果")


def pull_request(cwd, title, body, base=None):
    """使用 gh 自身的登录状态。显式 --head，避免 gh 自动推送或创建 fork。"""
    if _run(cwd, "gh", "auth", "status").returncode:
        raise VcsError("gh 未登录或认证检查失败，请先检查 gh auth status")
    branch = _current(cwd)
    view = _run(cwd, "gh", "pr", "view", "--json", "state,url,headRefName")
    if not view.returncode:
        try:
            info = json.loads(view.stdout)
        except (ValueError, UnicodeError):
            raise VcsError("无法解析 gh 返回的拉取请求") from None
        if not isinstance(info, dict) or info.get("headRefName") != branch:
            raise VcsError("gh 返回的拉取请求与当前分支不符")
        if info.get("state") == "OPEN":
            return _pr_url(info.get("url"))
        if info.get("state") not in ("CLOSED", "MERGED"):
            raise VcsError("无法确认已有拉取请求的状态")
    elif b"no pull requests found" not in view.stderr.lower():
        raise VcsError("gh 查询拉取请求失败，请检查仓库和访问权限")
    base = base or branches(cwd)["default"]
    _branch_name(cwd, base)
    if not title.strip() or _current(cwd) != branch:
        raise VcsError("请检查拉取请求标题和当前分支")
    created = _run(cwd, "gh", "pr", "create", "--title", title, "--body-file", "-",
                   "--base", base, "--head", branch, "--no-maintainer-edit",
                   data=body.encode("utf-8"))
    if created.returncode:
        raise VcsError("gh 创建拉取请求失败，请检查分支是否已推送、目标分支和访问权限")
    return _pr_url(created.stdout.decode("utf-8", "replace").strip())
