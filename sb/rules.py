"""「同步哪些、不同步哪些」的规则。

每个同步项的规则由四段拼成，从上到下先命中的算数：
  1. never          绝不同步（登录凭据、锁文件……），用户也改不了
  2. user_excludes  用户自己勾掉的
  3. user_includes  用户自己额外勾上的（预设里默认不带的）
  4. base           预设规则

只使用引擎规则语法里最朴素的一小部分，方便本工具自己也能算出
「这个文件会不会被同步」，好在界面上如实显示：
    /a/b     从同步根开始的固定路径（连同它下面的一切）
    name     任意层级里叫这个名字的文件或文件夹（可带 * ?）
    !规则    反过来：命中的要同步
    *        其余所有
"""
from __future__ import annotations

import re
from functools import lru_cache

HEADER = "// 由 SyncBridge 生成，请在工具界面里修改，手改会被覆盖"

# 引擎把这些字符当通配符；名字里带它们的条目不允许单独勾选，免得规则跑偏
SPECIAL = set("*?[]{}|\\")


def is_plain_name(rel: str) -> bool:
    return not (set(rel) & SPECIAL)


def build(never: list[str], user_excludes: list[str], user_includes: list[str], base: list[str]) -> list[str]:
    lines = [HEADER]
    lines += never
    lines += ["/" + r.strip("/") for r in user_excludes]
    lines += ["!/" + r.strip("/") for r in user_includes]
    lines += base
    return lines


@lru_cache(maxsize=4096)
def _compile(pat: str) -> re.Pattern:
    out = []
    i = 0
    while i < len(pat):
        c = pat[i]
        if c == "*":
            if pat[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE)


def _match(pat: str, rel: str) -> bool:
    """rel 用正斜杠分隔。命中某个上级目录，也算命中它下面的一切。"""
    parts = rel.split("/")
    if pat.startswith("/"):
        rx = _compile(pat[1:].rstrip("/"))
        n = pat.strip("/").count("/") + 1
        return len(parts) >= n and bool(rx.match("/".join(parts[:n])))
    rx = _compile(pat.rstrip("/"))
    n = pat.strip("/").count("/") + 1
    for i in range(0, len(parts) - n + 1):
        if rx.match("/".join(parts[i:i + n])):
            return True
    return False


def _strip(line: str) -> tuple[str, bool] | None:
    s = line.strip()
    if not s or s.startswith("//") or s.startswith("#"):
        return None
    neg = False
    while True:
        if s.startswith("(?d)") or s.startswith("(?i)"):
            s = s[4:]
        elif s.startswith("!"):
            neg = True
            s = s[1:]
        else:
            break
    return s, neg


def why(rel: str, never: list[str], user_excludes: list[str], user_includes: list[str], base: list[str]) -> str:
    """返回这一条的去向：
    on-preset  预设就同步    on-user  用户额外勾上的
    off-never  绝不同步      off-user 用户勾掉的      off-preset 预设不带
    """
    rel = rel.strip("/").replace("\\", "/")
    for line in never:
        p = _strip(line)
        if p and _match(p[0], rel):
            return "on-preset" if p[1] else "off-never"
    for r in user_excludes:
        if _match("/" + r.strip("/"), rel):
            return "off-user"
    for r in user_includes:
        if _match("/" + r.strip("/"), rel):
            return "on-user"
    for line in base:
        p = _strip(line)
        if p and _match(p[0], rel):
            return "on-preset" if p[1] else "off-preset"
    return "on-preset"


def synced(rel: str, never, user_excludes, user_includes, base) -> bool:
    return why(rel, never, user_excludes, user_includes, base).startswith("on")
