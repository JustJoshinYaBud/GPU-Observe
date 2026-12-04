@echo off
rem Build the Windows installer: dist\GPU-Observe-<version>.<build>-Setup.exe
rem
rem Needs Inno Setup 6. If ISCC.exe is not already present this script installs
rem it for the current user (winget, or the official installer downloaded from
rem jrsoftware.org), so a fresh machine needs no admin rights.
rem
rem The build number comes from .build\build-number.txt, written by
rem tools\build-app.bat, so the Setup EXE reports the same build as the app.
setlocal EnableExtensions
cd /d "%~dp0.."

if not exist "dist\GPU-Observe.exe" (
    echo ERROR: dist\GPU-Observe.exe is missing - run tools\build-app.bat first.
    exit /b 1
)

rem Skip when the EXE has not changed since the Setup EXE was built: Inno has no
rem incremental mode, and a no-change build does not need to spend its ~5 s
rem re-packing an identical 39 MB payload. GPU_OBSERVE_FORCE_INSTALLER=1 builds
rem regardless.
if not defined GPU_OBSERVE_FORCE_INSTALLER (
    powershell -NoProfile -Command "$exe = Get-Item 'dist\GPU-Observe.exe'; $setups = Get-ChildItem 'dist\GPU-Observe-*-Setup.exe' -ErrorAction SilentlyContinue; if ($setups -and (($setups | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime -ge $exe.LastWriteTime)) { exit 0 } else { exit 1 }"
    if not errorlevel 1 (
        echo Setup EXE is up to date - skipping the installer ^(set GPU_OBSERVE_FORCE_INSTALLER=1 to force^)
        exit /b 0
    )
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

rem --- locate ISCC ----------------------------------------------------------
set "ISCC="
if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not defined ISCC if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not defined ISCC (
    where iscc >nul 2>nul
    if not errorlevel 1 set "ISCC=iscc"
)
if defined ISCC goto :have_iscc

call :install_inno
if errorlevel 1 exit /b 1

:have_iscc
"%ISCC%" /Qp /DAppVersion=%VER% /DAppBuild=%BUILD% install\gpu-observe.iss
if errorlevel 1 exit /b 1

rem keep dist tidy: only this build's installer survives
for %%f in ("dist\GPU-Observe-*-Setup.exe") do if /i not "%%~nxf"=="GPU-Observe-%VER%.%BUILD%-Setup.exe" del "%%f" >nul 2>nul

echo.
echo built dist\GPU-Observe-%VER%.%BUILD%-Setup.exe
exit /b 0

rem --- helpers --------------------------------------------------------------
:install_inno
echo.
echo Inno Setup 6 was not found - installing it for the current user ...
where winget >nul 2>nul
if errorlevel 1 goto :inno_download
winget install --id JRSoftware.InnoSetup -e --silent --accept-package-agreements --accept-source-agreements >nul 2>nul
goto :inno_check

:inno_download
echo   winget is not available - downloading the official Inno Setup 6 installer ...
rem The download page links the current 6.x build on GitHub; parse it instead of
rem hard-coding a version (jrsoftware.org/download.php/is.exe is gone).
powershell -NoProfile -ExecutionPolicy Bypass -Command "$html = (Invoke-WebRequest -UseBasicParsing 'https://jrsoftware.org/isdl.php').Content; $url = ([regex]::Matches($html, 'https://github[.]com/jrsoftware/issrc/releases/download/is-6_[a-z0-9_]*/innosetup-6[0-9.]*[.]exe') | ForEach-Object { $_.Value } | Sort-Object -Unique | Select-Object -First 1); if (-not $url) { exit 1 }; Invoke-WebRequest -UseBasicParsing $url -OutFile (Join-Path $env:TEMP 'gpu-observe-innosetup.exe')"
if errorlevel 1 (
    echo ERROR: could not download Inno Setup 6.
    echo        Install it from https://jrsoftware.org/isdl.php and run this again.
    exit /b 1
)
echo   running the Inno Setup installer (per-user, silent) ...
"%TEMP%\gpu-observe-innosetup.exe" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CURRENTUSER /SP- >nul 2>nul
del "%TEMP%\gpu-observe-innosetup.exe" >nul 2>nul

:inno_check
if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" (
    set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
) else if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" (
    set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
) else if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" (
    set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
) else (
    echo ERROR: Inno Setup is installed but ISCC.exe was not found.
    echo        Set ISCC=C:\path\to\ISCC.exe and run this again.
    exit /b 1
)
exit /b 0
