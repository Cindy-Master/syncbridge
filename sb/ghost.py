"""「未拉取」占位文件夹：对面电脑有、本机还没拉下来的文件夹，
在它将来会落下的位置放一个空壳，图标是半透明的虚化文件夹。

做法是 Windows 自带的「文件夹自定义图标」机制（文件夹里放一个隐藏的 desktop.ini），
不装驱动、不改系统设置。空壳里除了这个标记文件什么都没有。

安全底线：删除占位时只删「里面只有标记文件」的空壳，
只要用户往里放过任何东西，就绝不删除。
"""
from __future__ import annotations

import ctypes
import os
import struct
import zlib
from pathlib import Path

MARK_SECTION = "[SyncBridge]"
INI = "desktop.ini"

FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_NORMAL = 0x80


# ---------- 图标 ----------
def _pixel(x: float, y: float) -> tuple[int, int, int, int]:
    """在 0~1 的方格里描述一个虚化文件夹：半透明底、斜纹虚线边、中间一个向下的箭头。"""
    def rrect(x0, y0, x1, y1, r):
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 - r  # <0 在里面

    d_tab = rrect(0.07, 0.17, 0.43, 0.36, 0.04)
    d_body = rrect(0.07, 0.27, 0.93, 0.84, 0.05)
    d = min(d_tab, d_body)
    if d > 0:
        return (0, 0, 0, 0)
    # 箭头
    in_bar = 0.465 <= x <= 0.535 and 0.40 <= y <= 0.60
    t = (y - 0.57) / 0.15
    in_head = 0 <= t <= 1 and abs(x - 0.5) <= 0.12 * (1 - t)
    if in_bar or in_head:
        return (84, 104, 148, 235)
    if d > -0.028:  # 边
        if int((x + y) * 15) % 2 == 0:
            return (104, 124, 164, 225)
        return (150, 168, 200, 60)
    return (160, 178, 208, 78)


def _render(size: int) -> list[list[tuple[int, int, int, int]]]:
    ss = 3 if size >= 64 else 4
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            r = g = b = a = 0.0
            for sy in range(ss):
                for sx in range(ss):
                    cr, cg, cb, ca = _pixel((px + (sx + 0.5) / ss) / size, (py + (sy + 0.5) / ss) / size)
                    r += cr * ca; g += cg * ca; b += cb * ca; a += ca
            n = ss * ss
            if a == 0:
                row.append((0, 0, 0, 0))
            else:
                row.append((round(r / a), round(g / a), round(b / a), round(a / n)))
        rows.append(row)
    return rows


def _png(rows) -> bytes:
    h, w = len(rows), len(rows[0])
    raw = b"".join(b"\x00" + bytes(c for px in row for c in px) for row in rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _dib(rows) -> bytes:
    """图标文件里小尺寸用的老式位图格式（从下往上、蓝绿红透明）。"""
    h, w = len(rows), len(rows[0])
    head = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    xor = b"".join(bytes(v for (r, g, b, a) in row for v in (b, g, r, a)) for row in reversed(rows))
    stride = ((w + 31) // 32) * 4
    and_mask = b"\x00" * (stride * h)
    return head + xor + and_mask


def build_ico() -> tuple[bytes, bytes]:
    """返回 (ico 文件内容, 256 像素的 png 预览)。"""
    images = []
    preview = b""
    for size in (16, 24, 32, 48, 256):
        rows = _render(size)
        if size == 256:
            preview = _png(rows)
            images.append((size, preview))
        else:
            images.append((size, _dib(rows)))
    out = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for size, data in images:
        out += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    for _, data in images:
        out += data
    return out, preview


def ensure_icon(state_dir: Path) -> Path:
    ico = Path(state_dir) / "ghost-folder.ico"
    if not ico.exists() or ico.stat().st_size < 1000:
        data, preview = build_ico()
        ico.write_bytes(data)
        (Path(state_dir) / "ghost-folder.png").write_bytes(preview)
    return ico


# ---------- 占位文件夹 ----------
def _set_attr(path: Path, attr: int) -> None:
    if os.name == "nt":
        ctypes.windll.kernel32.SetFileAttributesW(str(path), attr)


def _get_attr(path: Path) -> int:
    if os.name != "nt":
        return 0
    v = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    return 0 if v == 0xFFFFFFFF else v


def refresh_shell(path: Path) -> None:
    """告诉资源管理器「这个文件夹变了」，图标才会马上换。"""
    if os.name != "nt":
        return
    try:
        sh = ctypes.windll.shell32
        sh.SHChangeNotify(0x00002000, 0x0005, ctypes.c_wchar_p(str(path)), None)      # 这一项变了
        sh.SHChangeNotify(0x00001000, 0x0005, ctypes.c_wchar_p(str(path.parent)), None)  # 上一级目录变了
    except Exception:
        pass


def _read_ini(path: Path) -> str:
    p = path / INI
    try:
        raw = p.read_bytes()
    except OSError:
        return ""
    for enc in ("utf-16", "utf-8", "mbcs"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return ""


def is_ghost(path: Path) -> bool:
    """是不是本工具放的占位（有我们的标记）。"""
    path = Path(path)
    return path.is_dir() and MARK_SECTION in _read_ini(path)


def is_pristine(path: Path) -> bool:
    """占位里是否仍然只有标记文件——用户没往里放过任何东西。"""
    path = Path(path)
    if not is_ghost(path):
        return False
    try:
        names = [e.name.lower() for e in os.scandir(path)]
    except OSError:
        return False
    return names == [INI]


def make(path: Path, item_id: str, label: str, icon: Path) -> list[str] | None:
    """在 path 放一个占位。path 已经存在（哪怕是空的）就不动它，返回 None。
    成功时返回为此新建的上级目录清单（之后撤掉占位时一并清理空的上级）。"""
    path = Path(path)
    if path.exists():
        return None
    created_parents: list[str] = []
    p = path.parent
    missing = []
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            return None  # 盘符都不存在，放不了
        p = p.parent
    for d in reversed(missing):
        d.mkdir()
        created_parents.append(str(d))
    path.mkdir()
    tip = f"对面电脑上有「{label}」，本机还没拉取。在同桥里打开它的开关即可拉取。"
    ini = (
        "[.ShellClassInfo]\r\n"
        f"IconResource={icon},0\r\n"
        f"InfoTip={tip}\r\n"
        "ConfirmFileOp=0\r\n"
        f"{MARK_SECTION}\r\n"
        "placeholder=1\r\n"
        f"item={item_id}\r\n"
    )
    (path / INI).write_bytes(b"\xff\xfe" + ini.encode("utf-16-le"))
    _set_attr(path / INI, FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM)
    _set_attr(path, FILE_ATTRIBUTE_READONLY)  # 文件夹带这个属性，系统才会去读里面的图标设置
    refresh_shell(path)
    return created_parents


def clear_marker(path: Path) -> None:
    """把占位变回普通文件夹（开始同步之前调用）。里面的东西一概不动。"""
    path = Path(path)
    if not is_ghost(path):
        return
    ini = path / INI
    _set_attr(ini, FILE_ATTRIBUTE_NORMAL)
    try:
        ini.unlink()
    except OSError:
        pass
    _set_attr(path, _get_attr(path) & ~FILE_ATTRIBUTE_READONLY or FILE_ATTRIBUTE_NORMAL)
    refresh_shell(path)


def remove(path: Path, created_parents: list[str] | None = None) -> bool:
    """撤掉占位。只有「仍是纯空壳」才删；用户放过东西的，只摘掉标记、保留文件夹。"""
    path = Path(path)
    if not is_ghost(path):
        return False
    if not is_pristine(path):
        clear_marker(path)
        return False
    ini = path / INI
    _set_attr(ini, FILE_ATTRIBUTE_NORMAL)
    ini.unlink()
    _set_attr(path, FILE_ATTRIBUTE_NORMAL)
    os.rmdir(path)  # 只删空目录；非空会报错而不是连带删除
    for d in reversed(created_parents or []):
        try:
            os.rmdir(d)
        except OSError:
            break
    refresh_shell(path)
    return True
