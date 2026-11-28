@echo off
rem ============================================================
rem  LAser uninstaller launcher
rem  Keep this file ASCII-only: cmd.exe reads .bat with the OEM
rem  code page, so non-ASCII text here gets mangled. All Chinese
rem  UI lives in uninstall.ps1 (saved as UTF-8 with BOM).
rem ============================================================
setlocal
cd /d "%~dp0"

if not exist "%~dp0uninstall.ps1" (
  echo [ERROR] uninstall.ps1 not found next to this file.
  pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1"
set RC=%ERRORLEVEL%
if not "%RC%"=="0" pause
endlocal
exit /b %RC%
