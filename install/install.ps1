<#
.SYNOPSIS
    Installs GPU Observe for the current user. No administrator rights needed.

.DESCRIPTION
    Copies GPU-Observe.exe into %LOCALAPPDATA%\Programs\GPU-Observe, creates a
    Start Menu shortcut (and a Desktop one unless -NoDesktopShortcut), writes an
    uninstaller next to the app and registers it under HKCU so it appears in
    "Apps & features".

    If GPU-Observe.exe is not sitting next to this script, the latest GitHub
    release is downloaded automatically.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install.ps1 -NoDesktopShortcut
#>
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Programs\GPU-Observe'),
    [string]$Repo = 'JustJoshinYaBud/GPU-Observe',
    [string]$SourceExe = '',
    [switch]$NoDesktopShortcut,
    [switch]$NoLaunch
)

$ErrorActionPreference = 'Stop'
$appName = 'GPU Observe'
# Set when the EXE came from a GitHub release; only used if the binary has no
# FileVersion resource, so the Apps & features entry can never show a stale
# hard-coded version.
$script:releaseTag = ''

function Get-ReleaseExe {
    param([string]$Repo)
    $headers = @{
        'User-Agent' = 'GPU-Observe-installer'
        'Accept'     = 'application/vnd.github+json'
    }
    Write-Host "Looking up the latest release of $Repo ..."
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers $headers
    # New releases name the portable app with its version; the unversioned
    # GPU-Observe.exe is only a fallback for older releases. Never take the
    # Setup EXE: this script installs the portable app itself.
    $asset = @($release.assets | Where-Object {
        $_.name -like 'GPU-Observe-*.exe' -and $_.name -notlike '*-Setup.exe'
    })[0]
    if (-not $asset) {
        $asset = @($release.assets | Where-Object { $_.name -eq 'GPU-Observe.exe' })[0]
    }
    if (-not $asset) { throw "Release $($release.tag_name) has no portable GPU-Observe EXE asset." }
    $target = Join-Path $env:TEMP 'GPU-Observe.exe'
    Write-Host "Downloading $($release.tag_name) ..."
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $target -UseBasicParsing
    $script:releaseTag = [string]$release.tag_name
    return $target
}

$source = $SourceExe
if (-not $source) { $source = Join-Path $PSScriptRoot 'GPU-Observe.exe' }
if (-not (Test-Path -LiteralPath $source)) { $source = Get-ReleaseExe -Repo $Repo }
if ((Get-Item -LiteralPath $source).Length -lt 5MB) {
    throw "'$source' does not look like GPU-Observe.exe."
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$target = Join-Path $InstallDir 'GPU-Observe.exe'
Copy-Item -LiteralPath $source -Destination $target -Force

# --- shortcuts --------------------------------------------------------------
$shell = New-Object -ComObject WScript.Shell
function New-Shortcut([string]$path) {
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $target
    $link.WorkingDirectory = $InstallDir
    $link.IconLocation = "$target,0"
    $link.Description = $appName
    $link.Save()
}

$startMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
New-Shortcut (Join-Path $startMenu "$appName.lnk")
if (-not $NoDesktopShortcut) {
    New-Shortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) "$appName.lnk")
}

# --- uninstaller ------------------------------------------------------------
$uninstallScript = @'
param()
$ErrorActionPreference = 'SilentlyContinue'
$dir = Split-Path -Parent $PSCommandPath
Get-Process -Name 'GPU-Observe' | Stop-Process -Force
Remove-Item -LiteralPath (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\GPU Observe.lnk')
Remove-Item -LiteralPath (Join-Path ([Environment]::GetFolderPath('Desktop')) 'GPU Observe.lnk')
Remove-Item -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\GPU-Observe' -Recurse
# let this process exit before the folder disappears
Start-Process -WindowStyle Hidden -FilePath 'powershell.exe' `
    -ArgumentList '-NoProfile', '-Command', "Start-Sleep -Seconds 2; Remove-Item -LiteralPath '$dir' -Recurse -Force"
'@
$uninstallPath = Join-Path $InstallDir 'uninstall.ps1'
Set-Content -LiteralPath $uninstallPath -Value $uninstallScript -Encoding UTF8

# --- Apps & features entry --------------------------------------------------
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\GPU-Observe'
New-Item -Path $key -Force | Out-Null
$version = (Get-Item -LiteralPath $target).VersionInfo.FileVersion
if (-not $version -and $script:releaseTag) { $version = $script:releaseTag.TrimStart('v') }
if (-not $version) { $version = 'unknown' }
Set-ItemProperty -Path $key -Name DisplayName     -Value $appName
Set-ItemProperty -Path $key -Name DisplayVersion  -Value $version
Set-ItemProperty -Path $key -Name Publisher       -Value 'GPU Observe contributors'
Set-ItemProperty -Path $key -Name DisplayIcon     -Value $target
Set-ItemProperty -Path $key -Name InstallLocation -Value $InstallDir
Set-ItemProperty -Path $key -Name UninstallString -Value "powershell -NoProfile -ExecutionPolicy Bypass -File `"$uninstallPath`""

Write-Host "$appName $version installed to $InstallDir"
if (-not $NoLaunch) { Start-Process -FilePath $target }
