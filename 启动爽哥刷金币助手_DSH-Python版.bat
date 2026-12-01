@echo off
title Shuage Coin Helper V2 - DSH Python Launcher
cd /d "%~dp0"

rem 使用 DSH 自带的 Python 3.12.14（已安装 opencv / numpy / Pillow / sounddevice / pywin32 / vosk）
set "PYW=C:\Users\Administrator\.dsh\dsh-runtimes\dsh-next-primary-runtime\dependencies\python\pythonw.exe"
if not exist "%PYW%" set "PYW=C:\Users\Administrator\.dsh\dsh-runtimes\dsh-next-primary-runtime\dependencies\python\python.exe"

if not exist "%PYW%" (
    echo [ERROR] DSH Python not found:
    echo   %PYW%
    pause
    exit /b 1
)

rem 主入口文件名是中文，用通配符查找以避免批处理代码页问题
set "APP="
for %%F in ("%~dp0*.py") do set "APP=%%~fF"

if not defined APP (
    echo [ERROR] main .py entry not found.
    pause
    exit /b 1
)

start "" "%PYW%" "%APP%"
