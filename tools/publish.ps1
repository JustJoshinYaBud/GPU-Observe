# Publish GPU Observe to GitHub and let CI cut the release.
#
#   .\tools\publish.ps1 -Repo yourname/GPU-Observe
#   .\tools\publish.ps1 -Repo https://github.com/yourname/GPU-Observe.git
#
# The repository must already exist on GitHub (empty, no README). The first push
# opens Git Credential Manager so you can sign in; after that:
#   - GitHub Actions builds the EXE and the Setup EXE,
#   - the v* tag creates a Release with the CHANGELOG section as its body and
#     GPU-Observe.exe + GPU-Observe-<version>-Setup.exe attached.
param(
    [Parameter(Mandatory = $true)][string]$Repo
)

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

$url = if ($Repo -match '^https?://') { $Repo } else { "https://github.com/$Repo.git" }
$slug = ($url -replace '^https?://github\.com/', '' -replace '\.git$', '')

Write-Host "Publishing to $slug"
Write-Host "Pushing origin/main and every tag (this is where Git Credential Manager asks you to sign in)..."
git remote remove origin 2>$null
git remote add origin $url
git push -u origin main
git push origin --tags

Write-Host ""
Write-Host "Done. CI is building now:"
Write-Host "  actions : https://github.com/$slug/actions"
Write-Host "  releases: https://github.com/$slug/releases"
