"""Private profiles and Rust toolchains must be selected without machine-specific fallbacks."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deploy.bootstrap.seed_config import load_seed_config
from iuos.app.config import load_config, read_adapter_credentials
from scripts.build_ring0 import offline_cargo, release_build_command


ROOT = Path(__file__).resolve().parents[2]


class ProfileTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for name in list(os.environ):
            if name.startswith("IUOS_"):
                del os.environ[name]
        self.toml = self.root / "iuos.toml"
        self.template = (ROOT / "iuos.toml.example").read_text(encoding="utf-8").replace(
            "http://127.0.0.1:18080", "https://a.invalid")
        self.toml.write_text(self.template, encoding="utf-8")
        self.local = self.root / ".tmp/native/connections.json"
        self.local.parent.mkdir(parents=True)
        self.save(self.local, "b", "private-b")

    @staticmethod
    def save(path, site, key):
        path.write_text(json.dumps({"erpnext": {"base_url": f"https://{site}.invalid", "api_key": key}}),
                        encoding="utf-8")

    def test_explicit_file_priority_is_shared_by_kernel_and_seed(self):
        os.environ["IUOS_CONNECTIONS_FILE"] = "env.json"
        self.save(self.root / "env.json", "a", "private-env")
        self.save(self.root / "selected.json", "a", "private-toml")
        for key in ("private-env", "private-toml"):
            self.assertEqual(read_adapter_credentials(load_config(self.toml)), {"IUOS_ERPNEXT_API_KEY": key})
            self.assertEqual(load_seed_config(self.toml)[1]["erpnext"]["api_key"], key)
            self.toml.write_text(self.template.replace('[runtime]', '[runtime]\nconnections_file = "selected.json"'),
                                 encoding="utf-8")
        os.environ["IUOS_ERPNEXT_API_KEY"] = "manual"
        self.assertEqual(load_seed_config(self.toml)[1]["erpnext"]["api_key"], "manual")

    def test_default_skips_wrong_site_and_rejects_shared_fallback_names(self):
        self.assertEqual(read_adapter_credentials(load_config(self.toml)), {})
        self.save(self.local, "a", "private-a")
        self.toml.write_text(self.template.replace("IUOS_FREPPLE_PASSWORD", "IUOS_ERPNEXT_API_KEY"), encoding="utf-8")
        with self.assertRaises(ValueError):
            read_adapter_credentials(load_config(self.toml))

    def test_explicit_bad_profile_never_falls_through_to_default(self):
        self.save(self.local, "a", "private-a")
        os.environ["IUOS_CONNECTIONS_FILE"] = "explicit.json"
        selected = self.root / "explicit.json"
        for content in (None, "private-b", "[]", "{}", '{"erpnext":{"base_url":"https://b.invalid"}}'):
            if content is not None:
                selected.write_text(content, encoding="utf-8")
            for read in (lambda: read_adapter_credentials(load_config(self.toml)), lambda: load_seed_config(self.toml)):
                with self.assertRaisesRegex(ValueError, "connections") as error:
                    read()
                self.assertNotIn("private", str(error.exception))

    def test_launcher_preflights_explicit_file_without_exporting_secrets(self):
        shutil.copyfile(ROOT / "start-iuos.ps1", self.root / "start-iuos.ps1")
        shutil.copytree(ROOT / "kernel/iuos", self.root / "kernel/iuos", ignore=shutil.ignore_patterns("__pycache__"))
        scenarios = self.root / "deploy/scenarios"
        scenarios.mkdir(parents=True)
        for name in ("flow_columns.json", "shift_protocol.json"):
            shutil.copyfile(ROOT / "deploy/scenarios" / name, scenarios / name)
        os.environ["IUOS_PYTHON"] = sys.executable
        script = "& ./start-iuos.ps1 -SkipDocker -NoDesktop; if ($env:IUOS_ERPNEXT_API_KEY) { exit 19 }; exit $LASTEXITCODE"
        for name, code in (("", 0), ("bad.json", 1), ("ok.json", 0)):
            if name:
                os.environ["IUOS_CONNECTIONS_FILE"] = name
                self.save(self.root / name, "a" if name == "ok.json" else "b", "private-profile")
            result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                                    cwd=self.root, capture_output=True, timeout=30)
            output = result.stdout + result.stderr
            self.assertNotIn(b"private-", output)
            self.assertEqual(result.returncode, code)
            if code:
                self.assertIn(b"connections", output)


class CargoTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_path_uses_the_callers_homes(self):
        cargo = self.root / "cargo.exe"
        cargo.touch()
        with patch.dict(os.environ, clear=True, PATH=str(self.root), CARGO_HOME="custom", RUSTUP_HOME="tools"):
            command, env = offline_cargo(self.root)
            self.assertEqual(Path(command), cargo)
            self.assertEqual((env["CARGO_HOME"], env["RUSTUP_HOME"]), ("custom", "tools"))

    def test_explicit_cache_overrides_path_and_homes(self):
        cargo = self.root / "cargo/bin/cargo.exe"
        cargo.parent.mkdir(parents=True)
        cargo.touch()
        (self.root / "rustup").mkdir()
        with patch.dict(os.environ, IUOS_RUST_CACHE=str(self.root), CARGO_HOME="old", RUSTUP_HOME="old"):
            command, env = offline_cargo(self.root)
        self.assertEqual(Path(command), cargo)
        self.assertEqual(Path(env["CARGO_HOME"]), self.root / "cargo")
        self.assertEqual(Path(env["RUSTUP_HOME"]), self.root / "rustup")
        self.assertEqual(Path(env["PATH"].split(os.pathsep)[0]), cargo.parent)

    def test_invalid_cache_never_uses_path(self):
        (self.root / "cargo.exe").touch()
        with patch.dict(os.environ, PATH=str(self.root), IUOS_RUST_CACHE=str(self.root)):
            with self.assertRaisesRegex(SystemExit, "IUOS_RUST_CACHE"):
                offline_cargo(self.root)
            (self.root / "cargo/bin").mkdir(parents=True)
            (self.root / "cargo/bin/cargo.exe").touch()
            with self.assertRaisesRegex(SystemExit, "IUOS_RUST_CACHE"):
                offline_cargo(self.root)

    def test_empty_home_cannot_fetch_missing_locked_dependencies(self):
        cargo, env = offline_cargo(self.root)
        env["CARGO_HOME"] = str(self.root / "empty")
        crate = self.root / "crates/iuos-ring0"
        (crate / "src").mkdir(parents=True)
        (crate / "src/lib.rs").touch()
        for name in ("Cargo.toml", "Cargo.lock", "crates/iuos-ring0/Cargo.toml"):
            shutil.copyfile(ROOT / name, self.root / name)
        command = release_build_command(cargo)
        self.assertIn("--offline", command)
        self.assertIn("--locked", command)
        result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"no matching package", result.stderr)
