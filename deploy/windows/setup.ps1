$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
Push-Location $projectRoot
try {
    if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
        python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
    }
    $pythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
    & $pythonExe -m pip install -r requirements.lock
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    & $pythonExe -m pip install --no-deps -e .
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    & $pythonExe scripts\download_models.py
    if ($LASTEXITCODE -ne 0) { throw 'Model verification failed.' }
    $delivery = (& $pythonExe -c "from bookdozer.settings import CONFIG; print(CONFIG.get('delivery'))").Trim()
    if ($delivery -eq 'plex') {
        & $pythonExe scripts\configure_plex.py
        if ($LASTEXITCODE -ne 0) { throw 'Plex setup failed.' }
    }
    & (Join-Path $PSScriptRoot 'install-startup.ps1')
} finally {
    Pop-Location
}
