"""Execute the delivered ZIP with no site packages, kernel, PYTHONPATH or repository cwd."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.request import urlopen
from zipfile import ZipFile

from tests.contract.test_southbound_mock_receiver import verify_checksum
from tests.fakes.southbound import adapter


ROOT = Path(__file__).resolve().parents[2]


class StandaloneExport(TestCase):
    def test_export_is_standalone_and_runs_both_commands(self):
        env = {**os.environ, "PYTHONPATH": "", "PYTHONIOENCODING": "utf-8", "PYTHONNOUSERSITE": "1"}
        env.pop("PYTHONHOME", None)
        script = ROOT / "scripts/export_southbound_kit.py"
        # The -S server must terminate with the process handle even under a Windows venv.
        python = sys._base_executable if os.name == "nt" and sys.prefix != sys.base_prefix else sys.executable
        interpreter = os.environ.get("IUOS_KIT_COMPAT_PYTHON", python)
        command = [interpreter, "-S", "-B", "-m", "mock_receiver"]
        with TemporaryDirectory(prefix="iuos-export-") as temp:
            cwd = Path(temp)
            options = dict(cwd=cwd, env=env, encoding="utf-8", capture_output=True, timeout=45)
            subprocess.run([sys.executable, str(script)], check=True, **options)
            with ZipFile(ROOT / ".tmp/dist/iuos-southbound-kit-v1.zip") as z:
                self.assertIsNone(z.testzip())
                required = {"PROTOCOL_V1.md", "README.md", "schemas/protocol_v1.json", "examples/automotive.json",
                            "examples/assembly.json", "examples/push.json", "mock_receiver/__main__.py"}
                self.assertTrue(required <= set(z.namelist()))
                self.assertFalse(any("__pycache__" in n or n.startswith(("kernel/", "tests/", "southbound_bridge/"))
                                     for n in z.namelist()))
                z.extractall(cwd)
            isolation = "from importlib.util import find_spec; assert not any(find_spec(n) for n in ('iuos','z3','ortools'))"
            subprocess.run([interpreter, "-S", "-c", isolation], check=True, **options)
            self.check_serve(command, cwd, env)
            for fault in (None, "clock"):
                with self.subTest(fault=fault), adapter(fault) as peer:
                    env.update(IUOS_TEST_FIXTURE_URL=peer.url, IUOS_TEST_FIXTURE_KEY=peer.token)
                    witness = str(ROOT / "tests/fakes/automotive_emitter/cli_witness.py")
                    proc = subprocess.run([*command, "verify", "--adapter-url", peer.url, "--witness-file", witness,
                                           "--output", "out.json"], **options)
                    self.assertEqual(proc.returncode, int(fault is not None), proc.stdout + proc.stderr)
                    report = json.loads((cwd / "out.json").read_text(encoding="utf-8"))
                    if fault:
                        self.assertNotIn("sha256", report)
                    else:
                        self.assertEqual(report["sha256"], verify_checksum(report))
                        self.assertEqual([r["status"] for r in report["gates"]], ["PASS"] * 6)

    def check_serve(self, command, cwd, env):
        with subprocess.Popen([*command, "serve", "--port", "0"], cwd=cwd, env=env, encoding="utf-8",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc, ThreadPoolExecutor(1) as pool:
            try:
                url = pool.submit(proc.stdout.readline).result(timeout=12).strip()
                self.assertTrue(url.startswith("http://127.0.0.1:"), url)
                for asset in ("/", "/dashboard.js", "/dashboard.css"):
                    with urlopen(url + asset, timeout=4) as reply:
                        self.assertEqual(reply.status, 200)
                        self.assertTrue(reply.read())
            finally:
                proc.terminate()
                proc.wait(8)
