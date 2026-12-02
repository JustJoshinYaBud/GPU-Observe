@echo off
rem Run GPU-Observe from source. Needs: 64-bit Python 3.13 + requirements.txt
rem   pip install -r requirements.txt
rem Override the interpreter with:  set PYTHON=C:\path\to\python.exe
setlocal
cd /d "%~dp0"

if defined PYTHON (
    set "PY="%PYTHON%""
) else (
    set "PY=py -3.13"
)

%PY% -c "import PyQt6" >nul 2>nul
if errorlevel 1 (
    echo ERROR: PyQt6 is not available to %PY%
    echo        Install 64-bit Python 3.13, then: pip install -r requirements.txt
    pause
    exit /b 1
)

%PY% "gpu_observe.py" %*
if errorlevel 1 pause
