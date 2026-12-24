"""SyncBridge 启动入口。

    python syncbridge.py              启动并打开界面
    python syncbridge.py --no-browser 只在后台运行（开机自启用）

测试专用（在一台电脑上模拟另一台，不碰真实数据）：
    --home 假主目录  --state 假数据目录  --port 端口
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import threading
import urllib.request
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sb.core import App  # noqa: E402
from sb.fetch import ensure_engine  # noqa: E402
from sb.paths import Env  # noqa: E402
from sb.server import make_server  # noqa: E402


def already_running(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            return b"syncbridge" in r.read()
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="同桥（SyncBridge）：双机同步与对话台")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--bridge-now", action="store_true", help="立即串联本机三种 AI 工具的会话并退出")
    ap.add_argument("--home")
    ap.add_argument("--state")
    a = ap.parse_args()
    out = sys.stdout if sys.stdout else None  # 后台方式启动时没有控制台

    def say(*x):
        if out:
            print(*x, flush=True)

    if a.bridge_now:
        env = Env(home=a.home, state=a.state or (Path(a.home) / ".syncbridge" if a.home else None))
        result = App(env, auto_software=False).xagent_sync_now(force=True)
        for project in result["projects"]:
            n = project["counts"]
            say(f"{project['cwd']}  Claude {n['claude']} 条 · Codex {n['codex']} 条 · Antigravity {n['antigravity']} 条")
        say(f"已串联 {result['session_count']} 个会话，新增 {result['created']} 条，更新 {result['updated']} 条")
        for message in result["errors"]:
            say(message)
        return int(bool(result["errors"]))

    url = f"http://127.0.0.1:{a.port}/"
    # 桌面端已探测过端口。直接绑定，避免二次探测跟随重定向或误认其他进程。
    desktop = os.environ.pop("SB_DESKTOP_CHILD", "") == "1"
    if not desktop and already_running(a.port):
        say("同桥已经在运行，直接打开界面。")
        if not a.no_browser:
            webbrowser.open(url)
        return 0
    if not desktop:
        ensure_engine(say)
    # 指定了假主目录就是测试：不去清点真实电脑上装的软件
    app = App(Env(home=a.home, state=a.state), auto_software=not a.home)
    try:
        srv = make_server(app, a.port)
    except OSError as e:
        say(f"端口 {a.port} 被别的程序占用：{e}\n可以换一个端口：python syncbridge.py --port 8766")
        return 1
    if desktop:
        # 只通过父子进程管道传摘要。启动中退出或父进程意外消失也能正常收尾。
        say("SB_OWNER", hashlib.sha256(srv.token.encode()).hexdigest())

        def watch_parent():
            try:
                os.read(0, 1)
            finally:
                srv.quit_event.set()

        threading.Thread(target=watch_parent, daemon=True).start()
    say("正在启动同步引擎…")
    app.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    srv.mobile.start()
    say(f"同桥已启动：{url}\n关掉这个窗口或在界面里点「退出」即可停止。")
    if not a.no_browser:
        webbrowser.open(url)
    try:
        while not srv.quit_event.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    say("正在停止…")
    srv.shutdown()
    app.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
