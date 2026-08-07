$ErrorActionPreference = 'Stop'

$agentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonExe = Join-Path $agentDir '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "NOVA virtual environment is missing: $pythonExe"
}

Set-Location -LiteralPath $agentDir
$logPath = Join-Path $agentDir 'agent.log'
$errorPath = Join-Path $agentDir 'agent-error.log'
Start-Process -FilePath $pythonExe -ArgumentList @('-m', 'voice_pc_agent') `
    -WorkingDirectory $agentDir -WindowStyle Hidden `
    -RedirectStandardOutput $logPath -RedirectStandardError $errorPath | Out-Null
