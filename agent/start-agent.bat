@echo off
rem ControlWall 被控端启动脚本 —— 在被控电脑(2~7号机)上双击运行
chcp 65001 >nul
cd /d "%~dp0"

rem 优先用本目录自带 venv；否则找系统 Python 并自动装依赖（腾讯云镜像）
if exist "%~dp0..\.venv\Scripts\pythonw.exe" (
  set PY=%~dp0..\.venv\Scripts\python.exe
  goto :run
)

where pythonw >nul 2>nul
if errorlevel 1 (
  echo [!] 未找到 Python，请先安装 Python 3.10+ 并勾选 Add to PATH
  pause
  exit /b 1
)
set PY=pythonw
python -c "import PIL, pynput" >nul 2>nul
if errorlevel 1 (
  echo [*] 首次运行，安装依赖 Pillow / pynput ...
  python -m pip install -q -i https://mirrors.cloud.tencent.com/pypi/simple Pillow pynput
)

:run
echo ControlWall 被控端启动中... 本机桌面将作为一路画面加入屏幕墙
"%PY%" "%~dp0agent.py"
pause
