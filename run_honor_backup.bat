@echo off
chcp 65001 >nul
title BG3 HonorLow Backup Watcher

net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    exit /b
)

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0honor_backup.py" %*
    goto :done
)

python "%~dp0honor_backup.py" %*

:done
pause
