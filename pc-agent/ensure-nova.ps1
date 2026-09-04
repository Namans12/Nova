$ErrorActionPreference = 'Stop'

$taskName = 'NOVA Voice Agent'
$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$supervisorLogPath = Join-Path $agentDir 'supervisor.log'

function Write-WatchdogLog([string] $message) {
    try {
        Add-Content -LiteralPath $supervisorLogPath -Value (
            "{0} INFO NOVA watchdog: {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss,fff'), $message
        )
    } catch { }
}

# Do nothing while the gate is live. This makes each normal watchdog run a
# cheap local check and avoids creating a second NOVA process.
$gate = Get-NetTCPConnection -LocalPort 8790 -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalAddress -in @('127.0.0.1', '::1') } |
    Select-Object -First 1
if ($gate) {
    exit 0
}

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
$info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop

# Provider startup can take a couple of minutes on this PC. Do not fight a
# genuine fresh start before it has a chance to bind the gate.
if ($task.State -eq 'Running' -and $info.LastRunTime -gt (Get-Date).AddMinutes(-4)) {
    exit 0
}

# Never stop/restart a task that Task Scheduler reports as Running. Provider
# startup can legitimately take several minutes, and racing that startup was
# the source of the repeated wrapper/cmd popups and port collisions. The
# primary supervisor already restarts its own Python child after a real exit;
# the watchdog only recovers a task that is actually Ready/Stopped.
if ($task.State -eq 'Running') {
    Write-WatchdogLog 'gate absent but primary task is still Running; left it alone'
    exit 0
}

Start-ScheduledTask -TaskName $taskName -ErrorAction Stop
Write-WatchdogLog 'started primary task because it was not Running and the local gate was absent'
