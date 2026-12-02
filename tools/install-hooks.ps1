# Installs the repository's git hooks for GPU Observe.
#
#   .\tools\install-hooks.ps1
#
# Points git at .githooks\ (instead of the per-clone .git\hooks folder), so the
# pre-push gate travels with the repo and every clone gets the same checks.
# Bypass a single push with:  $env:SKIP_PREFLIGHT=1; git push
#
# Undo with:  git config --unset core.hooksPath

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

if (-not (Test-Path '.githooks\pre-push')) {
    throw "'.githooks\pre-push' is missing - is this the GPU Observe repository?"
}

git config core.hooksPath .githooks
Write-Host "core.hooksPath = $(git config --get core.hooksPath)"
Write-Host "pre-push will now run:  py -3.13 tools/preflight.py"
Write-Host "Bypass one push with:   `$env:SKIP_PREFLIGHT=1; git push"
