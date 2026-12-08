# Windows packaging notes. This script does not install PyInstaller, Cargo, or NSIS globally.
# If a tool is missing it says so and exits. It does not claim an installer was produced.
$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$Backend = Join-Path $Root "backend"
Set-Location $Backend
if (-not (Test-Path ".venv\Scripts\python.exe")) {
  python -m venv .venv
  .\.venv\Scripts\python.exe -m pip install -r requirements.txt
}
$pyi = Join-Path $Backend ".venv\Scripts\pyinstaller.exe"
if (-not (Test-Path $pyi)) {
  Write-Host "PyInstaller is not installed in backend\.venv. No exe was built. Install it into that venv yourself if you want to run backend\pyinstaller.spec."
  exit 1
}
& $pyi --noconfirm pyinstaller.spec
$cargo = Get-Command cargo -ErrorAction SilentlyContinue
if (-not $cargo) {
  Write-Host "cargo is not on PATH. The Tauri sidecar was not compiled. See src-tauri\README.md and https://v2.tauri.app/develop/sidecar/."
  exit 1
}
Set-Location (Join-Path $Root "src-tauri")
cargo tauri build
if ($LASTEXITCODE -ne 0) {
  Write-Host "Tauri build failed. No NSIS installer was produced."
  exit $LASTEXITCODE
}
