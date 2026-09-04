$ErrorActionPreference = 'Stop'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $agentDir '.venv\Scripts\python.exe'
$launcherExe = Join-Path $agentDir 'launcher\NovaLauncher.exe'
$startScript = Join-Path $agentDir 'start-nova.ps1'
$taskName = 'NOVA Voice Agent'

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "NOVA virtual environment is missing: $pythonExe"
}

if (-not (Test-Path -LiteralPath $launcherExe)) {
    throw "NOVA GUI launcher is missing: $launcherExe. Build it with dotnet publish first."
}

if (-not (Test-Path -LiteralPath $startScript)) {
    throw "NOVA start script is missing: $startScript"
}

$action = New-ScheduledTaskAction -Execute $launcherExe -WorkingDirectory $agentDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
# NOVA owns a fixed local port (8790). Parallel supervisors race for that
# port after a restart and make the Worker see the PC as offline. One healthy
# instance is always the intended topology.
$settings.MultipleInstances = 'IgnoreNew'
$settings.Hidden = $true

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

# The ScheduledTasks cmdlet exposes a Hidden property, but on some Windows
# builds it silently drops that field when registering a task from objects.
# Round-trip the XML once so the scheduler itself, not just PowerShell's
# launcher arguments, knows this is a background task.
$taskXml = Export-ScheduledTask -TaskName $taskName
if ($taskXml -notmatch '<Hidden>') {
    $taskXml = $taskXml.Replace('<Settings>', '<Settings><Hidden>true</Hidden>')
    Register-ScheduledTask -TaskName $taskName -Xml $taskXml -Force | Out-Null
}

# Task Scheduler occasionally marks a task Ready after a native child is
# forcibly terminated (for example while Windows is closing an audio/window
# handle). A small, separate watchdog gives NOVA a second recovery path: it
# starts the primary task whenever the authenticated local gate is absent.
$watchdogScript = Join-Path $agentDir 'ensure-nova.ps1'
$watchdogAction = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoLogo -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$watchdogScript`"" `
    -WorkingDirectory $agentDir
$watchdogTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 2) `
    -RepetitionDuration (New-TimeSpan -Days 365)
$watchdogSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd -ExecutionTimeLimit (New-TimeSpan -Minutes 1)
$watchdogSettings.MultipleInstances = 'IgnoreNew'
$watchdogSettings.Hidden = $true
Register-ScheduledTask -TaskName 'NOVA Voice Agent Watchdog' -Action $watchdogAction -Trigger $watchdogTrigger -Principal $principal -Settings $watchdogSettings -Force | Out-Null
$watchdogXml = Export-ScheduledTask -TaskName 'NOVA Voice Agent Watchdog'
if ($watchdogXml -notmatch '<Hidden>') {
    $watchdogXml = $watchdogXml.Replace('<Settings>', '<Settings><Hidden>true</Hidden>')
    Register-ScheduledTask -TaskName 'NOVA Voice Agent Watchdog' -Xml $watchdogXml -Force | Out-Null
}

# Automatic watchdog recovery was the source of repeated visible launches
# while the primary task was still warming up or being stopped. Keep the
# definition for diagnostics/manual recovery, but leave it disabled; the
# primary task's bounded RestartOnFailure policy is the only owner of NOVA.
Disable-ScheduledTask -TaskName 'NOVA Voice Agent Watchdog' | Out-Null

Write-Output "Installed $taskName and its watchdog for the current Windows user. NOVA starts at logon, stays single-instance, and the watchdog restores it if the local gate stops."
