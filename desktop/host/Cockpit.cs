using System;
using System.Drawing;
using System.IO;
using System.Runtime.CompilerServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static partial class Program
{
    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunWindow()
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Exception startupError = null;
        using (var icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath))
        using (var form = new Form {
            Text = "IUOS · 工业泛在操作系统", ClientSize = new Size(1360, 850),
            MinimumSize = new Size(720, 520), Icon = icon, BackColor = Color.FromArgb(18, 18, 18)
        })
        using (var view = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.FromArgb(18, 18, 18) })
        {
            form.Controls.Add(view);
            form.FormClosed += (sender, e) => StopChildren();
            form.Shown += async (sender, e) => {
                try { await LoadCockpit(view); }
                catch (Exception error) {
                    if (form.IsDisposed) return;
                    startupError = error;
                    form.Close();
                }
            };
            Application.Run(form);
        }
        if (startupError != null) throw new InvalidOperationException(
            "Could not initialize the WebView2 cockpit (0x" + startupError.HResult.ToString("X8") + ").", startupError);
    }

    private static async Task LoadCockpit(WebView2 view)
    {
        var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(root, ".tmp", "webview2-profile"));
        if (view.IsDisposed) return;
        await view.EnsureCoreWebView2Async(environment);
        if (view.IsDisposed) return;
        var web = view.CoreWebView2;
        web.Settings.AreBrowserAcceleratorKeysEnabled = false;
        web.Settings.AreDevToolsEnabled = false;
        web.Settings.AreDefaultContextMenusEnabled = false;
        web.Settings.AreHostObjectsAllowed = false;
        web.Settings.IsWebMessageEnabled = false;
        web.NewWindowRequested += (sender, e) => e.Handled = true;

        // Serve only the embedded document in memory. A real loopback origin keeps SSE and REST on the kernel's HTTP stack.
        string page = kernelUrl + "/__iuos_desktop__/" + Guid.NewGuid().ToString("N");
        web.NavigationStarting += (sender, e) => e.Cancel = e.Uri != page;
        web.FrameNavigationStarting += (sender, e) => e.Cancel = true;
        web.AddWebResourceRequestedFilter(page, CoreWebView2WebResourceContext.Document,
                                          CoreWebView2WebResourceRequestSourceKinds.Document);
        web.WebResourceRequested += (sender, e) => {
            if (e.Request.Uri != page || e.Request.Method != "GET") return;
            var body = new MemoryStream(Encoding.UTF8.GetBytes(CockpitHtml()), false);
            e.Response = environment.CreateWebResourceResponse(body, 200, "OK",
                "Content-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\nX-Frame-Options: DENY");
        };
        web.Navigate(page);
    }

    private static string ScriptString(string value)
    {
        return Quote(value.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("<", "\\u003c")
            .Replace("\r", "\\r").Replace("\n", "\\n").Replace("\u2028", "\\u2028").Replace("\u2029", "\\u2029"));
    }

    private static string CockpitHtml()
    {
        string script = "window.__IUOS_BOOT__ = { kernelUrl: " + ScriptString(kernelUrl) +
            ", workspaceRoot: " + ScriptString(root) + ", approvalToken: " + ScriptString(approvalToken) +
            " }; document.currentScript.remove();";
        string hash;
        using (var sha = SHA256.Create()) hash = Convert.ToBase64String(sha.ComputeHash(Encoding.UTF8.GetBytes(script)));
        using (var reader = new StreamReader(Embedded.GetManifestResourceStream("IUOS.EmbeddedUI.html")))
            return reader.ReadToEnd().Replace("; style-src", " 'sha256-" + hash + "'; style-src")
                .Replace("name=\"iuos-spindle-limit\" content=\"78\"", "name=\"iuos-spindle-limit\" content=" + Quote(spindleLimit))
                .Replace("<!-- IUOS_BOOT -->", "<script>" + script + "</script>");
    }
}
