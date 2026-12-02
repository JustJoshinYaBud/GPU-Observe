@echo off
rem Build the portable single-file app: dist\GPU-Observe.exe
rem The sensor helper (exe + DLLs), licences and notices are embedded in the EXE
rem and unpacked to PyInstaller's temp dir at run time.
rem
rem Every build is stamped with a build number (APP_VERSION.build), so two builds
rem of the same release are never confused: CI passes GPU_OBSERVE_BUILD
rem (github.run_number), local builds increment .build-number.
rem
rem Needs a 64-bit Python with PyQt6, psutil and PyInstaller. Override the
rem interpreter with:  set PYTHON=C:\path\to\python.exe
setlocal
cd /d "%~dp0.."

rem %PYTHON% is a path to a python.exe (quoted here so spaces are safe);
rem otherwise fall back to the launcher's default 3.13 interpreter.
if defined PYTHON (
    set "PY="%PYTHON%""
) else (
    set "PY=py -3.13"
)

%PY% -c "import sys,platform;sys.exit(0 if platform.architecture()[0]=='64bit' else 1)" >nul 2>nul
if errorlevel 1 (
    echo ERROR: %PY% is missing or is not 64-bit.
    echo        This app is shipped as x64 only. Install 64-bit Python 3.13 and/or
    echo        point PYTHON at it, e.g.  set PYTHON=C:\Python313\python.exe
    exit /b 1
)

%PY% -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo ERROR: PyInstaller not found for %PY% - pip install pyinstaller
    exit /b 1
)

rem Reserve this build's number, then write _build_stamp.py and the stamped
rem version_info.txt that PyInstaller embeds in the EXE.
for /f "usebackq delims=" %%b in (`%PY% tools\version.py --next-build`) do set "BUILD=%%b"
if not defined BUILD (
    echo ERROR: could not allocate a build number - tools\version.py failed.
    exit /b 1
)
for /f "usebackq delims=" %%v in (`%PY% tools\version.py --stamp %BUILD%`) do set "FULLVER=%%v"
if not defined FULLVER (
    echo ERROR: could not write the build stamp - tools\version.py --stamp %BUILD% failed.
    exit /b 1
)
echo building GPU-Observe %FULLVER% (build %BUILD%)

if not exist "helper\sensor-host.exe" (
    echo helper not built - running build-helper first
    call tools\build-helper.bat
    if errorlevel 1 exit /b 1
)

%PY% -m PyInstaller --noconfirm --clean --windowed --onefile --name GPU-Observe ^
    --version-file ".build\version_info.txt" ^
    --icon "assets\gpu-observe.ico" ^
    --add-data "helper;helper" ^
    --add-data "licenses;licenses" ^
    --add-data "LICENSE;." ^
    --add-data "CREDITS.md;." ^
    --add-data "PYTHON-LICENSE.txt;." ^
    --add-data "THIRD-PARTY-NOTICES.txt;." ^
    --distpath dist --workpath build gpu_observe.py
if errorlevel 1 exit /b 1

rmdir /S /Q build 2>nul
echo.
echo built dist\GPU-Observe.exe - %FULLVER% (build %BUILD%)

rem Every build also produces the Setup EXE, so the two artifacts always match.
rem GPU_OBSERVE_NO_INSTALLER=1 builds the portable EXE only.
if not defined GPU_OBSERVE_NO_INSTALLER (
    echo.
    call tools\build-installer.bat
    if errorlevel 1 exit /b 1
)
