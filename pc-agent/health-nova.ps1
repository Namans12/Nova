$ErrorActionPreference = 'SilentlyContinue'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$envFile = Join-Path $agentDir '.env'
$workerHost = $null
$workerHealth = $false

$workerLine = Get-Content -LiteralPath $envFile | Where-Object { $_ -like 'WORKER_WS_URL=*' } | Select-Object -First 1
if ($workerLine) {
    try {
        $workerUri = [Uri]$workerLine.Substring('WORKER_WS_URL='.Length)
        $workerHost = $workerUri.Host
        $health = Invoke-RestMethod -Uri ("https://{0}/health" -f $workerHost) -TimeoutSec 5
        $workerHealth = $health.ok -eq $true
    } catch {
        $workerHealth = $false
    }
}

$task = Get-ScheduledTask -TaskName 'NOVA Voice Agent'
$taskInfo = Get-ScheduledTaskInfo -TaskName 'NOVA Voice Agent'
$agentProcess = Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -like '*pc-agent\.venv\Scripts\python.exe*' -and
    $_.CommandLine -like '*-m voice_pc_agent*'
} | Select-Object -First 1
$gate = Test-NetConnection -ComputerName '127.0.0.1' -Port 8790 -WarningAction SilentlyContinue
$lastConnected = Select-String -LiteralPath (Join-Path $agentDir 'agent-error.log') -Pattern 'Connected to command relay' |
    Select-Object -Last 1

$taskOperational = ($null -ne $task -and ($task.State -eq 'Running' -or
    ($task.State -eq 'Ready' -and $taskInfo.LastTaskResult -eq 0)))
$healthy = ($taskOperational -and $null -ne $agentProcess -and
    $gate.TcpTestSucceeded -eq $true -and $workerHealth)

[pscustomobject]@{
    healthy = $healthy
    worker = if ($workerHealth) { 'ok' } else { 'unreachable' }
    workerHost = $workerHost
    scheduledTask = if ($task) { $task.State.ToString() } else { 'missing' }
    lastTaskResult = if ($taskInfo) { $taskInfo.LastTaskResult } else { $null }
    agentProcessId = if ($agentProcess) { [int]$agentProcess.ProcessId } else { $null }
    gate8790 = [bool]$gate.TcpTestSucceeded
    lastRelayConnect = if ($lastConnected) { $lastConnected.Line } else { $null }
} | ConvertTo-Json -Depth 3
