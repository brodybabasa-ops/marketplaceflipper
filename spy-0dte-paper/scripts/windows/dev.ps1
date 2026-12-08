# Local Windows browser dev. Installs into this repo's venv and node_modules only.
$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$Backend = Join-Path $Root "backend"
$Frontend = Join-Path $Root "frontend"
Set-Location $Backend
if (-not (Test-Path ".venv\Scripts\python.exe")) {
  python -m venv .venv
  .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
}
if (-not (Test-Path (Join-Path $Frontend "node_modules"))) {
  Set-Location $Frontend
  npm ci
  Set-Location $Backend
}
$api = Start-Process -FilePath ".\.venv\Scripts\python.exe" -ArgumentList "-m","uvicorn","app.main:app","--host","127.0.0.1","--port","8000" -PassThru -WorkingDirectory $Backend
try {
  Set-Location $Frontend
  npm run dev -- --host 127.0.0.1 --port 5173
} finally {
  if ($api -and -not $api.HasExited) { Stop-Process -Id $api.Id }
}
