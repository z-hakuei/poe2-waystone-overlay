$ErrorActionPreference = "Stop"
$appDir = $PSScriptRoot
$workspace = Split-Path -Parent (Split-Path -Parent $appDir)
$python = Join-Path $workspace ".buildenv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Build Python not found: $python" }
Push-Location $appDir
try {
    & $python -m PyInstaller --noconfirm --clean --onedir --windowed `
        --name WaystoneOverlay `
        --distpath (Join-Path $appDir "dist") `
        --workpath (Join-Path $appDir "build") `
        --specpath (Join-Path $appDir "build") `
        (Join-Path $appDir "waystone_overlay.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed: $LASTEXITCODE" }
    Write-Host "Built: $(Join-Path $appDir 'dist\WaystoneOverlay\WaystoneOverlay.exe')"
} finally {
    Pop-Location
}
