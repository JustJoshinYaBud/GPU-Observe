@echo off
rem Build the Windows installer: dist\GPU-Observe-<version>-Setup.exe
rem Needs Inno Setup 6 (ISCC.exe on PATH, in Program Files, or set ISCC=...).
rem The Setup EXE carries the same build number as the EXE it wraps, taken from
rem .build\build-number.txt (written by tools\build-app.bat).
setlocal
cd /d "%~dp0.."

if not exist "dist\GPU-Observe.exe" (
    echo ERROR: dist\GPU-Observe.exe is missing - run tools\build-app.bat first.
    exit /b 1
)

if defined PYTHON (
    set "PY=%PYTHON%"
) else (
    set "PY=py -3.13"
)
for /f "usebackq delims=" %%v in (`%PY% tools\version.py`) do set "VER=%%v"
if not defined VER (
    echo ERROR: could not read APP_VERSION from gpu_observe.py.
    exit /b 1
)

set "BUILD=0"
if exist ".build\build-number.txt" set /p BUILD=<".build\build-number.txt"
if not defined BUILD set "BUILD=0"

if not defined ISCC set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=iscc"

"%ISCC%" /Qp /DAppVersion=%VER% /DAppBuild=%BUILD% install\gpu-observe.iss
if errorlevel 1 exit /b 1

echo.
echo built dist\GPU-Observe-%VER%-Setup.exe (%VER%.%BUILD%)
