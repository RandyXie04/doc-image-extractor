@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
cd /d "%~dp0" || exit /b 1

if not exist "logs" mkdir "logs"

echo ========================================================
echo PDF Toolkit Web Server - Unattended Startup
echo ========================================================

REM 1. Auto-select a verified Python environment (.venv first, then system python)
set "PYTHON_BIN="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" src\scripts\startup_maintenance.py preflight
    if not errorlevel 1 (
        set "PYTHON_BIN=.venv\Scripts\python.exe"
        goto :PYTHON_READY
    )
    echo [WARNING] .venv failed preflight check. Falling back to system python...
)

python src\scripts\startup_maintenance.py preflight
if not errorlevel 1 (
    set "PYTHON_BIN=python"
    goto :PYTHON_READY
)

echo [ERROR] No compatible Python environment found.
echo [ERROR] Ensure fastapi, uvicorn, surya-ocr==0.7.0, and transformers==4.48.3 are installed.
echo [%DATE% %TIME%] Startup aborted: preflight failed >> logs\crash_history.txt
echo [%DATE% %TIME%] Startup aborted: preflight failed > logs\server_last_crash.txt
timeout /t 30
endlocal & exit /b 1

:PYTHON_READY
echo [Env] Selected Python: %PYTHON_BIN%
"%PYTHON_BIN%" src\scripts\startup_maintenance.py disable-quickedit

REM Handle single-shot help queries without entering supervisor loop
if /I "%~1"=="--help" goto :RUN_ONCE
if /I "%~1"=="-h" goto :RUN_ONCE

REM 2. Boot cleanup: wipe %TEMP%\doc-image-extractor-temp, purge data/ and scratch/ >24h
"%PYTHON_BIN%" src\scripts\startup_maintenance.py cleanup --mode boot --root .

REM 3. Optional local Ollama check (skip silently if not installed)
curl -s -m 1 http://127.0.0.1:11434/api/tags >nul 2>&1
if not errorlevel 1 goto :OLLAMA_READY

set "OLLAMA_BIN="
where ollama >nul 2>&1
if not errorlevel 1 set "OLLAMA_BIN=ollama"
if exist "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" set "OLLAMA_BIN=%LOCALAPPDATA%\Programs\Ollama\ollama.exe"
if exist "%ProgramFiles%\Ollama\ollama.exe" set "OLLAMA_BIN=%ProgramFiles%\Ollama\ollama.exe"

if not defined OLLAMA_BIN (
    echo [Ollama] Not installed. Skipping local Ollama startup.
    goto :OLLAMA_DONE
)

echo [Ollama] Starting local Ollama server in background...
start "" /min "%OLLAMA_BIN%" serve
ping 127.0.0.1 -n 3 >nul

:OLLAMA_READY
echo [Ollama] Local Ollama server is ready.

:OLLAMA_DONE
REM 4. Verify required AI models
if "%SKIP_MODEL_DOWNLOAD%"=="1" goto :INIT_LOOP

call :CHECK_ALL_MODELS
if "%MISSING_COUNT%"=="0" (
    echo [Model Check] All 5 required models are present.
    goto :INIT_LOOP
)

echo [Model Check] %MISSING_COUNT% model(s) missing. Running model_manager...
if defined PYTHONPATH goto :APPEND_PYTHONPATH
set "PYTHONPATH=%CD%"
goto :RUN_MODEL_MANAGER

:APPEND_PYTHONPATH
set "PYTHONPATH=%CD%;%PYTHONPATH%"

:RUN_MODEL_MANAGER
"%PYTHON_BIN%" src\scripts\model_manager.py
call :CHECK_ALL_MODELS
if not "%MISSING_COUNT%"=="0" (
    echo [WARNING] %MISSING_COUNT% model(s) still missing. Continuing launch...
)

:INIT_LOOP
set "FAIL_COUNT=0"
set "MAX_RAPID_FAILS=5"
set "RETRY_DELAY=5"

:LAUNCH_LOOP
echo ========================================================
echo [%DATE% %TIME%] Launching PDF Toolkit Web Server...
echo ========================================================
set "START_TS=0"
set "END_TS=0"
for /f %%i in ('"%PYTHON_BIN%" src\scripts\startup_maintenance.py timestamp') do set "START_TS=%%i"

"%PYTHON_BIN%" main.py --no-browser --strict-port %*
set "APP_EXIT=%ERRORLEVEL%"

for /f %%i in ('"%PYTHON_BIN%" src\scripts\startup_maintenance.py timestamp') do set "END_TS=%%i"
set /a "UPTIME=END_TS - START_TS"
if %UPTIME% LSS 0 set "UPTIME=0"

echo [%DATE% %TIME%] Server exited code=%APP_EXIT% uptime=%UPTIME%s >> logs\crash_history.txt
if not "%APP_EXIT%"=="0" (
    echo [%DATE% %TIME%] Server exited code=%APP_EXIT% uptime=%UPTIME%s >> logs\server_last_crash.txt
)

if %UPTIME% GEQ 60 (
    set "FAIL_COUNT=0"
    set "RETRY_DELAY=5"
) else (
    set /a "FAIL_COUNT+=1"
    set /a "RETRY_DELAY=FAIL_COUNT * 15"
)

if %FAIL_COUNT% GEQ %MAX_RAPID_FAILS% (
    echo [ERROR] Server crashed %FAIL_COUNT% times consecutively within 60s.
    echo [ERROR] Circuit breaker triggered. Stopping auto-restart.
    echo [%DATE% %TIME%] Circuit breaker triggered after %FAIL_COUNT% rapid fails >> logs\crash_history.txt
    echo [%DATE% %TIME%] Circuit breaker triggered after %FAIL_COUNT% rapid fails >> logs\server_last_crash.txt
    timeout /t 30
    endlocal & exit /b %APP_EXIT%
)

echo [%DATE% %TIME%] Exited code=%APP_EXIT% (uptime=%UPTIME%s, rapid fails=%FAIL_COUNT%/%MAX_RAPID_FAILS%).
echo [Auto-Restart] Purging stale temp (>2h) and restarting in %RETRY_DELAY%s...
"%PYTHON_BIN%" src\scripts\startup_maintenance.py cleanup --mode restart --root .
timeout /t %RETRY_DELAY% /nobreak >nul
goto :LAUNCH_LOOP

:RUN_ONCE
"%PYTHON_BIN%" main.py %*
set "ONCE_EXIT=%ERRORLEVEL%"
endlocal & exit /b %ONCE_EXIT%

REM ========================================================
REM Subroutines
REM ========================================================
:CHECK_ALL_MODELS
set "MISSING_COUNT=0"
call :CHECK_MODEL "models\pdf_extract_mfd.onnx" "Formula Stage 1 ONNX"
call :CHECK_MODEL "models\pdf_extract_mfr.onnx" "LaTeX Studio Local MFR ONNX"
call :CHECK_MODEL "models\surya_det3\model.safetensors" "OCR Phase A text-line detection"
call :CHECK_MODEL "models\surya_rec2\model.safetensors" "Formula Stage 3 + OCR Phase B recognition"
call :CHECK_MODEL "models\surya_layout0\model.safetensors" "OCR Phase A layout analysis"
exit /b 0

:CHECK_MODEL
if not exist "%~1" goto :CHECK_MODEL_MISSING
echo [Model Check] [OK]      %~1 - %~2
exit /b 0

:CHECK_MODEL_MISSING
echo [Model Check] [MISSING] %~1 - %~2
set /a MISSING_COUNT+=1
exit /b 0
