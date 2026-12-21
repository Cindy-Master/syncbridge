@echo off
rem 双击启动 SyncBridge：打开浏览器里的界面。关掉这个窗口会停止同步；
rem 想让它开机后在后台常驻，到界面「选项」里打开「开机自动启动」。
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo 没有找到 Python。请先安装 Python 3.11 或更新版本：https://www.python.org/downloads/
  echo 安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo 需要 Python 3.11 或更新版本，当前版本太旧。
  python --version
  pause
  exit /b 1
)
python syncbridge.py %*
if errorlevel 1 pause
