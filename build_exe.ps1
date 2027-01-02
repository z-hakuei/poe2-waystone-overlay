$ErrorActionPreference = "Stop"
$appDir = $PSScriptRoot
$workspace = Split-Path -Parent (Split-Path -Parent $appDir)
$python = Join-Path $workspace ".buildenv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Build Python not found: $python" }
Push-Location $appDir
try {
    # Build the small C# WebView2 login host.  It lives in ./login_host/lib
    # (Microsoft.Web.WebView2 1.0.4402.50, net462 + x64 native loader).
    $loginDir = Join-Path $appDir "login_host"
    $loginBin = Join-Path $loginDir "bin"
    $loginLib = Join-Path $loginDir "lib"
    $csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    if (-not (Test-Path $csc)) { throw "C# compiler not found: $csc" }
    New-Item -ItemType Directory -Force -Path $loginBin | Out-Null
    & $csc /nologo /target:winexe /platform:x64 `
        "/out:$loginBin\WaystoneLogin.exe" `
        /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Net.Http.dll `
        "/r:$loginLib\Microsoft.Web.WebView2.Core.dll" `
        "/r:$loginLib\Microsoft.Web.WebView2.WinForms.dll" `
        (Join-Path $loginDir "WaystoneLogin.cs")
    if ($LASTEXITCODE -ne 0) { throw "WebView2 login host build failed: $LASTEXITCODE" }
    Copy-Item (Join-Path $loginLib "Microsoft.Web.WebView2.Core.dll"),
              (Join-Path $loginLib "Microsoft.Web.WebView2.WinForms.dll"),
              (Join-Path $loginLib "WebView2Loader.dll"),
              (Join-Path $loginLib "WEBVIEW2_LICENSE.txt") $loginBin -Force

    & $python -m PyInstaller --noconfirm --clean --onedir --windowed `
        --name WaystoneOverlay `
        --icon (Join-Path $appDir "assets\waystone-app-icon.ico") `
        --distpath (Join-Path $appDir "dist") `
        --workpath (Join-Path $appDir "build") `
        --specpath (Join-Path $appDir "build") `
        (Join-Path $appDir "waystone_overlay.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed: $LASTEXITCODE" }
    $dist = Join-Path $appDir "dist\WaystoneOverlay"
    Copy-Item (Join-Path $loginBin "*") $dist -Force
    $assets = Join-Path $appDir "assets"
    if (Test-Path $assets) {
        Copy-Item (Join-Path $assets "*") $dist -Force
        $distAssets = Join-Path $dist "assets"
        New-Item -ItemType Directory -Force -Path $distAssets | Out-Null
        Copy-Item (Join-Path $assets "*") $distAssets -Force
    }
    if (-not (Test-Path (Join-Path $dist "WaystoneLogin.exe"))) { throw "WaystoneLogin.exe missing from dist" }
    if (-not (Test-Path (Join-Path $dist "waystone-calibration-guide.png"))) { throw "waystone-calibration-guide.png missing from dist" }
    if (-not (Test-Path (Join-Path $dist "waystone-chime.wav"))) { throw "waystone-chime.wav missing from dist" }
    Write-Host "Built: $(Join-Path $appDir 'dist\WaystoneOverlay\WaystoneOverlay.exe')"
} finally {
    Pop-Location
}
