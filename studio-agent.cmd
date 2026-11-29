@echo off
setlocal
if not defined FVP_STUDIO_DESKTOP set "FVP_STUDIO_DESKTOP=%~dp0desktop_candidate_20261025"
"%FVP_STUDIO_DESKTOP%\.venv\Scripts\python.exe" -B "%FVP_STUDIO_DESKTOP%\desktop_agent_cli.py" %*
exit /b %errorlevel%
