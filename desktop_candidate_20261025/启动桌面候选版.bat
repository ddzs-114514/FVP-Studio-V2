@echo off
setlocal
rem FVP Studio 桌面候选版（编辑、跨场景试演、另存为新文件）启动器
rem 只使用本文件夹的 .venv，不下载、不安装、不改动全局环境。
rem 参数原样转交：可以把工程 JSON 拖到本文件上（路径含空格 / 中日文也可以）。
for /f "tokens=2 delims=:" %%a in ('chcp') do set /a "OLDCP=%%a" 2>nul
chcp 65001 >nul
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" goto nopython
"%PY%" -B -c "import PySide6.QtWidgets" >nul 2>&1
if errorlevel 1 goto nopyside
"%PY%" -B "%~dp0main.py" %*
set "CODE=%errorlevel%"
if not "%CODE%"=="0" goto crashed
goto done

:nopython
echo [FVP Studio 桌面候选版] 找不到本文件夹的专用 Python：
echo   %PY%
echo 本启动器不会自动下载或安装 Python。请联系负责环境的人。
pause
set "CODE=1"
goto done

:nopyside
echo [FVP Studio 桌面候选版] 专用 .venv 里缺少 PySide6（需要 PySide6-Essentials 6.12.0，见 requirements-desktop.txt）。
echo 本启动器不会自动下载或安装。请联系负责环境的人。
pause
set "CODE=1"
goto done

:crashed
echo.
echo [FVP Studio 桌面候选版] 程序异常结束（代码 %CODE%）。上面是错误信息，可以截图反馈。
pause

:done
if defined OLDCP chcp %OLDCP% >nul
endlocal & exit /b %CODE%
