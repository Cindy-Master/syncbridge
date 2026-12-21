"""各个软件的预设：它的数据放在哪、哪些该同步、哪些绝不能同步。

原则：
  - 登录凭据、机器编号、锁文件、缓存、日志 —— 绝不同步，两台各用各的；
  - 正被软件占用的数据库文件 —— 不当普通文件传，由 dbsync 模块导出快照再合并；
  - 其余（规则、技能、记忆、会话记录）—— 同步。
应用类预设用「白名单」：只列出要同步的，其余一律不传。软件以后新增的未知文件默认不会被传走。
"""
from __future__ import annotations

# 普通项目文件夹默认不传的东西：都是能在另一台重新生成的、又大又碎的内容
PROJECT_BASE = [
    "(?d)node_modules",
    "(?d).venv",
    "(?d)venv",
    "(?d)__pycache__",
    "(?d).pytest_cache",
    "(?d).mypy_cache",
    "(?d).ruff_cache",
    "(?d).next",
    "(?d).turbo",
    "(?d)*.pyc",
    "(?d)Thumbs.db",
    "(?d)~$*",
]

# 任何同步项里都不传的：本工具的占位标记、引擎自己的临时文件
COMMON_NEVER = [
    "(?d)desktop.ini",
    "(?d)*.sync-conflict-*.tmp",
]

PRESETS: list[dict] = [
    {
        "id": "app-claude",
        "label": "Claude Code 的上下文",
        "kind": "app",
        "app": "claude",
        "path": "{HOME}\\.claude",
        "desc": "全局规则、技能、插件、各项目的记忆和会话记录",
        "never": [
            "/.credentials.json", "/settings.local.json", "*.lock", "/daemon*",
            "/cache", "/debug", "/telemetry", "/statsig", "/ide", "/sessions",
            "/session-env", "/shell-snapshots", "/paste-cache", "/.last-*",
        ],
        "base": [
            "!/CLAUDE.md", "!/settings.json", "!/keybindings.json",
            "!/skills", "!/agents", "!/commands", "!/output-styles", "!/plugins",
            "!/projects", "!/plans", "!/file-history",
            "*",
        ],
        "never_note": "登录凭据、本机专属设置、后台进程状态、缓存",
    },
    {
        "id": "app-codex",
        "label": "Codex 的上下文",
        "kind": "app",
        "app": "codex",
        "path": "{HOME}\\.codex",
        "desc": "会话记录、技能、生成的图片；会话列表、会话内容、项目列表由数据库合并带过去，配置按项补齐",
        "never": [
            "/auth.json*", "/auth.lock", "*.lock", "/cap_sid", "/installation_id",
            "/.sandbox*", "/.tmp", "/tmp", "/cache", "/models_cache*",
            "*.sqlite", "*.sqlite-wal", "*.sqlite-shm", "/sqlite",
            "*.guard", "/thread-writer-locks", "/project-metadata-locks",
            "/chrome-native-hosts*", "/browser", "/computer-use", "/node_repl",
            "/.codex-global-state*", "/..codex-global-state*",
            "/config.toml*",
        ],
        "base": [
            "!/sessions", "!/archived_sessions", "!/skills", "!/AGENTS.md", "!/prompts",
            "!/rules", "!/memories", "!/attachments", "!/generated_images", "!/visualizations",
            "*",
        ],
        "never_note": "登录凭据、机器编号、沙箱密钥、缓存、正在使用的数据库文件（改为合并）、config.toml（含本机安装路径，改为按项补齐）",
    },
    {
        "id": "app-agy",
        "label": "Antigravity 的上下文",
        "kind": "app",
        "app": "antigravity",
        "path": "{HOME}\\.gemini\\antigravity",
        "desc": "每个对话的产出物和批注；对话本身由数据库合并带过去",
        "never": [
            "/installation_id", "/antigravity_state.pbtxt", "/agyhub_summaries_proto.pb",
            "/conversations", "/conversation_summaries.db*", "*.db-wal", "*.db-shm",
            "/daemon", "/presence", "/crashes", "/cache", "/bin", "/lib", "/builtin",
            "/sidecar_data", "/plugin_data",
        ],
        "base": [
            "!/brain", "!/annotations", "!/chapter_titles", "!/mcp",
            "*",
        ],
        "never_note": "机器编号、后台进程状态、缓存、正在使用的对话数据库（改为合并）",
    },
    {
        "id": "app-agy-config",
        "label": "Antigravity 的技能和插件",
        "kind": "app",
        "app": "antigravity",
        "path": "{HOME}\\.gemini\\config",
        "desc": "全局规则、技能、插件",
        "never": ["*.lock"],
        "base": [],
        "never_note": "锁文件",
    },
    {
        "id": "app-ssh",
        "label": "SSH 凭证",
        "kind": "secret",
        "app": "ssh",
        "path": "{HOME}\\.ssh",
        "desc": "私钥、公钥、主机配置。传输全程加密，中转服务器看不到内容；但两台电脑都会存有私钥",
        "never": ["/known_hosts.old", "*.tmp"],
        "base": [],
        "never_note": "旧的主机记录备份",
    },
]

PRESET_BY_ID = {p["id"]: p for p in PRESETS}

# 判断软件是否开着用的进程名（小写、不带 .exe）
APP_PROCESSES = {
    "codex": ["codex", "codex-code-mode-host", "codex-windows-sandbox-service"],
    "antigravity": ["antigravity"],
    "claude": ["claude"],
}
