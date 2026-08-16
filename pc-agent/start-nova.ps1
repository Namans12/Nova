$ErrorActionPreference = 'Stop'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $agentDir '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "NOVA virtual environment is missing: $pythonExe"
}

Set-Location -LiteralPath $agentDir
$logPath = Join-Path $agentDir 'agent.log'
$errorPath = Join-Path $agentDir 'agent-error.log'

# Keep Python in the foreground and restart it here.  The previous detached
# Start-Process returned immediately, so Task Scheduler supervised only
# PowerShell and could not restart NOVA when the Python child crashed.
# `-Wait` keeps the wrapper attached to the real agent while separate
# redirections prevent a harmless native stderr warning (for example Node's
# punycode warning) from being interpreted as a terminating PowerShell error.
# The loop also covers forced child termination, which Windows Task Scheduler
# reports as 0xFFFFFFFF instead of applying its normal restart policy.
while ($true) {
    $process = Start-Process -FilePath $pythonExe -ArgumentList @('-m', 'voice_pc_agent') `
        -WorkingDirectory $agentDir -WindowStyle Hidden -PassThru -Wait `
        -RedirectStandardOutput $logPath -RedirectStandardError $errorPath
    Add-Content -LiteralPath $errorPath -Value ("{0} WARNING NOVA child exited with code {1}; restarting in 5 seconds" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss,fff'), $process.ExitCode)
    Start-Sleep -Seconds 5
}
