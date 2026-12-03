@echo off
rem 打包 ServerProxyTool.exe（需先 pip install pyinstaller paramiko pystray pillow）
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name ServerProxyTool proxy_tool_gui.py
echo.
echo 产物：%~dp0dist\ServerProxyTool.exe
pause
