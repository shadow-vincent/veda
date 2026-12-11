@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "veda_script=%~dp0veda.py"
set "veda_probe=import sqlite3, sys; raise SystemExit(sys.version_info < (3, 10))"

"%~dp0.venv\Scripts\python.exe" -I -c "%veda_probe%" >nul 2>&1
if not errorlevel 1 goto venv_python
py -3 -I -c "%veda_probe%" >nul 2>&1
if not errorlevel 1 goto py_launcher
python.exe -I -c "%veda_probe%" >nul 2>&1
if not errorlevel 1 goto path_python
python3.exe -I -c "%veda_probe%" >nul 2>&1
if not errorlevel 1 goto path_python3

where uv.exe >nul 2>&1
if not errorlevel 1 (
    set "veda_uv=uv.exe"
    goto run_uv
)
if exist "%USERPROFILE%\.local\bin\uv.exe" (
    set "veda_uv=%USERPROFILE%\.local\bin\uv.exe"
    goto run_uv
)
if exist "%USERPROFILE%\.cargo\bin\uv.exe" (
    set "veda_uv=%USERPROFILE%\.cargo\bin\uv.exe"
    goto run_uv
)
echo Veda requires Python 3.10 or newer, or uv. 1>&2
exit /b 1

:venv_python
"%~dp0.venv\Scripts\python.exe" "%veda_script%" launch %*
exit /b %errorlevel%

:py_launcher
py -3 "%veda_script%" launch %*
exit /b %errorlevel%

:path_python
python.exe "%veda_script%" launch %*
exit /b %errorlevel%

:path_python3
python3.exe "%veda_script%" launch %*
exit /b %errorlevel%

:run_uv
"%veda_uv%" --no-config run --no-project --no-progress --python ">=3.10" python "%veda_script%" launch %*
exit /b %errorlevel%
