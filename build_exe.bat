@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

echo [1/3] installing build dependencies ...
"%PY%" -m pip install -q pyinstaller
if errorlevel 1 (
    echo [error] failed to install pyinstaller
    pause
    exit /b 1
)

echo [2/3] packaging LAser.exe into the project root ...
REM Keep the previous exe as a backup: if this build fails, restore it.
REM Do not put non-ASCII text in this .bat (cmd.exe reads OEM code page).
if exist "LAser.exe" move /y "LAser.exe" "LAser.exe.bak" >nul
"%PY%" -m PyInstaller laser.spec --noconfirm --clean --distpath .
if errorlevel 1 (
    echo [error] build failed, restoring previous LAser.exe
    if exist "LAser.exe.bak" move /y "LAser.exe.bak" "LAser.exe" >nul
    pause
    exit /b 1
)
if exist "LAser.exe.bak" del /q "LAser.exe.bak"

echo [3/3] done
echo.
echo   LAser.exe is ready (project root).
echo   Double-click it to start; base tools work with the exe alone.
echo.
echo   NOTE: two folders next to the exe are optional but needed for skills:
echo         ext\route\  - the route program (route / travel skills)
echo         skills\     - skill definitions (one folder per skill)
echo         Copy them together with LAser.exe, or those skills show as unavailable.
echo.
pause
