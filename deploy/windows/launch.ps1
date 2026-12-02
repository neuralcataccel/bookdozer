$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
try {
    $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8787/healthz' -TimeoutSec 4
    if ($health.worker_alive) { exit 0 }
} catch {}
$pythonExe = Join-Path $projectRoot '.venv\Scripts\pythonw.exe'
Start-Process -FilePath $pythonExe -ArgumentList @('-m', 'bookdozer', 'serve') -WorkingDirectory $projectRoot -WindowStyle Hidden
