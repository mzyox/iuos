using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.NetworkInformation;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static partial class Program
{
    private static readonly string UvPython = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
        @"uv\python\cpython-3.13-windows-x86_64-none\python.exe");
    private const string Core = "Microsoft.Web.WebView2.Core", WinForms = "Microsoft.Web.WebView2.WinForms";
    private static readonly Assembly Embedded = typeof(Program).Assembly;
    private static string root, nativeDir, kernelUrl, approvalToken, spindleLimit;
    private static IntPtr childJob;
    private static Process kernel;
    [STAThread]
    private static int Main(string[] args)
    {
        bool smoke = args.Contains("--smoke-check");
        string marker = null;
        AppDomain.CurrentDomain.ProcessExit += (sender, e) => StopChildren();
        try
        {
            root = ResolveRoot();
            string scratch = Directory.CreateDirectory(Path.Combine(root, ".tmp")).FullName;
            if (smoke) File.Delete(marker = Path.Combine(scratch, "desktop-smoke.txt"));
            // --no-dsh remains accepted. The kernel owns the SDK lifecycle.
            InitializeChildJob();
            StartKernel();
            if (!smoke)
            {
                if (!WaitForStatus("/api/v1/approvals", Stopwatch.StartNew(), 250))
                    throw new InvalidOperationException("The IUOS kernel did not start within 15 seconds.");

                PrepareWebView();
                RunWindow();
                return 0;
            }
            SmokeCheck();
            StopChildren();
            File.WriteAllText(marker, "IUOS_DESKTOP_SMOKE_OK" + Environment.NewLine);
            Console.WriteLine("IUOS_DESKTOP_SMOKE_OK");
            return 0;
        }
        catch (Exception error)
        {
            if (smoke)
            {
                if (marker != null) File.WriteAllText(marker, error.Message + Environment.NewLine);
                Console.Error.WriteLine(error.Message);
            }
            else MessageBox.Show(error.Message, "IUOS · 工业泛在操作系统", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        finally { StopChildren(); }
    }

    private static string ResolveRoot()
    {
        string configured = Environment.GetEnvironmentVariable("IUOS_ROOT");
        var candidate = new DirectoryInfo(configured ?? AppDomain.CurrentDomain.BaseDirectory);
        for (; candidate != null; candidate = candidate.Parent)
            if (File.Exists(Path.Combine(candidate.FullName, "iuos.toml.example"))) return candidate.FullName;
        throw new DirectoryNotFoundException("Could not find the IUOS project directory. Set IUOS_ROOT to its path.");
    }

    private static ProcessStartInfo Child(string executable, string arguments)
    {
        var start = new ProcessStartInfo(executable, arguments) {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true
        };
        start.EnvironmentVariables.Remove("IUOS_APPROVAL_TOKEN");
        start.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
        return start;
    }

    private static string Quote(string value) { return "\"" + value + "\""; }
    private static string[] ReadConfig(string python, string config)
    {
        const string code = "import sys,tomllib; c=tomllib.load(open(sys.argv[1],'rb')); r=c['runtime']; " +
            "print(r.get('port',8000),r.get('max_spindle_temp_c',78.0),r.get('host','127.0.0.1'))";
        using (var reader = Process.Start(Child(python, "-c " + Quote(code) + " " + Quote(config))))
        {
            string[] values = reader.StandardOutput.ReadToEnd().Trim().Split(' ');
            reader.WaitForExit();
            if (reader.ExitCode != 0 || values.Length != 3 || values[2] != "127.0.0.1")
                throw new InvalidOperationException("Check iuos.toml. The desktop kernel requires runtime.host = 127.0.0.1.");
            return values;
        }
    }

    private static void StartKernel()
    {
        string python = Environment.GetEnvironmentVariable("IUOS_PYTHON") ?? (File.Exists(UvPython) ? UvPython : "python");
        string config = Path.Combine(root, "iuos.toml");
        if (!File.Exists(config)) config = Path.Combine(root, "iuos.toml.example");
        string[] settings = ReadConfig(python, config);
        int kernelPort = int.Parse(settings[0], CultureInfo.InvariantCulture);
        if (kernelPort < 1 || kernelPort > 65535)
            throw new InvalidOperationException("内核端口必须介于 1 和 65535 之间。");
        if (IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners().Any(endpoint => endpoint.Port == kernelPort))
            throw new InvalidOperationException("The configured kernel port is already in use.");
        spindleLimit = double.Parse(settings[1], CultureInfo.InvariantCulture).ToString("R", CultureInfo.InvariantCulture);
        kernelUrl = "http://127.0.0.1:" + kernelPort;
        var random = new byte[32];
        using (var rng = new RNGCryptoServiceProvider()) rng.GetBytes(random);
        approvalToken = Convert.ToBase64String(random);
        var start = Child(python, "-m iuos.app --config " + Quote(config));
        start.EnvironmentVariables["PYTHONPATH"] = "kernel;.";
        start.EnvironmentVariables["IUOS_APPROVAL_TOKEN"] = approvalToken;
        kernel = Process.Start(start);
        if (!AssignProcessToJobObject(childJob, kernel.Handle))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        kernel.BeginOutputReadLine();
        kernel.BeginErrorReadLine();
    }

    private static void StopChildren()
    {
        var child = Interlocked.Exchange(ref kernel, null);
        if (child != null && !child.HasExited && !string.IsNullOrEmpty(kernelUrl) && !string.IsNullOrEmpty(approvalToken))
        {
            string ignored; Status("/api/v1/shutdown", true, 60000, out ignored, true);
            try { child.WaitForExit(5000); } catch (InvalidOperationException) { }
        }
        var job = Interlocked.Exchange(ref childJob, IntPtr.Zero);
        if (job != IntPtr.Zero) CloseHandle(job);
        Stop(child);
    }

    private static void Stop(Process child)
    {
        if (child == null) return;
        using (child)
        {
            if (child.HasExited) return;
            try { using (var tk = Process.Start(Child(Path.Combine(Environment.SystemDirectory, "taskkill.exe"), "/PID " + child.Id + " /T /F"))) tk.WaitForExit(2000); }
            catch (InvalidOperationException) { } catch (System.ComponentModel.Win32Exception) { }
            try { if (!child.HasExited) { child.Kill(); child.WaitForExit(2000); } } catch (InvalidOperationException) { }
        }
    }
    private static void SmokeCheck()
    {
        var timer = Stopwatch.StartNew(); string body;
        // Probe the listener first because /api/health checks all six plant adapters.
        if (!WaitForStatus("/api/v1/approvals", timer, 250) || !WaitForStatus("/api/health", timer, 15000, true) ||
            Status("/api/v1/approvals/probe/decision", true, 1100, out body) != 401)
            throw new InvalidOperationException("Desktop smoke check failed (health ok=true, approvals list, or token enforcement).");
    }
    private static bool WaitForStatus(string path, Stopwatch timer, int requestTimeout, bool requireHealthy = false)
    {
        while (timer.ElapsedMilliseconds < 15000 && !kernel.HasExited)
        {
            int remaining = Math.Max(1, 15000 - (int)timer.ElapsedMilliseconds); string body;
            if (Status(path, false, Math.Min(remaining, requestTimeout), out body) == 200 &&
                (!requireHealthy || IsHealthy(body))) return true;
            Thread.Sleep(150);
        }
        return false;
    }

    private static bool IsHealthy(string body)
    {
        try
        {
            var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(body);
            object ok, chain;
            return data != null && data.TryGetValue("ok", out ok) && true.Equals(ok) &&
                data.TryGetValue("ring0_chain_valid", out chain) && true.Equals(chain);
        }
        catch (Exception) { return false; }
    }
    private static int Status(string path, bool post, int timeout, out string body, bool auth = false)
    {
        body = "";
        var request = (HttpWebRequest)WebRequest.Create(kernelUrl + path);
        request.Proxy = null; request.AllowAutoRedirect = false; request.Timeout = timeout;
        if (post) { request.Method = "POST"; request.ContentLength = 0; }
        if (auth) request.Headers["X-IUOS-Approval-Token"] = approvalToken;
        try
        {
            using (var response = (HttpWebResponse)request.GetResponse())
            {
                var stream = response.GetResponseStream();
                if (stream != null) using (var reader = new StreamReader(stream)) body = reader.ReadToEnd();
                return (int)response.StatusCode;
            }
        }
        catch (WebException error) { using (var r = error.Response as HttpWebResponse) return r == null ? 0 : (int)r.StatusCode; }
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern bool SetDllDirectory(string path);
    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct IO_COUNTERS
    {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }
    private static void InitializeChildJob()
    {
        childJob = CreateJobObject(IntPtr.Zero, null);
        var limits = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        limits.BasicLimitInformation.LimitFlags = 0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (childJob == IntPtr.Zero || !SetInformationJobObject(childJob, 9, ref limits, // JobObjectExtendedLimitInformation
                (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool SetInformationJobObject(IntPtr job, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits, uint length);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr handle);
    private static void PrepareWebView()
    {
        nativeDir = Path.Combine(root, ".tmp", "webview2-native", Process.GetCurrentProcess().Id.ToString());
        Directory.CreateDirectory(nativeDir);
        Extract("IUOS.Core.dll", Core + ".dll");
        Extract("IUOS.WinForms.dll", WinForms + ".dll");
        Extract("IUOS.WebView2Loader.dll", "WebView2Loader.dll");
        AppDomain.CurrentDomain.AssemblyResolve += (sender, e) => {
            string name = new AssemblyName(e.Name).Name;
            return name == Core || name == WinForms ? Assembly.LoadFrom(Path.Combine(nativeDir, name + ".dll")) : null;
        };
        if (!SetDllDirectory(nativeDir)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    }
    private static void Extract(string resource, string filename)
    {
        using (var input = Embedded.GetManifestResourceStream(resource))
        using (var output = File.Create(Path.Combine(nativeDir, filename))) input.CopyTo(output);
    }
}
