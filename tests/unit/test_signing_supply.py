"""Offline supply checks must reject an incomplete or substituted Cargo source."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase


class SigningSupplyTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config.toml").write_text(
            '[source.crates-io]\nreplace-with = "local"\n[source.local]\ndirectory = "vendor"\n')
        self.crate = self.root / "vendor/ed25519-dalek-2.2.0"
        self.crate.mkdir(parents=True)
        self.lock = self.root / "Cargo.lock"
        self.lock.write_text('[[package]]\nname="iuos-ring0"\ndependencies=["ed25519-dalek"]\n'
                             '[[package]]\nname="ed25519-dalek"\nversion="2.2.0"\n'
                             'source="registry+https://github.com/rust-lang/crates.io-index"\n'
                             f'checksum="{"a" * 64}"\n')
        self.manifest = self.crate / "Cargo.toml"
        self.manifest.write_text('[package]\nname="ed25519-dalek"\nversion="2.2.0"\nlicense="BSD-3-Clause"\n')
        self.checksum = self.crate / ".cargo-checksum.json"
        self.checksum.write_text(json.dumps({"package": "a" * 64,
                                             "files": {"Cargo.toml": sha256(self.manifest.read_bytes()).hexdigest()}}))

    def test_inventory_records_license_and_detects_changed_files(self):
        from scripts.verify_signing_supply import inventory
        self.assertEqual(inventory(self.root)[0]["license"], "BSD-3-Clause")
        self.manifest.write_text(self.manifest.read_text() + "# edited")
        with self.assertRaisesRegex(ValueError, "checksum"):
            inventory(self.root)

    def test_rejects_unlocked_material_and_nonlocal_config(self):
        from scripts.verify_signing_supply import inventory
        self.lock.write_text(self.lock.read_text().replace("a" * 64, "b" * 64))
        with self.assertRaisesRegex(ValueError, "checksum"):
            inventory(self.root)
        (self.root / ".cargo/config.toml").write_text("")
        with self.assertRaisesRegex(ValueError, "vendor"):
            inventory(self.root)

    def test_unrelated_lock_entry_cannot_enable_ed25519(self):
        from scripts.verify_signing_supply import inventory
        self.lock.write_text(self.lock.read_text().replace('dependencies=["ed25519-dalek"]', 'dependencies=[]'))
        with self.assertRaisesRegex(ValueError, "iuos-ring0"):
            inventory(self.root)
