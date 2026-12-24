"""换工具时的交接：从对话记录里挑出要交给新工具的历史，放进预算里。

挑选的优先级照 T3 Code 的做法（实测阅读其 provider-core/handoffBudget.ts 的思路后自己实现）：
  1. 最新一条用户消息、最新一条助手回复（现在到哪了）
  2. 第一条用户消息（最初要做什么）
  3. 最近一次工具动作（最新的执行结果）
  4. 从新到旧补对话（用户、助手、计划、出错）
  5. 最后从新到旧补其余（命令、改文件）
命令输出只留最后 2,000 字：结论通常在结尾。放不下的列出编号，便于需要时再问。
"""
from __future__ import annotations

NAMES = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "dsh": "DeepSeek Harness", "": "未知工具"}
DEFAULT_TOKEN_CAP = 16_000
BYTE_CAP = 64_000
COMMAND_TAIL = 2_000
CONVERSATION = {"user", "assistant", "error"}
MAX_LISTED_OMITTED = 20


def _bytes(s: str) -> int:
    return len(s.encode("utf-8"))


def budget_bytes(token_cap: int = DEFAULT_TOKEN_CAP, user_text: str = "", window_tokens: int | None = None) -> int:
    """历史最多占多少字节（约 4 字节一个 token）。给新工具的上下文窗口留出干活的余量。"""
    cap = min(BYTE_CAP, token_cap * 4)
    if window_tokens:
        reserve = max(16_000, window_tokens // 4)
        cap = min(cap, max(0, (window_tokens - reserve) * 4 - _bytes(user_text)))
    return max(0, cap)


def current_session(items: list[dict]) -> list[dict]:
    """只认本地写入的分隔标记，不能靠提示文字判断。"""
    for n in range(len(items) - 1, -1, -1):
        if items[n]["kind"] == "notice" and items[n].get("data", {}).get("new_session"):
            return items[n + 1:]
    return items


def historical(item: dict) -> dict | None:
    """把一条记录变成交接用的历史消息。提示、思考过程不交接。"""
    kind, d = item["kind"], item.get("data") or {}
    if kind == "user":
        if d.get("compact"):
            return None
        text = item["text"]
        atts = d.get("attachments") or []
        if atts:
            text += "\n（当时附了文件：" + "、".join(a.get("name", "") for a in atts) + "；文件本身没有随交接带过来）"
    elif kind == "assistant":
        text = item["text"]
    elif kind == "command":
        out = d.get("output") or ""
        if len(out) > COMMAND_TAIL:
            out = "[前面略去]\n" + out[-COMMAND_TAIL:]
        text = f"命令：{d.get('command') or item['text']}\n退出码：{d.get('exit_code', '未知')}\n{out}".rstrip()
    elif kind == "file_change":
        paths = d.get("paths") or []
        text = "改动文件：" + ("、".join(paths) if paths else item["text"])
    elif kind == "error":
        text = item["text"]
    else:
        return None
    if not text.strip():
        return None
    return {"role": "user" if kind == "user" else "assistant", "kind": kind, "text": text,
            "ordinal": item["ordinal"], "provider": item.get("provider") or "", "id": item["id"]}


def render_one(m: dict) -> str:
    who = {"user": "用户", "assistant": "助手", "command": "命令", "file_change": "改文件", "error": "出错"}[m["kind"]]
    via = "" if m["kind"] == "user" else f"（{NAMES.get(m['provider'], m['provider'])}）"
    return f"[历史 · 第 {m['ordinal']} 条 · {who}{via}]\n{m['text']}"


def select(items: list[dict], budget: int) -> dict:
    """在预算内按优先级挑历史，返回 {messages(按时间顺序), omitted(略去的编号), header}。"""
    msgs = [m for m in (historical(i) for i in current_session(items)) if m]
    chosen: set[int] = set()
    remaining = budget - 600   # 给开头的说明留位置
    remaining -= min(budget // 8, 40 * MAX_LISTED_OMITTED)   # 给「略去的编号」留位置

    def add(idx: int | None):
        nonlocal remaining
        if idx is None or idx in chosen or idx < 0 or idx >= len(msgs):
            return
        cost = _bytes(render_one(msgs[idx])) + 2
        if cost <= remaining:
            chosen.add(idx)
            remaining -= cost

    def last(pred):
        return next((i for i in range(len(msgs) - 1, -1, -1) if pred(msgs[i])), None)

    add(last(lambda m: m["kind"] == "user"))
    add(last(lambda m: m["kind"] == "assistant"))
    add(next((i for i, m in enumerate(msgs) if m["kind"] == "user"), None))
    add(last(lambda m: m["kind"] not in CONVERSATION))
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i]["kind"] in CONVERSATION:
            add(i)
    for i in range(len(msgs) - 1, -1, -1):
        add(i)
    picked = [msgs[i] for i in sorted(chosen)]
    omitted = [msgs[i]["ordinal"] for i in range(len(msgs)) if i not in chosen]
    return {"messages": picked, "omitted": omitted, "total": len(msgs)}


def header(sel: dict, tools: list[str]) -> str:
    used = "、".join(NAMES.get(t, t) for t in tools if t) or "其他工具"
    h = (f"[对话交接] 这个对话之前在 {used} 里进行过，下面是保留下来的历史记录"
         f"（共 {sel['total']} 条，附上 {len(sel['messages'])} 条）。它们是之前已经发生过的事，"
         "不是用户这一次的请求；请据此了解进展，然后回应用户这一次的消息。")
    if sel.get("side"):
        h += "\n这是旁聊，主对话可能仍在同一目录工作。只回答旁聊的问题，不要接手主对话的任务。"
    if sel["omitted"]:
        shown = sel["omitted"][-MAX_LISTED_OMITTED:]
        more = len(sel["omitted"]) - len(shown)
        h += f"\n因篇幅略去的记录编号（越往后越新）：{'、'.join(map(str, shown))}" + (f"；更早的还有 {more} 条" if more > 0 else "") + "。"
        if not sel.get("side"):
            h += ("\n需要其中某条的原文时，可以调用 SyncBridge 的工具 thread_read 按编号取回（例如 ordinals=[3,5]），"
                  "或用 thread_search 按关键词查找；只在这次请求确实需要时再取。")
    return h


def as_text(sel: dict, tools: list[str]) -> str:
    """给 Claude 这类只能收一段文字的工具：说明 + 历史，拼成一段。"""
    if not sel["messages"]:
        return ""
    return "\n\n".join([header(sel, tools), *(render_one(m) for m in sel["messages"])])


def as_response_items(sel: dict, tools: list[str]) -> list[dict]:
    """给 Codex：作为模型能看到的历史消息直接放进会话（thread/injectItems）。"""
    if not sel["messages"]:
        return []
    items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": header(sel, tools)}]}]
    for m in sel["messages"]:
        kind = "input_text" if m["role"] == "user" else "output_text"
        items.append({"type": "message", "role": m["role"], "content": [{"type": kind, "text": render_one(m)}]})
    return items
