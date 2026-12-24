"""对话里指向本机文件的链接：解析路径、判断能做什么，并执行「显示 / 打开」。

只认本机盘符路径（以及相对对话项目目录的路径）。网络路径（\\\\server\\share、//server）一律不认：
Windows 访问这类路径会自动拿当前账号去登录对方，链接就能把登录凭据送给别人的机器。
能直接打开的只有文档、图片、音视频、文本这些；程序、脚本、快捷方式只给「在资源管理器中显示」。
远程桌面文件（.rdp）先把要连哪台机器、会共享什么摆出来，用户确认后才打开。
"""
import os
import re
import subprocess
import urllib.parse
from pathlib import Path

# 用默认程序打开不会执行代码的类型。带宏的 Office（.docm 等）不在里面。
# 网页（.html / .htm / .svg）2026-12-23 按用户要求放进来：用浏览器打开，里面的脚本只在浏览器里跑。
# 代码和脚本（.py / .js / .ps1 / .bat …）仍不在：Windows 上「默认程序」常常就是直接运行。
OPENABLE = {
    ".html", ".htm", ".svg",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf",
    ".txt", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml", ".toml", ".ini",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".ico", ".heic",
    ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv",
    ".zip", ".7z", ".rar",
}
_LINE = re.compile(r"(?:#L(\d+)(?:-L?\d+)?|:(\d+)(?::\d+)?)$")
_RDP_DEFAULTS = {"redirectclipboard": "1", "redirectprinters": "1", "redirectsmartcards": "1"}
_RDP_SHARES = (
    ("redirectclipboard", "剪贴板"), ("redirectprinters", "打印机"), ("redirectsmartcards", "智能卡"),
    ("redirectcomports", "串口"), ("audiocapturemode", "麦克风"),
)


class LinkError(ValueError):
    pass


def _unc(s: str) -> bool:
    return s.startswith("\\\\") or s.startswith("//")


def parse(raw: str, cwd: str) -> tuple[Path, int | None]:
    """把链接目标变成本机绝对路径和可选的行号。认不出、或是网络路径时报 LinkError。"""
    s = (raw or "").strip()
    if s.startswith("<") and s.endswith(">"):
        s = s[1:-1].strip()
    low = s.lower()
    if low.startswith("file:"):
        s = urllib.parse.unquote(s[5:])
        if s.startswith("///"):
            s = s[3:]
        elif s.startswith("//"):
            raise LinkError("这是网络上别的电脑的路径，不从对话里打开")
    else:
        s = urllib.parse.unquote(s)
    if not s or any(ord(c) < 32 for c in s):
        raise LinkError("认不出这个路径")
    if _unc(s):
        raise LinkError("这是网络上别的电脑的路径，不从对话里打开")
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+:", s) and not re.match(r"^[a-zA-Z]:", s):
        raise LinkError("这不是本机文件的链接")
    line = None
    m = _LINE.search(s)
    if m and not re.fullmatch(r"[a-zA-Z]:", s[:m.start()]):
        line = int(m.group(1) or m.group(2))
        s = s[:m.start()]
    s = s.replace("/", "\\")
    if ":" in (s[2:] if re.match(r"^[a-zA-Z]:", s) else s):
        # 「a.exe:x.pdf」这种是文件的附加数据流，扩展名会骗人
        raise LinkError("路径里有不该有的冒号")
    if re.match(r"^[a-zA-Z]:\\", s):
        p = Path(s)
    elif re.match(r"^[a-zA-Z]:", s) or s.startswith("\\"):
        raise LinkError("路径不完整，缺少盘符")
    else:
        if not cwd:
            raise LinkError("这个对话没有项目目录，相对路径找不到位置")
        p = Path(cwd) / s
    p = Path(os.path.normpath(p))
    if _unc(str(p)):
        raise LinkError("这是网络上别的电脑的路径，不从对话里打开")
    return p, line


def _real(p: Path) -> Path:
    """跟着链接 / 挂载点走到真实位置；落到网络路径上同样不认。"""
    try:
        r = p.resolve()
    except OSError:
        r = p
    s = str(r)
    if s.startswith("\\\\?\\UNC\\") or (_unc(s) and not s.startswith("\\\\?\\")):
        raise LinkError("这个路径实际指向网络上别的电脑，不从对话里打开")
    return r


def _rdp_details(p: Path) -> dict:
    try:
        raw = p.read_bytes()[:65536]
    except OSError:
        return {}
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", "replace")
    fields = {}
    for row in text.splitlines():
        parts = row.strip().split(":", 2)
        if len(parts) == 3:
            fields[parts[0].strip().lower()] = parts[2].strip()
    # 文件里没写的项按远程桌面客户端的默认值算：剪贴板、打印机、智能卡默认共享（微软「Supported RDP properties」）
    values = {**_RDP_DEFAULTS, **fields}
    shares = [name for key, name in _RDP_SHARES if values.get(key) not in (None, "", "0")]
    drives = fields.get("drivestoredirect", "")
    if drives or fields.get("redirectdrives") not in (None, "", "0"):
        shares.append("本机磁盘（" + (drives or "全部") + "）")
    if fields.get("devicestoredirect"):
        shares.append("本机设备")
    return {"address": fields.get("full address", ""), "gateway": fields.get("gatewayhostname", ""),
            "username": fields.get("username", ""), "shares": shares}


def info(raw: str, cwd: str) -> dict:
    p, line = parse(raw, cwd)
    real = _real(p)
    exists = real.exists()
    is_dir = exists and real.is_dir()
    ext = real.suffix.lower()
    inside, rel = False, ""
    if cwd:
        try:
            root = Path(cwd).resolve()
            if real.is_relative_to(root) and real != root:
                parts = real.relative_to(root).parts
                if not any(x.lower() == ".git" for x in parts):
                    inside, rel = True, "/".join(parts)
        except (OSError, ValueError):
            pass
    if is_dir:
        kind = "dir"
    elif ext == ".rdp":
        kind = "rdp"
    elif ext in OPENABLE:
        kind = "open"
    else:
        kind = "other"
    out = {"path": str(real), "name": real.name, "exists": exists, "is_dir": is_dir, "kind": kind,
           "inside": inside, "rel": rel, "line": line, "parent_exists": real.parent.is_dir()}
    if kind == "rdp" and exists:
        out["rdp"] = _rdp_details(real)
    return out


def downloadable(raw: str, cwd: str) -> dict:
    """手机上点了对话里的文件链接：把这个文件发到手机。只读，不在电脑上打开、不执行任何东西。"""
    d = info(raw, cwd)
    if not d["exists"]:
        raise LinkError("这个文件现在不在了")
    if d["is_dir"]:
        raise LinkError("这是电脑上的一个文件夹，手机上打不开；要里面哪个文件，让它把那个文件的完整路径写出来")
    return d


def reveal(raw: str, cwd: str) -> dict:
    d = info(raw, cwd)
    if d["exists"] and not d["is_dir"]:
        subprocess.Popen(["explorer.exe", "/select," + d["path"]])
    elif d["is_dir"]:
        subprocess.Popen(["explorer.exe", d["path"]])
    elif d["parent_exists"]:
        subprocess.Popen(["explorer.exe", str(Path(d["path"]).parent)])
    else:
        raise LinkError("这个文件和它所在的文件夹都不在了")
    return d


def open_file(raw: str, cwd: str) -> dict:
    d = info(raw, cwd)
    if not d["exists"]:
        raise LinkError("这个文件现在不在了")
    if d["kind"] == "dir":
        subprocess.Popen(["explorer.exe", d["path"]])
    elif d["kind"] in ("open", "rdp"):
        os.startfile(d["path"])  # noqa: S606 —— 只到这里的类型已按上面的白名单筛过
    else:
        raise LinkError("这类文件可能是程序或脚本，不从对话里直接打开，可以在资源管理器里看")
    return d
