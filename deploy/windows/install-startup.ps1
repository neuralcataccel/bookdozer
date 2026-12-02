$ErrorActionPreference = 'Stop'
$taskName = 'Bookdozer Audiobook Factory'
$launchFile = Join-Path $PSScriptRoot 'launch.ps1'
# Before the package layout, launch.ps1 lived at the repository root; that task may be upgraded in place.
$legacyLaunchFile = Join-Path (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path 'launch.ps1'
$existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existingTask -and ($existingTask.Actions.Arguments -notlike ('*' + $launchFile + '*')) -and ($existingTask.Actions.Arguments -notlike ('*"' + $legacyLaunchFile + '"*'))) {
    throw 'A different task already uses this name. It was not changed.'
}
$taskUserName = [Security.Principal.WindowsIdentity]::GetCurrent().Name
# powershell.exe -WindowStyle Hidden still flashes a Windows Terminal window every run (WT is the
# default terminal). Optionally set BOOKDOZER_RUN_HIDDEN to a GUI-subsystem launcher that starts
# PowerShell with no window; it is invoked as: <launcher> "<path to launch.ps1>".
$runHidden = $env:BOOKDOZER_RUN_HIDDEN
if ($runHidden -and (Test-Path $runHidden)) {
    $action = New-ScheduledTaskAction -Execute $runHidden -Argument ('"' + $launchFile + '"')
} else {
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $launchFile + '"')
}
$triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $taskUserName),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5))
)
$principal = New-ScheduledTaskPrincipal -UserId $taskUserName -LogonType Interactive -RunLevel Limited
$taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Principal $principal -Settings $taskSettings -Description 'Starts the private Bookdozer service at sign-in and checks it every five minutes.' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Output 'Bookdozer starts at sign-in and is checked every five minutes while you are signed in.'
