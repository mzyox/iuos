"""Bundle the cockpit and compile a single x64 Windows desktop executable."""

import os
from pathlib import Path
import subprocess
from uuid import uuid4


VENDOR_RESOURCES = {
    "Microsoft.Web.WebView2.Core.dll": "IUOS.Core.dll",
    "Microsoft.Web.WebView2.WinForms.dll": "IUOS.WinForms.dll",
    "WebView2Loader.dll": "IUOS.WebView2Loader.dll",
}


def main() -> None:
    root = next(parent for parent in Path(__file__).resolve().parents if (parent / "iuos.toml.example").is_file())
    subprocess.run(["node", "desktop/ui/build.mjs"], cwd=root, check=True)
    ui = root / "desktop/ui/dist/index.html"
    if not ui.is_file() or not ui.stat().st_size:
        raise SystemExit("The cockpit build did not produce desktop/ui/dist/index.html.")

    host = root / "desktop/host"
    vendor = host / "vendor/webview2"
    compiler = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        raise SystemExit(f"C# compiler not found at {compiler}.")
    output = root / "IUOS.exe"
    scratch = root / ".tmp/desktop-build"
    scratch.mkdir(parents=True, exist_ok=True)
    candidate = scratch / f"IUOS-{uuid4().hex}.exe"
    command = [
        str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/langversion:5", "/codepage:65001", "/optimize+",
        f"/out:{candidate}", f"/win32manifest:{host / 'app.manifest'}", f"/win32icon:{host / 'iuos.ico'}",
        "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll", "/reference:System.Web.Extensions.dll",
        f"/resource:{ui},IUOS.EmbeddedUI.html",
    ]
    for filename, resource in VENDOR_RESOURCES.items():
        path = vendor / filename
        if not path.is_file():
            raise SystemExit(f"WebView2 vendor asset not found at {path}.")
        command.append(f"/resource:{path},{resource}")
        if filename != "WebView2Loader.dll":
            command.append(f"/reference:{path}")
    command.extend(str(source) for source in sorted(host.glob("*.cs")))
    env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch))
    try:
        subprocess.run(command, cwd=root, env=env, check=True)
        candidate.replace(output)
    finally:
        candidate.unlink(missing_ok=True)
    print(f"Built {output} ({output.stat().st_size:,} bytes).")


if __name__ == "__main__":
    main()
