using System.ComponentModel;
using System.Diagnostics;
using System.IO;

namespace ShadowWhispr.Services;

internal sealed record SpeechGpuOption(string Id, string Name)
{
    public static SpeechGpuOption Automatic { get; } = new("auto", "Automatic");
}

internal static class SpeechGpuDiscovery
{
    public static async Task<IReadOnlyList<SpeechGpuOption>> ListAsync(CancellationToken cancellationToken)
    {
        var nvidiaSmi = Path.Combine(Environment.SystemDirectory, "nvidia-smi.exe");
        if (!File.Exists(nvidiaSmi))
            nvidiaSmi = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe");
        if (!File.Exists(nvidiaSmi)) return [];

        using var process = new Process
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = nvidiaSmi,
                Arguments = "--query-gpu=index,uuid,name --format=csv,noheader",
                UseShellExecute = false,
                RedirectStandardOutput = true,
                CreateNoWindow = true
            }
        };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(TimeSpan.FromSeconds(4));

        try
        {
            if (!process.Start()) return [];
            var output = await process.StandardOutput.ReadToEndAsync(timeout.Token);
            await process.WaitForExitAsync(timeout.Token);
            return process.ExitCode == 0 ? Parse(output) : [];
        }
        catch (OperationCanceledException)
        {
            try { process.Kill(); }
            catch (Exception ex) when (ex is InvalidOperationException or Win32Exception) { }
            return [];
        }
        catch (Win32Exception exception)
        {
            AppLog.Write("Could not list NVIDIA GPUs", exception);
            return [];
        }
    }

    internal static IReadOnlyList<SpeechGpuOption> Parse(string output)
    {
        var options = new List<SpeechGpuOption>();
        foreach (var line in output.Split('\n'))
        {
            var fields = line.Split(',', 3, StringSplitOptions.TrimEntries);
            if (fields.Length != 3 || !int.TryParse(fields[0], out var index) ||
                !fields[1].StartsWith("GPU-", StringComparison.OrdinalIgnoreCase) ||
                !Guid.TryParseExact(fields[1].AsSpan(4), "D", out _) ||
                fields[2].Length == 0)
                continue;

            options.Add(new SpeechGpuOption(fields[1], $"{fields[2]} (GPU {index})"));
        }
        return options;
    }
}
