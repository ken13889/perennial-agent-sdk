@echo off
setlocal EnableExtensions
cd /d "%~dp0"

REM ===========================================================================
REM  Perennial lab - LIVE run against the real local MiniCPM5-2B model.
REM
REM  What it does:
REM    1. Reuses an already-healthy llama-server, or starts one (detached) with
REM       the same settings as install-and-start-local-minicpm5-2b.bat.
REM    2. Starts the lab stack (PostgreSQL, Qdrant, gateway, executor, runner, UI)
REM       in `guided` mode against that real model.
REM    3. Verifies the gateway container can reach the model, opens the dashboard,
REM       and streams runner + gateway logs to this console.
REM
REM  Usage:
REM    run-live-minicpm.bat                  guided (real model, safe fallback)
REM    run-live-minicpm.bat local            strict pass-through, no plan fallback
REM    run-live-minicpm.bat guided --restart restart a loopback-only llama-server
REM    run-live-minicpm.bat guided --no-follow
REM    run-live-minicpm.bat down             stop the lab containers
REM    run-live-minicpm.bat logs             follow logs again
REM    run-live-minicpm.bat status           show compose + gateway status
REM ===========================================================================

set "PY="
where py >nul 2>nul
if not errorlevel 1 (
  py -3.12 -c "import sys" >nul 2>nul
  if not errorlevel 1 set "PY=py -3.12"
)
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo ERROR: Python 3.12+ was not found on PATH.
  exit /b 1
)

where docker >nul 2>nul
if errorlevel 1 (
  echo ERROR: Docker was not found on PATH.
  echo Start Docker Desktop, then run this file again.
  exit /b 1
)

if /i "%~1"=="help" goto help
if /i "%~1"=="--help" goto help
if /i "%~1"=="-h" goto help

%PY% "%~dp0live.py" %*
set "CODE=%ERRORLEVEL%"

echo.
if not "%CODE%"=="0" (
  echo Live lab exited with code %CODE%.
  echo Dashboard/logs may still be available; keep this folder's data\runs for the report.
)
exit /b %CODE%

:help
echo.
echo Perennial lab - live MiniCPM5-2B run
echo.
echo   run-live-minicpm.bat                    guided mode (default)
echo   run-live-minicpm.bat local              strict local-model mode
echo   run-live-minicpm.bat guided --restart   restart loopback-only llama-server
echo   run-live-minicpm.bat guided --no-follow do not stream console logs
echo   run-live-minicpm.bat down                stop the lab
echo   run-live-minicpm.bat logs                follow logs
echo   run-live-minicpm.bat status              show status
echo.
echo Environment overrides:
echo   LAB_LLAMA_SERVER   path to llama-server.exe
echo   LAB_MODEL_DIR      model folder
echo   LAB_MODEL_FILE     gguf file name
echo   LAB_MODEL_PORT     first port to scan (default 8080)
echo   LAB_MODEL_HOST     host bind address (default 127.0.0.1)
echo   LAB_MODEL_CTX      server context size (default 131072)
echo.
exit /b 0
