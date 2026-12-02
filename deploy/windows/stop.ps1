$ErrorActionPreference = 'Stop'
$taskName = 'Bookdozer Audiobook Factory'
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Disable-ScheduledTask -TaskName $taskName | Out-Null
}
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" |
    Where-Object { ($_.CommandLine -like '*-m bookdozer serve*' -and $_.ExecutablePath -like ($projectRoot + '*')) -or $_.CommandLine -like ('*' + (Join-Path $projectRoot 'run.py') + '*') } |
    ForEach-Object {
        if (Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue) {
            & taskkill.exe /PID $_.ProcessId /T /F | Out-Null
        }
    }
Write-Output 'Bookdozer stopped. Conversion progress is retained. Run install-startup.ps1 to resume.'
