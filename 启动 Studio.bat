@echo off
setlocal
cd /d "%~dp0"
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if not errorlevel 1 goto use_py
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if not errorlevel 1 goto use_python
echo Please install Python 3.10 or later with Tcl/Tk and add Python to PATH.
pause
exit /b 1
:use_py
py -3 -X utf8 -B -m fvp_studio.launcher --detach
goto done
:use_python
python -X utf8 -B -m fvp_studio.launcher --detach
:done
if errorlevel 1 pause
endlocal
