using System.Diagnostics;

// GUI-subsystem launcher: Windows does not allocate a console for this
// executable. It starts the real Python process with CREATE_NO_WINDOW and
// waits for it, so Task Scheduler owns one clean process tree without a
// Windows Terminal/PowerShell/cmd flash.
var launcherDir = AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar);
var agentDir = Directory.GetParent(launcherDir)?.FullName ?? launcherDir;
var python = Path.Combine(agentDir, ".venv", "Scripts", "python.exe");
if (!File.Exists(python))
{
    File.AppendAllText(Path.Combine(agentDir, "agent-error.log"),
        $"{DateTime.Now:yyyy-MM-dd HH:mm:ss,fff} ERROR NOVA launcher: missing {python}{Environment.NewLine}");
    return 2;
}

var psi = new ProcessStartInfo
{
    FileName = python,
    Arguments = "-m voice_pc_agent",
    WorkingDirectory = agentDir,
    UseShellExecute = false,
    CreateNoWindow = true,
};

using var process = Process.Start(psi);
if (process is null)
{
    File.AppendAllText(Path.Combine(agentDir, "agent-error.log"),
        $"{DateTime.Now:yyyy-MM-dd HH:mm:ss,fff} ERROR NOVA launcher: could not start Python{Environment.NewLine}");
    return 3;
}

process.WaitForExit();
return process.ExitCode;
