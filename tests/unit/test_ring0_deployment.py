"""Runtime deployment checks use the same real ABI as the workstation."""
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.app import config
from iuos.app.container import build_runtime
from iuos.ring0 import RustRing0Bridge, Ring0Error
from tests.fakes.industrial import build_fake_bundle


class DeploymentTests(TestCase):
    def test_gate_path_is_canonical_but_custom_runtime_location_wins(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            gate = root / ".tmp/verify-rust-target/release/iuos_ring0.dll"
            normal = root / ".tmp/rust-target/release/iuos_ring0.dll"
            for path in (gate, normal):
                path.parent.mkdir(parents=True)
                path.touch()
            profile = root / "profile.toml"
            template = (config._ROOT / "iuos.toml.example").read_text()
            alias = gate.parent / ".." / "release" / gate.name
            with patch.object(config, "_ROOT", root), patch.dict(os.environ, IUOS_RING0_DLL=str(alias)):
                for location in (config._RELEASE_DLL.as_posix(), normal.relative_to(root).as_posix()):
                    profile.write_text(template.replace(config._RELEASE_DLL.as_posix(), location))
                    self.assertEqual(config.load_config(profile).ring0_dll, gate)
                profile.write_text(template.replace(config._RELEASE_DLL.as_posix(), "custom.dll"))
                self.assertEqual(config.load_config(profile).ring0_dll, root / "custom.dll")

    def test_incompatible_library_rejected_before_creating_or_migrating_history(self):
        from dataclasses import replace
        with TemporaryDirectory() as tmp:
            cfg = replace(config.load_config(config._ROOT / "iuos.toml.example"), state_dir=Path(tmp) / "untouched")
            with patch.object(RustRing0Bridge, "_native", side_effect=Ring0Error("unknown variant state.bind")):
                with self.assertRaisesRegex(Ring0Error, "build_ring0"):
                    build_runtime(cfg, adapters=build_fake_bundle())
            self.assertFalse(cfg.state_dir.exists())

    def test_probe_checks_ack_and_uses_a_disposable_authority(self):
        original = RustRing0Bridge._native
        observed = []

        def track(instance, operation, **kwargs):
            observed.append(operation)
            return original(instance, operation, **kwargs)

        with patch.object(RustRing0Bridge, "_native", track), RustRing0Bridge() as ring:
            self.assertEqual(observed, ["state.bind", "state.ack"])
            self.assertEqual(ring.lease_status(), ())
            self.assertEqual(ring.acquire_leases("independent", ["resource"], 10).epoch, 1)

    def test_failed_probe_never_replaces_installed_dll(self):
        from scripts.build_ring0 import DLL_PATH, publish
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = root / DLL_PATH
            installed.parent.mkdir(parents=True)
            installed.write_bytes(b"installed")
            candidate = root / "candidate.dll"
            candidate.write_bytes(b"candidate")
            with patch("scripts.build_ring0.subprocess.run", side_effect=subprocess.CalledProcessError(1, "probe")):
                with self.assertRaises(subprocess.CalledProcessError):
                    publish(root, candidate)
            self.assertEqual(installed.read_bytes(), b"installed")
            self.assertEqual(list(installed.parent.iterdir()), [installed])
