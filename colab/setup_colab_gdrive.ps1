<#
.SYNOPSIS
One-shot setup and canary sync for Bookdozer Google Drive + Colab batch runs.

1. Ensures rclone remote "gdrive:" exists (opens browser OAuth sign-in once if missing).
2. Uploads non-secret Colab worker code + Bookdozer_Colab_Worker.ipynb to gdrive:${driveFolder}/.
3. Syncs any prepared packets in RUNTIME\data\colab-staging\queue\ (or $env:BOOKDOZER_COLAB_QUEUE) to gdrive:${driveFolder}/queue/.
#>
$ErrorActionPreference = 'Stop'

if (-not (Get-Command rclone -ErrorAction SilentlyContinue)) {
    throw 'rclone is not on PATH. Open a new terminal after winget install Rclone.Rclone.'
}

$remotes = @(rclone listremotes 2>$null)
if ($remotes -notcontains 'gdrive:') {
    Write-Host 'Configuring rclone remote "gdrive:" — sign into your Google AI Ultra account in the browser window that opens...' -ForegroundColor Cyan
    rclone config create gdrive drive scope drive
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$driveFolder = $env:BOOKDOZER_COLAB_DRIVE_FOLDER
if (-not $driveFolder) { $driveFolder = 'BookdozerBatch' }
$packageRoot = Join-Path $repoRoot 'bookdozer'
$helperFiles = @(
    '__init__.py',
    'rule_pauses.py',
    'pause_rules.py',
    'reading_plan.py',
    'abs_metadata.py'
)

Write-Host 'Uploading Colab worker code to gdrive:${driveFolder}/code/...' -ForegroundColor Cyan
rclone copy (Join-Path $packageRoot 'colab_worker.py') 'gdrive:${driveFolder}/code/' --progress
foreach ($file in $helperFiles) {
    rclone copy (Join-Path $packageRoot $file) 'gdrive:${driveFolder}/code/bookdozer/' --progress
}

Write-Host 'Uploading Bookdozer_Colab_Worker.ipynb to gdrive:${driveFolder}/...' -ForegroundColor Cyan
rclone copy (Join-Path $PSScriptRoot 'Bookdozer_Colab_Worker.ipynb') 'gdrive:${driveFolder}/' --progress

$queueDir = $env:BOOKDOZER_COLAB_QUEUE
if (-not $queueDir) {
    Push-Location $repoRoot
    try { $runtime = (& (Join-Path $repoRoot '.venv\Scripts\python.exe') -c 'from bookdozer.settings import RUNTIME; print(RUNTIME)').Trim() } finally { Pop-Location }
    $queueDir = Join-Path $runtime 'data\colab-staging\queue'
}
if (Test-Path $queueDir) {
    $packets = Get-ChildItem -Path $queueDir -Filter 'packet.json.gz' -Recurse
    Write-Host "Syncing $($packets.Count) queued packet(s) to gdrive:${driveFolder}/queue/..." -ForegroundColor Cyan
    rclone copy $queueDir 'gdrive:${driveFolder}/queue/' --progress
} else {
    Write-Host 'No local queue packets found yet. Run python -m bookdozer.colab_packet <BOOK_ID> first.' -ForegroundColor Yellow
}

Write-Host ''
Write-Host 'Ready! Open Google Drive -> $driveFolder -> Bookdozer_Colab_Worker.ipynb in Google Colab (L4 GPU, MAX_BOOKS=1).' -ForegroundColor Green
