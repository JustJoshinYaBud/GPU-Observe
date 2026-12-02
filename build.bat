@echo off
rem ===========================================================================
rem  GPU Observe - portable one-shot build
rem
rem      build.bat
rem
rem  Works on a fresh machine and from any directory: it finds a 64-bit Python,
rem  installs whatever is missing, compiles the sensor helper, then builds
rem  dist\GPU-Observe.exe AND dist\GPU-Observe-<version>.<build>-Setup.exe.
rem  No admin rights are needed (Inno Setup is installed per-user if absent).
rem
rem  Overrides:
rem    set PYTHON=C:\path\to\python.exe    use that interpreter
rem    set GPU_OBSERVE_NO_INSTALLER=1      build the portable EXE only
rem ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"

echo ============================================================
echo  GPU Observe - build
echo ============================================================
echo.

rem --- 1. find a 64-bit Python ----------------------------------------------
set "PY="
if defined PYTHON set "PY=%PYTHON%"
if defined PY goto :check_python

py -3.13 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=py -3.13"
if defined PY goto :check_python
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if defined PY goto :check_python
python -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=python"
if defined PY goto :check_python
python3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=python3"
if defined PY goto :check_python

echo ERROR: no Python found.
echo        Install 64-bit Python 3.13 from
echo          https://www.python.org/downloads/windows/
echo        (tick "Add python.exe to PATH") and run build.bat again.
exit /b 1

:check_python
%PY% -c "import platform,sys;sys.exit(0 if platform.architecture()[0]=='64bit' and sys.version_info>=(3,9) else 1)" >nul 2>nul
if errorlevel 1 (
    echo ERROR: %PY% is 32-bit, older than 3.9, or cannot start.
    echo        GPU Observe is x64 only. Install 64-bit Python 3.13, or run
    echo          set PYTHON=C:\path\to\python.exe
    exit /b 1
)
for /f "usebackq delims=" %%v in (`%PY% -c "import platform;print(platform.python_version())"`) do set "PYVER=%%v"
echo [1/4] Python %PYVER% via %PY%  (64-bit)

rem --- 2. dependencies ------------------------------------------------------
%PY% -m pip --version >nul 2>nul
if errorlevel 1 (
    echo ERROR: pip is not available for %PY%.
    echo        Repair the Python installation, or set PYTHON to another one.
    exit /b 1
)
echo [2/4] Installing / checking Python dependencies ...
%PY% -m pip install --disable-pip-version-check --quiet --upgrade pip >nul 2>nul
%PY% -m pip install --disable-pip-version-check --quiet -r requirements.txt pyinstaller pytest pyflakes
if errorlevel 1 (
    echo ERROR: could not install the build dependencies.
    echo        Check your network/proxy, then run build.bat again.
    exit /b 1
)

rem --- 3. the C# collector --------------------------------------------------
echo [3/4] Compiling the sensor helper ...
call tools\build-helper.bat
if errorlevel 1 goto :failed

rem --- 4. the app (and, with it, the Setup EXE) -----------------------------
echo [4/4] Building the app ...
call tools\build-app.bat
if errorlevel 1 goto :failed

echo.
echo Build finished. Artifacts in dist\:
dir /b "dist\GPU-Observe.exe" 2>nul
dir /b "dist\GPU-Observe-*-Setup.exe" 2>nul
echo.
echo   Portable : dist\GPU-Observe.exe
echo   Installer: dist\GPU-Observe-^<version^>.^<build^>-Setup.exe
exit /b 0

:failed
echo.
echo BUILD FAILED - see the error above.
exit /b 1
