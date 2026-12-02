@echo off
setlocal EnableDelayedExpansion
REM HSS-only lightweight launcher: registers only hss_* tools, never loads jlink-commander bridge.
REM Share-friendly: no username / absolute Python path hardcoded.
set "WB=%USERPROFILE%\.workbuddy\binaries\python\versions"
set "PY="
if exist "%WB%" (
  for /f "delims=" %%d in ('dir /b /ad /o-n "%WB%" 2^>nul') do (
    if not defined PY if exist "%WB%\%%d\python.exe" set "PY=%WB%\%%d\python.exe"
  )
)
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY ( where py      >nul 2>nul && set "PY=py" )
if not defined PY (
  echo [Jlink-Live-Monitor/HSS] ERROR: no Python interpreter found. 1>&2
  exit /b 1
)
"%PY%" "%~dp0jlink_live_monitor_mcp.py" --hss-only
