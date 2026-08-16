$ErrorActionPreference = 'Stop'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $agentDir '.venv\Scripts\python.exe'
$startScript = Join-Path $agentDir 'start-nova.ps1'
$taskName = 'NOVA Voice Agent'

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "NOVA virtual environment is missing: $pythonExe"
}

if (-not (Test-Path -LiteralPath $startScript)) {
    throw "NOVA start script is missing: $startScript"
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoLogo -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$startScript`"" `
    -WorkingDirectory $agentDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "Installed $taskName for the current Windows user. It starts NOVA (via start-nova.ps1) at logon, restarts it after failures, and logs output to agent.log/agent-error.log."
