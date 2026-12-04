@echo off
rem Compile the headless collector. csc.exe ships with the .NET Framework.
rem The helper is built x64-only: LibreHardwareMonitorLib ships as PE32+, so a
rem 32-bit host could never load it.
setlocal
cd /d "%~dp0.."

set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
    echo ERROR: csc.exe not found - install .NET Framework 4.x
    exit /b 1
)
if not exist "helper\LibreHardwareMonitorLib.dll" (
    echo ERROR: helper\LibreHardwareMonitorLib.dll is missing
    exit /b 1
)

rem Skip the compile when the source has not changed: csc is not reproducible
rem (a fresh MVID and PE timestamp every run), so rebuilding an unchanged helper
rem churns bytes, dirties the tree and forces the whole EXE to be repacked.
rem GPU_OBSERVE_FORCE_HELPER=1 compiles regardless.
if defined GPU_OBSERVE_FORCE_HELPER goto :compile
if not exist "helper\sensor-host.exe" goto :compile
if not exist "helper\sensor_host.cs" goto :compile
powershell -NoProfile -Command "if ((Get-Item 'helper\sensor_host.cs').LastWriteTime -le (Get-Item 'helper\sensor-host.exe').LastWriteTime) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
    echo helper is up to date - skipping the compile ^(set GPU_OBSERVE_FORCE_HELPER=1 to force^)
    exit /b 0
)
:compile
"%CSC%" /nologo /optimize+ /platform:x64 /out:helper\sensor-host.exe ^
    /r:helper\LibreHardwareMonitorLib.dll helper\sensor_host.cs
if errorlevel 1 exit /b 1
echo built helper\sensor-host.exe (x64)
