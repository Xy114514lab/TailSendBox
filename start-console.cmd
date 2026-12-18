@echo off
chcp 65001 >nul
title TailSendBox Server
echo Starting TailSendBox server...
python "%~dp0tailsend.py" serve
echo.
echo Server stopped.
pause
