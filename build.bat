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
rem    set GPU_OBSERVE_ALLOW_DIRTY=1       build with uncommitted changes
rem    set GPU_OBSERVE_PRIORITY=belownormal run at BelowNormal instead of low
rem                                       ("normal" runs at normal priority)
rem ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"

echo ============================================================
echo  GPU Observe - build
echo ============================================================
echo.

rem --- 0. the whole build runs at low (idle) priority -------------------------
rem The heavy stages (PyInstaller's analysis and single-file repack) are
rem single-threaded CPU hogs - extra cores give them nothing to feed, and at
rem normal priority they fight whatever else the machine is doing. Relaunching
rem the whole build at low priority makes every child (csc, python, ISCC) take
rem strictly third place: the build only runs on cores nothing else wants, and
rem gets them all back the moment it is idle again.
rem GPU_OBSERVE_PRIORITY=belownormal is the middle setting (yields, but keeps
rem making progress under load); normal opts out entirely.
if defined GPU_OBSERVE_PRIORITY_SET goto :priority_ok
if not defined GPU_OBSERVE_PRIORITY set "GPU_OBSERVE_PRIORITY=low"
if /i "%GPU_OBSERVE_PRIORITY%"=="idle" set "GPU_OBSERVE_PRIORITY=low"
if /i "%GPU_OBSERVE_PRIORITY%"=="normal" goto :priority_ok
set "GPU_OBSERVE_PRIORITY_SET=1"
start "GPU-Observe build" /b /%GPU_OBSERVE_PRIORITY% /wait "%~f0" %*
exit /b %errorlevel%
:priority_ok

rem --- 0. a build starts from a commit ---------------------------------------
rem A build should be reproducible from what is committed: stamping, artefacts
rem and the log line all point at a commit, and an uncommitted tree makes
rem "which build was that?" unanswerable. Local commits are enough - nothing is
rem pushed from here (see the pre-push hook).
where git >nul 2>nul
if errorlevel 1 goto :tree_ok
git rev-parse --git-dir >nul 2>nul
if errorlevel 1 goto :tree_ok
git diff --quiet HEAD >nul 2>nul
if errorlevel 1 goto :tree_dirty
git diff --cached --quiet >nul 2>nul
if errorlevel 1 goto :tree_dirty
for /f "usebackq delims=" %%s in (`git status --porcelain --untracked-files=normal`) do goto :tree_dirty
goto :tree_ok

:tree_dirty
if defined GPU_OBSERVE_ALLOW_DIRTY (
    echo WARNING: building with uncommitted changes ^(GPU_OBSERVE_ALLOW_DIRTY^).
    goto :tree_ok
)
echo ERROR: the working tree has uncommitted changes.
echo        Commit them first ^(local commits are fine - nothing is pushed^),
echo        then run build.bat again. An artefact should be reproducible from
echo        a commit.
echo.
echo        To build anyway:  set GPU_OBSERVE_ALLOW_DIRTY=1
exit /b 1

:tree_ok
echo [0/4] Working tree is committed (or git is unavailable).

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
echo [2/4] Checking Python dependencies ...
rem An import probe costs ~0.3 s; pip's resolver costs seconds and needs the
rem network, so it only runs when something is actually missing.
%PY% -c "import PyQt6, psutil, PyInstaller, pytest, pyflakes" >nul 2>nul
if not errorlevel 1 goto :deps_ok
%PY% -m pip install --disable-pip-version-check --quiet -r requirements.txt pyinstaller pytest pyflakes
if errorlevel 1 (
    echo ERROR: could not install the build dependencies.
    echo        Check your network/proxy, then run build.bat again.
    exit /b 1
)
:deps_ok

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
