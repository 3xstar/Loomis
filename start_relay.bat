@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m uvicorn relay_server.main:app --host 0.0.0.0 --port 8787
) else (
    python -m uvicorn relay_server.main:app --host 0.0.0.0 --port 8787
)
exit /b %errorlevel%
