"""对话台工具配置。ToolsConfig(env.state, env.home) 的读操作不建目录。

list_servers 是界面视图。env/headers 里除安全引用外的字符串自动用 DPAPI 保存，
{"saved": True} 原样回传表示保留，None 表示导入时未带过来的必填值。
command、args、url 是公开字段，敏感参数请用变量引用。仅 sessions_mcp_servers
返回含明文的会话参数，禁止记录、缓存到磁盘或发给界面。各家适配器另行转换格式。
只读扫描和会话解析可传 issues=[] 收集原因，省略时记入日志。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import stat
import tempfile
import threading
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

_PROVIDERS = ("claude", "codex", "antigravity", "dsh")
_LOCK = threading.RLock()
_MAX_BYTES = 8 * 1024 * 1024
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_VAR = r"[A-Za-z_][A-Za-z_0-9]*"
_REF = re.compile(r"\$\{(?:env:)?(" + _VAR + r")(?::-([^}]*))?\}")
_PUBLIC = re.compile(r"(?:(?:Bearer|Basic|Token) )?\$\{(?:env:)?" + _VAR + r"(?::-)?\}")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+")
_SAVED = {"saved": True}


def _report(issues, message):
    if issues is None:
        logging.getLogger(__name__).warning("%s", message)
    else:
        issues.append(message)


def _text(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("需要不含空字符的字符串")
    value.encode("utf-8")
    return value


def _label(value):
    if not _text(value).strip() or not value.isprintable():
        raise ValueError("名称为空或含控制字符")
    return value


def _name(name):
    if not _NAME.fullmatch(_text(name)) or name == "syncbridge":
        raise ValueError("服务名须以小写字母开头，仅含小写字母、数字、-、_，最多 48 字，syncbridge 已保留")


def _provider(provider):
    if provider not in _PROVIDERS:
        raise ValueError("未知工具")


def _mapping(value):
    if not isinstance(value, dict):
        raise ValueError("需要键值表")
    return value


def _check_url(value):
    _label(value)
    if any(c.isspace() for c in value) or "\\" in value:
        raise ValueError("URL 含非法字符")
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        raise ValueError("需要不含登录信息的 HTTP(S) 地址")
    if url.port == 0:
        raise ValueError("URL 端口无效")


def _normalize(config, *, stored=False):
    """构造白名单字段。拒绝把手工写入的明文当作界面数据读出来。"""
    data = _mapping(config)
    stdio = "command" in data
    kind, field = ("stdio", "env") if stdio else ("http", "headers")
    allowed = {"command", "args"} if stdio else {"url"}
    if data.keys() - allowed - {"type", "enabled", field} or data.get("type", kind) != kind:
        raise ValueError("服务类型或字段不匹配")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 应为布尔值")
    result = {"type": kind, "enabled": enabled}
    if stdio:
        result["command"] = _label(data["command"])
        args = data.get("args", [])
        if not isinstance(args, list):
            raise ValueError("args 应为列表")
        result["args"] = [None if arg is None else _text(arg) for arg in args]
    else:
        url = _text(data.get("url"))
        if not _REF.fullmatch(url):
            _check_url(_REF.sub("1", url))
        result["url"] = url
    values = {}
    seen = set()
    for key, value in _mapping(data.get(field, {})).items():
        if not re.fullmatch(_VAR if stdio else _HEADER, _text(key)) or key.lower() in seen:
            raise ValueError("环境变量名或请求头名无效或重复")
        seen.add(key.lower())
        if isinstance(value, dict) and value == _SAVED and value["saved"] is True:
            value = _SAVED.copy()
        elif value is not None:
            _text(value)
            if stored and not _PUBLIC.fullmatch(value):
                raise ValueError("设置中存在未加密的值")
            if not stdio and ("\r" in value or "\n" in value):
                raise ValueError("请求头不可换行")
        values[key] = value
    result[field] = values
    return result


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(data: bytes, *, decrypt=False) -> bytes:
    """使用当前 Windows 用户的密钥，禁止弹窗，不启用 LOCAL_MACHINE。"""
    if os.name != "nt":
        raise OSError("保存秘密需要 Windows DPAPI")
    # LOAD_LIBRARY_SEARCH_SYSTEM32，避免从项目目录加载同名 DLL。
    crypt = ctypes.WinDLL("crypt32.dll", use_last_error=True, winmode=0x800)
    free = ctypes.WinDLL("kernel32.dll", winmode=0x800).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    call = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    ptr = ctypes.POINTER(_Blob)
    call.argtypes = [ptr, ctypes.c_void_p, ptr, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ptr]
    call.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buf))
    result = _Blob()
    try:
        if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(source.data, 0, source.size)
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            free(result.data)


def _read(path):
    with path.open("rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise _Skip("文件过大")
    return data


def _encode(data):
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def _replace(path, data):
    if len(data) > _MAX_BYTES:
        raise ValueError("文件过大")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    staging = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def _values(config):
    return config.get("env", config.get("headers", {}))


class ToolsConfig:
    def __init__(self, state: Path, home: Path | None = None):
        self.home = Path(home) if home is not None else Path.home()
        self.path = Path(state) / "tools.json"
        self.secrets = Path(state) / "secrets.bin"

    def _load(self):
        try:
            raw = _read(self.path)
        except FileNotFoundError:
            raw = b"{}"
        try:
            doc = _mapping(json.loads(raw.decode("utf-8-sig")))
            servers = _mapping(doc.get("mcpServers", {}))
            hidden = _mapping(doc.get("hiddenSkills", {}))
            off = _mapping(doc.get("hiddenServers", {}))
            for name, server in servers.items():
                _name(name)
                servers[name] = _normalize(server, stored=True)
            for provider, names in hidden.items():
                _provider(provider)
                if not isinstance(names, list):
                    raise ValueError
                for name in names:
                    _label(name)
            for provider, names in off.items():
                _provider(provider)
                if not isinstance(names, list):
                    raise ValueError
                for name in names:
                    _name(name)
            return {"mcpServers": servers, "hiddenSkills": hidden, "hiddenServers": off}
        except (ValueError, RecursionError):
            raise ValueError("tools.json 格式错误或包含明文，请检查文件") from None

    def _vault(self):
        try:
            raw = _read(self.secrets)
        except FileNotFoundError:
            return {}, None
        try:
            return _mapping(json.loads(_dpapi(raw, decrypt=True))), raw
        except (OSError, ValueError, RecursionError):
            raise ValueError("secrets.bin 无法解密或格式错误") from None

    def list_servers(self) -> dict:
        with _LOCK:
            return self._load()["mcpServers"]

    def add_server(self, name: str, config: dict):
        self._change(name, _normalize(config), create=True)

    def update_server(self, name: str, config: dict):
        """整条替换，界面读到的 saved 标记可以原样交回。"""
        self._change(name, _normalize(config))

    def remove_server(self, name: str):
        self._change(name, None)

    def set_enabled(self, name: str, enabled: bool):
        with _LOCK:
            doc = self._load()
            if not isinstance(enabled, bool):
                raise ValueError("enabled 应为布尔值")
            doc["mcpServers"][name]["enabled"] = enabled
            _replace(self.path, _encode(doc))

    def _change(self, name, config, *, create=False):
        _name(name)
        with _LOCK:
            doc = self._load()
            servers = doc["mcpServers"]
            if create and name in servers:
                raise ValueError("服务已存在")
            if not create and name not in servers:
                raise KeyError(name)
            old = servers.pop(name, {})
            private = {}
            if config is not None:
                field = "env" if "env" in config else "headers"
                values = config[field]
                for key, value in values.items():
                    if value is None or (isinstance(value, str) and _PUBLIC.fullmatch(value)):
                        continue
                    if value == _SAVED and old.get(field, {}).get(key) != _SAVED:
                        raise ValueError("没有对应的已保存值")
                    private[key] = value
                    values[key] = _SAVED.copy()
                servers[name] = config
            public = _encode(doc)
            # 普通配置变更无需解密其他服务的凭据，密文损坏也不能阻塞它们。
            if not private and _SAVED not in _values(old).values():
                _replace(self.path, public)
                return
            vault, original = self._vault()
            previous = _mapping(vault.pop(name, {}))
            for key, value in private.items():
                if value == _SAVED:
                    if key not in previous:
                        raise ValueError("没有对应的已保存值")
                    private[key] = _text(previous[key])
            if private:
                vault[name] = private
            if previous == private:
                _replace(self.path, public)
                return
            # 两个文件分别原子替换，设置提交失败时恢复原密文。临时文件也不含明文。
            _replace(self.secrets, _dpapi(_encode(vault)))
            try:
                _replace(self.path, public)
            except Exception:
                if original is None:
                    self.secrets.unlink(missing_ok=True)
                else:
                    _replace(self.secrets, original)
                raise

    def sessions_mcp_servers(self, provider: str, *, issues=None) -> dict:
        """按服务名返回已展开的配置，只含本对话台额外提供的服务。"""
        _provider(provider)
        with _LOCK:
            result = {}
            vault = None
            for name, config in self.list_servers().items():
                if not config.pop("enabled"):
                    continue
                field = "env" if "env" in config else "headers"
                values = config[field]
                if None in config.get("args", []):
                    _report(issues, f"{name} 缺少待填写的参数")
                    continue
                if None in values.values():
                    _report(issues, f"{name} 缺少待填写的 {field} 值")
                    continue
                if _SAVED in values.values():
                    if vault is None:
                        try:
                            vault, _ = self._vault()
                        except (OSError, ValueError):
                            vault = {}
                    try:
                        for key, value in values.items():
                            if value == _SAVED:
                                values[key] = _text(_mapping(vault[name])[key])
                    except (KeyError, ValueError, TypeError):
                        _report(issues, f"{name} 缺少已保存的值或无法解密")
                        continue
                missing = set()

                def expand(match):
                    var, default = match.groups()
                    value = os.environ.get(var)
                    if default is not None:
                        return value or default
                    if value is None:
                        missing.add(var)
                        return ""
                    return value

                for key in ("command", "url"):
                    if key in config:
                        config[key] = _REF.sub(expand, config[key])
                if "args" in config:
                    config["args"] = [_REF.sub(expand, arg) for arg in config["args"]]
                config[field] = {k: _REF.sub(expand, v) for k, v in values.items()}
                if missing:
                    _report(issues, f"{name} 未设置环境变量 {', '.join(sorted(missing))}")
                    continue
                try:
                    if field == "headers":
                        _check_url(config["url"])
                        if any("\r" in v or "\n" in v for v in config[field].values()):
                            raise ValueError
                    else:
                        _label(config["command"])
                except ValueError:
                    _report(issues, f"{name} 展开后的命令、地址或请求头无效")
                    continue
                result[name] = config
            return result

    def hidden_skills(self, provider: str) -> list[str]:
        _provider(provider)
        with _LOCK:
            return self._load()["hiddenSkills"].get(provider, [])

    def set_skill_hidden(self, provider: str, name: str, hidden: bool):
        _provider(provider)
        _label(name)
        if not isinstance(hidden, bool):
            raise ValueError("hidden 应为布尔值")
        with _LOCK:
            doc = self._load()
            names = set(doc["hiddenSkills"].get(provider, []))
            if hidden:
                names.add(name)
            else:
                names.discard(name)
            doc["hiddenSkills"][provider] = sorted(names)
            _replace(self.path, _encode(doc))

    def hidden_servers(self, provider: str) -> list[str]:
        """各家自己配置里的 MCP 服务，在同桥的会话里不用的那些（工具本身照常能用）。"""
        _provider(provider)
        with _LOCK:
            return self._load()["hiddenServers"].get(provider, [])

    def set_server_hidden(self, provider: str, name: str, hidden: bool):
        _provider(provider)
        _name(name)
        if not isinstance(hidden, bool):
            raise ValueError("hidden 应为布尔值")
        if provider == "antigravity":
            raise ValueError("Antigravity 不能按会话关掉 MCP 服务，要在它自己的 mcp_config.json 里删")
        if provider == "dsh":
            raise ValueError("DeepSeek Harness 不能按会话关掉 MCP 服务，要在它自己的配置里删")
        with _LOCK:
            doc = self._load()
            names = set(doc["hiddenServers"].get(provider, []))
            if hidden:
                names.add(name)
            else:
                names.discard(name)
            doc["hiddenServers"][provider] = sorted(names)
            _replace(self.path, _encode(doc))

    def discover_servers(self, *, issues=None) -> list[dict]:
        """合并相同的公开配置。Claude 项目路径只作标签。"""
        found = {}
        for provider, relative in _CONFIGS:
            path = self.home / relative
            try:
                _local(path)
                text = _read(path).decode("utf-8-sig")
                doc = _mapping(tomllib.loads(text) if provider == "codex" else json.loads(text))
            except FileNotFoundError:
                continue
            except (ValueError, OSError, RecursionError, OverflowError) as exc:
                _report(issues, f"{relative} {_reason(exc)}")
                continue
            key = "mcp_servers" if provider == "codex" else "mcpServers"
            groups = [(None, doc)]
            if relative == ".claude.json":
                projects = doc.get("projects", {})
                if isinstance(projects, dict):
                    groups.extend(projects.items())
                else:
                    _report(issues, f"{relative} projects 格式错误")
            for project, group in groups:
                if not isinstance(group, dict) or not isinstance(group.get(key, {}), dict):
                    _report(issues, f"{relative} 项目或服务表格式错误")
                    continue
                for name, entry in group.get(key, {}).items():
                    try:
                        _label(name)
                        if project is not None:
                            _label(project)
                        config = _discover_config(provider, _mapping(entry))
                    except (ValueError, TypeError, OverflowError):
                        _report(issues, f"{relative} 有无效或不支持的服务定义")
                        continue
                    signature = (name, json.dumps(config, sort_keys=True))
                    row = found.setdefault(signature, {"name": name, "config": config, "sources": []})
                    row["sources"].append({"provider": provider, "file": relative, "project": project})
        return list(found.values())

    def import_server(self, row: dict, *, name: str | None = None):
        """补填秘密走 update_server。"""
        config = _normalize(row["config"], stored=True)
        self.add_server(row["name"] if name is None else name, config)

    def list_skills(self, project: Path | None = None, *, issues=None) -> list[dict]:
        """按工具和技能名去重。未指定项目时只看用户目录。"""
        with _LOCK:
            hidden = self._load()["hiddenSkills"]
        rows = {}
        for provider, scope, root in _skill_roots(self.home, project):
            try:
                _local(root, directory=True)
                with os.scandir(root) as children:
                    for index, child in enumerate(children):
                        if index >= 4096:
                            _report(issues, f"{root} 条目过多，已停止扫描该目录")
                            break
                        path = root / child.name / "SKILL.md"
                        try:
                            _local(path)
                            name, desc = _skill_meta(path)
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                        except (ValueError, OSError, RecursionError) as exc:
                            _report(issues, f"{path} {_reason(exc)}")
                            continue
                        rows.setdefault((provider, name), {
                            "provider": provider, "scope": scope, "name": name,
                            "description": desc, "path": str(path),
                            "hidden": name in hidden.get(provider, []),
                        })
            except FileNotFoundError:
                continue
            except (ValueError, OSError) as exc:
                _report(issues, f"{root} {_reason(exc)}")
        return [rows[key] for key in sorted(rows)]


_CONFIGS = (
    ("claude", ".claude.json"),
    ("claude", ".claude/settings.json"),
    ("codex", ".codex/config.toml"),
    ("antigravity", ".gemini/config/mcp_config.json"),
    ("antigravity", ".gemini/antigravity-cli/mcp_config.json"),
    ("antigravity", ".gemini/antigravity-cli/config/mcp_config.json"),
    ("antigravity", ".gemini/antigravity/mcp_config.json"),
)


class _Skip(ValueError):
    pass


def _reason(exc):
    # 解析器异常可能带原文，不拼进诊断。
    if isinstance(exc, _Skip):
        return str(exc)
    if isinstance(exc, OSError):
        return "无法读取"
    return "格式错误或编码无效"


def _local(path, *, directory=False):
    """不跟随配置或技能目录中的重解析点。"""
    path = path.absolute()
    if path.drive.startswith("\\\\"):
        raise _Skip("跳过网络路径")
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise _Skip("跳过链接或重解析点")
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise _Skip("文件类型不符")


def _discover_config(provider, entry):
    codex = provider == "codex"
    if any(not isinstance(entry.get(k, False), bool) for k in ("enabled", "disabled")):
        raise ValueError
    config = {"enabled": entry.get("enabled", True) and not entry.get("disabled", False)}
    stdio = "command" in entry
    if stdio:
        command = _label(entry["command"])
        # command 应是可执行文件名或路径，拒绝整行 shell 命令和带默认值的引用。
        if (":-" in command or "=" in command or re.search(r"\s[-/]", command)
                or (" " in command and not command.lower().endswith((".exe", ".cmd", ".bat", ".com")))):
            raise ValueError
        args = entry.get("args", [])
        if not isinstance(args, list) or any(k in entry for k in ("url", "httpUrl", "serverUrl")):
            raise ValueError
        # 参数也可能是裸密钥。只带过引用和无值的开关，其他位置留给用户补填。
        config["command"] = command
        config["args"] = []
        for arg in args:
            flag, sep, value = _text(arg).partition("=")
            switch = re.fullmatch(r"--?[A-Za-z][\w-]*", flag)
            safe = _PUBLIC.fullmatch(arg) or (switch and (not sep or _PUBLIC.fullmatch(value)))
            config["args"].append(arg if safe else None)
        field = source = "env"
    else:
        url = _text(next((entry[k] for k in ("url", "serverUrl", "httpUrl") if k in entry), None))
        if (entry.get("type") == "sse" or "?" in url or "#" in url or ":-" in url
                or re.search(r"/(?:token|secret|api[-_]?key|auth)/", url, re.I)):
            raise ValueError
        config["url"] = url
        field = "headers"
        source = "http_headers" if codex else field
    values = {}
    for key, value in _mapping(entry.get(source, {})).items():
        values[key] = value if _PUBLIC.fullmatch(_text(value)) and ":-" not in value else None
    if codex:
        seen = {key.lower() for key in values}

        def passed(key, var, bearer=False):
            if not re.fullmatch(_VAR, _text(var)):
                raise ValueError
            if key.lower() not in seen:
                values[key] = ("Bearer ${" + var + "}") if bearer else ("${" + var + ":-}")
                seen.add(key.lower())

        if stdio:
            names = entry.get("env_vars", [])
            if not isinstance(names, list):
                raise ValueError
            for var in names:
                passed(var, var)
        else:
            if "bearer_token_env_var" in entry:
                passed("Authorization", entry["bearer_token_env_var"], True)
            for key, var in _mapping(entry.get("env_http_headers", {})).items():
                passed(key, var)
    config[field] = values
    return _normalize(config, stored=True)


def _skill_roots(home, project):
    yield "claude", "user", home / ".claude/skills"
    yield "antigravity", "user", home / ".gemini/config/skills"
    if project is not None:
        project = Path(project)
        yield "claude", "project", project / ".claude/skills"
        yield "codex", "project", project / ".agents/skills"
        yield "codex", "project", project / ".codex/skills"
        yield "antigravity", "project", project / ".gemini/skills"
    yield "codex", "user", home / ".agents/skills"
    yield "codex", "user", home / ".codex/skills"
    yield "codex", "user", home / ".codex/skills/.system"
    yield "antigravity", "user", home / ".gemini/antigravity-cli/skills"
    if project is not None:
        yield "antigravity", "project", project / ".agents/skills"
        yield "antigravity", "project", project / ".agent/skills"


def _skill_meta(path):
    """只读开头 64 KiB。识别常见标量和缩进块，不加载 YAML 标签或技能正文。"""
    with path.open("rb") as stream:
        raw = stream.read(65536)
    match = re.match(rb"(?:\xef\xbb\xbf)?---[ \t]*\r?\n(.*?)^---[ \t]*\r?(?:\n|\Z)", raw, re.M | re.S)
    if not match:
        raise _Skip("技能头缺失、未闭合或过大")
    lines = match[1].decode("utf-8").splitlines()
    fields = {}
    for i, line in enumerate(lines):
        key, sep, value = line.partition(":")
        if key not in ("name", "description") or not sep:
            continue
        value = value.strip()
        if value in ("|", "|-", "|+", ">", ">-", ">+", ""):
            block = []
            for j in range(i + 1, len(lines)):
                part = lines[j]
                if part and not part[0].isspace():
                    break
                block.append(part.strip())
            value = ("\n" if value.startswith("|") else " ").join(block)
        elif value.startswith('"'):
            value = _text(json.loads(value))
        elif value.startswith("'"):
            if len(value) < 2 or not value.endswith("'"):
                raise ValueError
            value = value[1:-1].replace("''", "'")
        else:
            value = value.partition(" #")[0]
        fields[key] = value.strip()
    if not fields:
        raise ValueError
    return _label(fields.get("name", path.parent.name)), fields.get("description", "")
