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

rem Skip the build when nothing it bundles has changed: PyInstaller's analysis
rem and the single-file repack are ~30 s of single-threaded work, and an
rem unchanged tree produces an identical EXE. The fingerprint covers the
rem script, everything embedded via --add-data, the icon and the stamped
rem version file. GPU_OBSERVE_FORCE_APP=1 builds regardless - and it has to be
rem checked before the stamp, so an unchanged build does not burn a number.
if defined GPU_OBSERVE_FORCE_APP goto :stamp
if exist "dist\GPU-Observe.exe" if exist ".build\app-fingerprint.txt" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0app-fingerprint.ps1"
    if not errorlevel 1 (
        echo app is up to date - skipping the PyInstaller build ^(set GPU_OBSERVE_FORCE_APP=1 to force^)
        goto :installer
    )
)
:stamp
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

%PY% -m PyInstaller --noconfirm --windowed --onefile --name GPU-Observe ^
    --version-file ".build\version_info.txt" ^
    --icon "assets\gpu-observe.ico" ^
    --add-data "helper;helper" ^
    --add-data "assets;assets" ^
    --add-data "licenses;licenses" ^
    --add-data "LICENSE;." ^
    --add-data "CREDITS.md;." ^
    --add-data "PYTHON-LICENSE.txt;." ^
    --add-data "THIRD-PARTY-NOTICES.txt;." ^
    --distpath dist --workpath build gpu_observe.py
if errorlevel 1 exit /b 1

rem The workpath (build\) is PyInstaller's cache: keeping it turns the next
rem build's analysis into a 1 s change check instead of a full re-scan. It is
rem gitignored, and --clean would throw the saving away again.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0app-fingerprint.ps1" -Write
echo.
echo built dist\GPU-Observe.exe - %FULLVER% (build %BUILD%)

:installer
rem Every build also produces the Setup EXE, so the two artifacts always match.
rem GPU_OBSERVE_NO_INSTALLER=1 builds the portable EXE only - and an app that
rem was skipped above still falls through here, so a stale Setup EXE is caught.
if not defined GPU_OBSERVE_NO_INSTALLER (
    echo.
    call tools\build-installer.bat
    if errorlevel 1 exit /b 1
)
