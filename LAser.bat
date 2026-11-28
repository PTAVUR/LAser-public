@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [setup] first run: creating virtual environment ...
    python -m venv .venv
    if errorlevel 1 (
        echo [error] python not found in PATH. install Python 3.10+ first.
        pause
        exit /b 1
    )
    "%PY%" -m pip install -q --upgrade pip
    "%PY%" -m pip install -q -r requirements.txt
)

if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo [setup] .env created from template - edit it and fill OPENAI_API_KEY
)

echo [check] verifying dependencies ...
"%PY%" -c "import app.desktop" 2>"laser-setup.log"
if errorlevel 1 (
    echo [fix] dependencies incomplete, installing from requirements.txt ...
    "%PY%" -m pip install -q -r requirements.txt
    "%PY%" -c "import app.desktop" 2>"laser-setup.log"
    if errorlevel 1 (
        echo [error] dependency check still failing. see laser-setup.log
        pause
        exit /b 1
    )
)

start "" ".venv\Scripts\pythonw.exe" -m app.desktop
exit
