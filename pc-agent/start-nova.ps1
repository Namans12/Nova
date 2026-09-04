$ErrorActionPreference = 'Stop'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $agentDir '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "NOVA virtual environment is missing: $pythonExe"
}

Set-Location -LiteralPath $agentDir
$logPath = Join-Path $agentDir 'agent.log'
$errorPath = Join-Path $agentDir 'agent-error.log'
$supervisorLogPath = Join-Path $agentDir 'supervisor.log'

try {
    Add-Content -LiteralPath $supervisorLogPath -Value ("{0} INFO Supervisor starting PID {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss,fff'), $PID)
} catch { }

# Task Scheduler can stop this PowerShell wrapper without terminating native
# descendants on Windows. Avoid a broad Win32_Process/WMI scan here: on a
# busy developer machine it can block the wrapper for minutes, leaving the
# task apparently Running while the NOVA gate never starts. The scheduled
# task owns the normal process tree; only terminate stale instances of this
# exact project interpreter, and leave unrelated Python/Node processes alone.
# Do not inspect or kill arbitrary processes at startup. Task Scheduler owns
# this wrapper's process tree; a stale tree is cleaned explicitly by the
# operator's stop/start command. Any automatic process scan can block on
# Windows process metadata and prevent NOVA from ever reaching Python.

# Keep Python as a DIRECT foreground child of this wrapper. Start-Process,
# cmd.exe, and the PowerShell call operator can inherit/allocate a console on
# some Windows builds. ProcessStartInfo lets us set CREATE_NO_WINDOW on the
# actual Python process while still waiting for it in this task's tree.
$exitCode = -1
try {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $pythonExe
    $psi.Arguments = '-m voice_pc_agent'
    $psi.WorkingDirectory = $agentDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $child = New-Object System.Diagnostics.Process
    $child.StartInfo = $psi
    [void]$child.Start()
    $child.WaitForExit()
    $exitCode = $child.ExitCode
    $child.Dispose()
} catch {
    Add-Content -LiteralPath $errorPath -Value ("{0} ERROR NOVA wrapper: {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss,fff'), $_.Exception.Message)
}
Add-Content -LiteralPath $errorPath -Value ("{0} WARNING NOVA child exited with code {1}; no in-process restart will be attempted" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss,fff'), $exitCode)
exit $exitCode
