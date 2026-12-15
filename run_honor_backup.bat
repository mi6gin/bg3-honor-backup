@echo off
chcp 65001 >nul
title BG3 HonorLow Backup Watcher
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0honor_backup.py" %*
) else (
    python "%~dp0honor_backup.py" %*
)
pause
