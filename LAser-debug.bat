@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [debug] starting LAser with console output ...
if not exist ".env" copy /y ".env.example" ".env" >nul

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m app.desktop %*
) else (
    python -m app.desktop %*
)

echo.
echo [debug] LAser exited with code %errorlevel%
pause
