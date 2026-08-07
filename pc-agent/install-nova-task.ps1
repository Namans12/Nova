$ErrorActionPreference = 'Stop'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $agentDir '.venv\Scripts\python.exe'
$taskName = 'NOVA Voice Agent'

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "NOVA virtual environment is missing: $pythonExe"
}

$action = New-ScheduledTaskAction -Execute $pythonExe -Argument '-m voice_pc_agent' -WorkingDirectory $agentDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "Installed $taskName for the current Windows user. It starts NOVA at logon and restarts it after failures."
