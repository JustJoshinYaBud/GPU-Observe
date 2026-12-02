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

"%CSC%" /nologo /optimize+ /platform:x64 /out:helper\sensor-host.exe ^
    /r:helper\LibreHardwareMonitorLib.dll helper\sensor_host.cs
if errorlevel 1 exit /b 1
echo built helper\sensor-host.exe (x64)
