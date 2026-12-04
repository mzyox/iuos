"""Closed policy boundaries when personnel signing is unavailable."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from tests.fakes.industrial import build_fake_bundle


class ApprovalPolicyTests(TestCase):
    def test_composition_rechecks_policy_before_initializing_state(self):
        cfg = load_config("iuos.toml.example")
        with TemporaryDirectory() as tmp:
            for extra in ({"approval_policy": "ed25519"}, {"require_ed25519": True},
                          {"require_ed25519": 0}, {"approval_policy": "unknown"}):
                with self.subTest(extra=extra):
                    raw = dict(cfg.raw_config, runtime=dict(cfg.raw_config["runtime"], **extra))
                    profile = replace(cfg, raw_config=raw, state_dir=Path(tmp) / "state")
                    with self.assertRaisesRegex(ValueError, "policy"):
                        build_runtime(profile, adapters=build_fake_bundle()).close()
                    self.assertFalse(profile.state_dir.exists())
