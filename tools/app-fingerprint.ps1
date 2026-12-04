# SHA-256 fingerprint of everything PyInstaller bundles into the EXE.
#
# Same fingerprint plus an existing dist\GPU-Observe.exe means the EXE is
# already current, so build-app.bat can skip its ~30 s of single-threaded
# analysis and repack. -Write records the fingerprint after a successful build.
#
# Run from the repository root (build-app.bat does cd /d "%~dp0..").
param([switch]$Write)

$files = @('gpu_observe.py', 'assets\gpu-observe.ico', 'LICENSE', 'CREDITS.md',
           'PYTHON-LICENSE.txt', 'THIRD-PARTY-NOTICES.txt', '.build\version_info.txt')
$files += @(Get-ChildItem 'helper' -File | ForEach-Object { $_.FullName })
$licenses = Get-ChildItem 'licenses' -File -ErrorAction SilentlyContinue
$files += @($licenses | ForEach-Object { $_.FullName })

$hash = ($files | Where-Object { Test-Path -LiteralPath $_ } | Sort-Object |
         ForEach-Object { (Get-FileHash -Algorithm SHA256 -LiteralPath $_).Hash }) -join ''
if (-not $hash) { exit 1 }

if ($Write) {
    Set-Content -Path '.build\app-fingerprint.txt' -Value $hash -NoNewline
    exit 0
}
$old = if (Test-Path '.build\app-fingerprint.txt') {
    Get-Content '.build\app-fingerprint.txt' -Raw
} else { '' }
if ($hash -eq $old) { exit 0 } else { exit 1 }
