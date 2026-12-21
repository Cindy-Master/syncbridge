"""本机项目脚本。每个后台共用一个 ProjectScripts(app.env.state, terminals)。

syncbridge.json 示例（有此文件时完全忽略 t3.json）：
{
  "actions": [{"name": "开发", "command": "npm run dev", "description": "前端",
               "cwd": "web", "long_running": true, "stop_on_settle": true}],
  "setup": "npm ci",
  "settle": {"command": "npm run clean", "cwd": "web"}
}

项目根和专用工作区必须来自后台对话记录。仅用户确认入口可调用 confirm，
需展示整个 actions、setup、settle 和项目路径，回传展示时的 fingerprint。
确认不会启动命令。started 仅表示已写入终端，输出与后续交互归终端管理。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from pathlib import Path, PureWindowsPath

from .terminal import TerminalManager


class ScriptConfigError(ValueError):
    """可直接反馈给用户的配置错误。"""


_MAX_BYTES = 1024 * 1024
_FIELDS = {"name", "command", "description", "cwd", "long_running", "stop_on_settle"}


def _t3_json(text):
    """只在字符串外处理 T3 的注释和尾逗号，保留行列和命令原文。"""
    chars = list(text)
    # 未闭合的块注释一次读到末尾即报错，避免在大量 “/*” 上反复扫描。
    tokens = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*|/\*.*?(?:\*/|\Z)|\S', re.S)
    previous = comma = None
    for match in tokens.finditer(text):
        token = match[0]
        if token == '"' or (token.startswith("/*") and not token[2:].endswith("*/")):
            raise json.JSONDecodeError("字符串或注释未闭合", text, match.start())
        if token.startswith(("//", "/*")):
            for i in range(match.start(), match.end()):
                if chars[i] not in "\r\n":
                    chars[i] = " "
            continue
        if token in ("]", "}") and comma is not None:
            chars[comma] = " "
        comma = match.start() if token == "," and previous not in ("[", "{", ",") else None
        previous = token
    return "".join(chars)


def _decode(data, source):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ScriptConfigError(f"{source}：字段 {key!r} 重复")
            obj[key] = value
        return obj

    def invalid(value):
        raise ScriptConfigError(f"{source}：非法 JSON 数值 {value}")

    try:
        text = data.decode("utf-8-sig")
        if source == "t3.json":
            text = _t3_json(text)
        return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)
    except UnicodeDecodeError as exc:
        raise ScriptConfigError(f"{source}：第 {exc.start + 1} 字节不是有效的 UTF-8") from None
    except json.JSONDecodeError as exc:
        raise ScriptConfigError(f"{source} 第 {exc.lineno} 行第 {exc.colno} 列：JSON 语法错误") from None
    except ScriptConfigError:
        raise
    except (RecursionError, ValueError):
        raise ScriptConfigError(f"{source}：JSON 嵌套过深或数字过长") from None


def _object(value, pos, fields=None):
    if not isinstance(value, dict):
        raise ScriptConfigError(f"{pos}：应为对象")
    if fields is not None:
        for key in value:
            if key not in fields:
                raise ScriptConfigError(f"{pos}.{key!r}：不支持的字段")


def _string(value, pos, limit, *, optional=False):
    if (not isinstance(value, str) or not value.isprintable() or len(value) > limit
            or (not optional and not value.strip())):
        raise ScriptConfigError(f"{pos}：应为最多 {limit} 字的单行可打印字符串"
                                + ("" if optional else "，不能为空"))
    return value


def _flag(obj, key, pos, default=False):
    value = obj.get(key, default)
    if type(value) is not bool:
        raise ScriptConfigError(f"{pos}.{key}：应为布尔值 true 或 false")
    return value


def _action(item, pos, *, t3=False, hook=None):
    if hook and isinstance(item, str):
        item = {"command": item}
    _object(item, pos, None if t3 else _FIELDS)
    name = _string(item.get("name", hook), pos + ".name", 128).strip()
    command = _string(item.get("command"), pos + ".command", 4096)
    stop = _flag(item, "stopOnSettle" if t3 else "stop_on_settle", pos)
    native = {} if t3 else item
    description = _string(native.get("description", ""), pos + ".description", 1024, optional=True)
    cwd = _string(native.get("cwd", "."), pos + ".cwd", 512)
    path = PureWindowsPath(cwd)
    if (path.anchor or ":" in cwd or ".." in path.parts
            or any(part.endswith((".", " ")) for part in path.parts)
            or any(c in cwd for c in '<>"|?*')):
        raise ScriptConfigError(f"{pos}.cwd：只能指定项目内的相对子目录，不能含上级目录")
    return dict(name=name, command=command, description=description, cwd=str(path),
                long_running=_flag(native, "long_running", pos, stop), stop_on_settle=stop)


def _validate(obj, source):
    t3 = source == "t3.json"
    _object(obj, source, None if t3 else {"actions", "setup", "settle", "$schema"})
    if "$schema" in obj:
        _string(obj["$schema"], source + ".$schema", 2048)
    key = "scripts" if t3 else "actions"
    items = obj.get(key, [])
    if not isinstance(items, list) or len(items) > 50:
        raise ScriptConfigError(f"{source}.{key}：应为最多 50 项的数组")
    actions = []
    names = set()
    hooks = {"setup": None, "settle": None}
    for index, item in enumerate(items):
        pos = f"{source}.{key}[{index}]"
        action = _action(item, pos, t3=t3)
        name = action["name"].casefold()
        if name in names:
            raise ScriptConfigError(f"{pos}.name：脚本名称重复")
        names.add(name)
        actions.append(action)
        if t3:
            # 和 T3 一样，同一种触发器只选列表中第一个匹配项。
            for hook, field in (("setup", "runOnWorktreeCreate"), ("settle", "runOnSettle")):
                if _flag(item, field, pos) and hooks[hook] is None:
                    hooks[hook] = action
    if not t3:
        for hook in hooks:
            if hook in obj:
                hooks[hook] = _action(obj[hook], f"{source}.{hook}", hook=hook)
    return dict(actions=actions, **hooks)


def _plain(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ScriptConfigError(f"{path}：不能使用链接或重解析点")
    return info


def _directory(value):
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith("\\") or ".." in path.parts:
        raise ScriptConfigError(f"{value}：请指定本机绝对目录")
    for part in (*reversed(path.parents), path):
        if not stat.S_ISDIR(_plain(part).st_mode):
            raise ScriptConfigError(f"{part}：应为目录")
    return path.resolve(strict=True)


def _digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def load_project_scripts(project_root):
    """只读根目录，不合并两份配置，不从损坏的主配置回退。"""
    root = _directory(project_root)
    for source in ("syncbridge.json", "t3.json"):
        path = root / source
        try:
            info = _plain(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ScriptConfigError(f"{source}：应为普通文件")
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ScriptConfigError(f"{source}：文件超过 1 MiB")
        scripts = _validate(_decode(data, source), source)
        # 包括触发方式、目录和停止策略。只改 JSON 排版不会授权额外行为。
        fingerprint = _digest([str(root), source, scripts])
        return dict(project_root=str(root), source=source, fingerprint=fingerprint, **scripts)
    return dict(project_root=str(root), source=None, fingerprint=None, actions=[], setup=None, settle=None)


class ProjectScripts:
    def __init__(self, state, terminals: TerminalManager):
        self._state = Path(state).resolve() / "project-scripts"
        self._terminals = terminals
        self._services = {}
        self._lock = threading.RLock()

    def _record(self, config):
        root = Path(config["project_root"])
        if self._state.is_relative_to(root):
            raise ScriptConfigError("脚本信任记录不能存放在项目中")
        return self._state / (_digest(str(root)) + ".trust")

    def _trusted(self, config):
        if not config["fingerprint"]:
            return False
        path = self._record(config)
        try:
            _plain(self._state)
            if not stat.S_ISREG(_plain(path).st_mode):
                return False
            with path.open("rb") as stream:
                return stream.read(65) == config["fingerprint"].encode("ascii")
        except (OSError, ScriptConfigError):
            return False

    def describe(self, project_root):
        config = load_project_scripts(project_root)
        return dict(config, trusted=self._trusted(config))

    def confirm(self, project_root, fingerprint):
        """只有用户看过的那份配置才可确认。每个项目只保留最近一次确认。"""
        with self._lock:
            config = load_project_scripts(project_root)
            if not config["fingerprint"] or fingerprint != config["fingerprint"]:
                raise ScriptConfigError("项目脚本已变化，请重新查看完整命令后确认")
            path = self._record(config)
            self._state.mkdir(parents=True, exist_ok=True)
            _plain(self._state)
            with tempfile.NamedTemporaryFile(dir=self._state, delete=False) as tmp:
                tmp.write(fingerprint.encode("ascii"))
            try:
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def run_action(self, thread_id, project_root, name, *, workspace=None):
        with self._lock:
            config = self.describe(project_root)
            for action in config["actions"]:
                if action["name"] == name:
                    return self._start(thread_id, config, workspace, action)
            raise ScriptConfigError("项目中没有这个脚本")

    def run_setup(self, thread_id, project_root, workspace):
        """创建专用工作区后调用。按目录实例去重，重建同名目录可再次触发。"""
        with self._lock:
            return self._hook(thread_id, project_root, workspace, "setup")

    def settle(self, thread_id, project_root, workspace=None):
        """即使配置已改变或丢失，仍按启动时的标记关闭该对话的服务。"""
        with self._lock:
            stopped = []
            services = self._services.get(thread_id, {})
            for number, stop in list(services.items()):
                if stop:
                    self._terminals.close(thread_id, number)
                    stopped.append(number)
                    del services[number]
                elif number not in self._terminals.list(thread_id):
                    del services[number]
            if not services:
                self._services.pop(thread_id, None)
            result = self._hook(thread_id, project_root, workspace, "settle")
            return dict(result, stopped=stopped)

    def _hook(self, thread_id, project_root, workspace, hook):
        if workspace is None:
            return {"status": "no_workspace"}
        base = _directory(workspace)
        config = self.describe(project_root)
        if base == Path(config["project_root"]):
            return {"status": "no_workspace"}
        action = config[hook]
        if not action:
            return {"status": "no_script"}
        if hook == "settle" or not config["trusted"]:
            return self._start(thread_id, config, base, action)
        info = base.stat()
        key = _digest([config["project_root"], thread_id, str(base), info.st_ino,
                       getattr(info, "st_birthtime_ns", None)])
        marker = self._state / (key + ".setup")
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            return {"status": "already_setup"}
        try:
            return self._start(thread_id, config, base, action)
        except BaseException:
            marker.unlink(missing_ok=True)
            raise

    def _start(self, thread_id, config, workspace, action):
        base = Path(config["project_root"]) if workspace is None else _directory(workspace)
        target = base / action["cwd"]
        if not config["trusted"]:
            return dict(config, status="needs_confirmation", message="需要你先确认",
                        command=action["command"], cwd=str(target))
        try:
            cwd = _directory(target)
        except OSError as exc:
            raise ScriptConfigError(f'{config["source"]}：脚本 {action["name"]} 的 cwd 不可用（{target}）') from exc
        if not cwd.is_relative_to(base):
            raise ScriptConfigError("cwd：脚本目录超出工作区")
        number = self._terminals.open(thread_id, str(cwd))
        try:
            terminal = self._terminals.get(thread_id, number)
            # 开终端期间可能发生拉取或重新确认。只写入已审阅的同一份快照。
            current = self.describe(config["project_root"])
            if current["fingerprint"] != config["fingerprint"] or not current["trusted"]:
                raise ScriptConfigError("脚本或信任记录已变化，请重新查看并确认")
            if _directory(target) != cwd:
                raise ScriptConfigError("脚本工作目录已变化")
            terminal.write(action["command"] + "\r")
        except BaseException:
            self._terminals.close(thread_id, number)
            raise
        if action["long_running"] or action["stop_on_settle"]:
            self._services.setdefault(thread_id, {})[number] = action["stop_on_settle"]
        return dict(status="started", terminal_id=number, cwd=str(cwd))
