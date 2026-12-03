@echo off
setlocal
cd /d "%~dp0"

echo [1/3] 安装依赖...
python -m pip install -r requirements.txt || goto :err

echo [2/3] 打包 exe...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "CorpCAInstaller" ^
  --add-data "..\linux\corp-ca-setup.sh;." ^
  ca_installer_gui.py || goto :err

echo [3/3] 生成完毕
echo.
echo 输出：%~dp0dist\CorpCAInstaller.exe
echo 用法：把证书（.pem / .crt）放在 exe 同目录，双击 exe 后填写服务器信息即可。
exit /b 0

:err
echo 构建失败，请检查上面的错误信息。
exit /b 1
