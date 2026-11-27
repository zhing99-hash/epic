@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   历史知识图谱 服务启动
echo --------------------------------------------
echo   API 文档 : http://127.0.0.1:8700/docs
echo   查看器   : http://127.0.0.1:8700
echo ============================================
".venv\Scripts\python.exe" -u scripts\api_server.py --port 8700
pause
