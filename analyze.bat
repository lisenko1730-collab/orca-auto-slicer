@echo off
chcp 65001 >nul
cd /d "%~dp0"
python "C:\Users\юрий\3d_helper.py" %1
echo.
echo.
echo Нажмите любую клавишу для выхода...
pause >nul