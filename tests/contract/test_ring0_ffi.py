"""Exercise the compiled Windows DLL through the real Python FFI bridge."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import sleep, time
from unittest.mock import patch
import os
import unittest

from iuos.domain import AuditEntry, LeaseGrant, sha256_hex
from iuos.ring0 import Ring0Error, RustRing0Bridge


def approval_binding(expires_at_unix=None):
    return {
        "approval_id": "approval-a",
        "change_digest": sha256_hex({"change": "update"}),
        "cert_id": "certificate-a",
        "epoch": 1,
        "expires_at_unix": int(time()) + 60 if expires_at_unix is None else expires_at_unix,
    }


class Ring0FfiTests(unittest.TestCase):
    def setUp(self):
        self.bridge = self.enterContext(RustRing0Bridge())

    def test_lease_conflict_is_atomic_and_release_is_fenced(self):
        first = self.bridge.acquire_leases("holder-a", ["resource-b"], 60)
        self.assertIsInstance(first, LeaseGrant)
        with self.assertRaisesRegex(Ring0Error, "lease conflict.*resource-b"):
            self.bridge.acquire_leases("holder-b", ["resource-a", "resource-b"], 60)
        self.assertEqual(self.bridge.lease_status(), (first,))

        second = self.bridge.acquire_leases("holder-b", ["resource-a"], 60)
        self.assertEqual(second.epoch, first.epoch + 1)
        self.assertFalse(self.bridge.release_leases("holder-b", first.epoch))
        self.assertTrue(self.bridge.release_leases("holder-a", first.epoch))
        self.assertFalse(self.bridge.release_leases("holder-a", first.epoch))

        third = self.bridge.acquire_leases("holder-b", ["resource-b", "resource-a", "resource-a"], 60)
        self.assertEqual(third.resource_ids, ("resource-a", "resource-b"))
        self.assertGreater(third.epoch, second.epoch)
        self.assertFalse(self.bridge.release_leases("holder-b", second.epoch))
        self.assertEqual(self.bridge.lease_status(), (third,))
        self.assertTrue(self.bridge.release_leases("holder-b", third.epoch))
        self.assertEqual(self.bridge.lease_status(), ())

    def test_invalid_lease_request_leaves_state_untouched(self):
        with self.assertRaisesRegex(Ring0Error, "TTL must be positive"):
            self.bridge.acquire_leases("holder", ["resource"], 0)
        self.assertEqual(self.bridge.lease_status(), ())

    def test_token_rejects_tamper_wrong_binding_and_replay(self):
        binding = approval_binding()
        token = self.bridge.mint_token(**binding)
        self.assertRegex(token, r"^[a-f0-9]{64}$")
        tampered = ("b" if token[0] == "a" else "a") + token[1:]
        with self.assertRaisesRegex(Ring0Error, "invalid approval token"):
            self.bridge.verify_and_consume_token(tampered, **binding)
        for key, value in binding.items():
            other = {**binding, key: value + 1 if isinstance(value, int) else value + "-other"}
            with self.subTest(field=key), self.assertRaisesRegex(Ring0Error, "invalid approval token"):
                self.bridge.verify_and_consume_token(token, **other)
        self.assertTrue(self.bridge.verify_and_consume_token(token, **binding))
        with self.assertRaisesRegex(Ring0Error, "replay"):
            self.bridge.verify_and_consume_token(token, **binding)
        with self.assertRaisesRegex(Ring0Error, "replay"):
            self.bridge.mint_token(**binding)

    def test_expired_token_is_rejected(self):
        expires = int(time()) + 2
        binding = approval_binding(expires)
        token = self.bridge.mint_token(**binding)
        while (remaining := expires - time()) > 0:
            sleep(remaining)
        with self.assertRaisesRegex(Ring0Error, "expired"):
            self.bridge.verify_and_consume_token(token, **binding)

    def test_lease_ttl_expires_and_allows_another_holder(self):
        first = self.bridge.acquire_leases("one", ["resource"], 1)
        sleep(1)
        second = self.bridge.acquire_leases("two", ["resource"], 60)
        self.assertGreater(second.epoch, first.epoch)
        self.assertFalse(self.bridge.release_leases("one", first.epoch))
        self.assertEqual(self.bridge.lease_status(), (second,))

    def test_only_one_concurrent_verifier_consumes_the_token(self):
        binding = approval_binding()
        token = self.bridge.mint_token(**binding)
        contenders = 8
        barrier = Barrier(contenders, timeout=10)

        def verify(_):
            barrier.wait()
            try:
                return self.bridge.verify_and_consume_token(token, **binding)
            except Ring0Error as exc:
                self.assertIn("replay", str(exc))
                return False

        with ThreadPoolExecutor(max_workers=contenders) as pool:
            self.assertEqual(sum(pool.map(verify, range(contenders))), 1)

    def test_audit_preserves_sequence_links_and_digest(self):
        self.assertTrue(self.bridge.verify_audit_chain())
        digest = sha256_hex({"approved": True})
        first = self.bridge.append_audit("operator", "approve", "approval-a", digest)
        second = self.bridge.append_audit("system", "commit", "approval-a", digest)
        self.assertIsInstance(first, AuditEntry)
        self.assertEqual((first.seq, second.seq), (1, 2))
        self.assertEqual(first.prev_hash, "0" * 64)
        self.assertEqual(second.prev_hash, first.entry_hash)
        self.assertEqual(first.payload_digest, digest)
        for entry in (first, second):
            fields = (
                entry.seq, entry.timestamp, entry.actor, entry.action,
                entry.subject_id, entry.payload_digest, entry.prev_hash,
            )
            self.assertEqual(entry.entry_hash, sha256_hex(fields))
        self.assertEqual(self.bridge.list_audit(), (first, second))
        self.assertEqual(self.bridge.list_audit(1), (second,))
        self.assertEqual(self.bridge.list_audit(0), ())
        self.assertTrue(self.bridge.verify_audit_chain())

    def test_even_instances_with_the_same_seed_are_isolated(self):
        with RustRing0Bridge(secret="shared seed") as first, RustRing0Bridge(secret="shared seed") as second:
            grant = first.acquire_leases("one", ["resource-a"], 60)
            first.append_audit("actor", "stage", "subject", sha256_hex({}))
            binding = approval_binding()
            token = first.mint_token(**binding)

            self.assertEqual(second.lease_status(), ())
            self.assertEqual(second.list_audit(), ())
            self.assertEqual(second.acquire_leases("two", ["resource-a"], 60).epoch, grant.epoch)
            with self.assertRaisesRegex(Ring0Error, "invalid approval token"):
                second.verify_and_consume_token(token, **binding)
            self.assertTrue(first.verify_and_consume_token(token, **binding))

    def test_close_is_idempotent_and_closed_handle_fails(self):
        self.bridge.close()
        self.bridge.close()
        with self.assertRaisesRegex(Ring0Error, "closed"):
            self.bridge.lease_status()

    def test_dll_resolution_fails_closed_and_explicit_path_wins(self):
        dll = Path(__file__).resolve().parents[2] / ".tmp/rust-target/release/iuos_ring0.dll"
        missing = dll.with_name("missing-ring0.dll")
        with patch.dict(os.environ, {"IUOS_RING0_DLL": str(missing)}):
            with self.assertRaisesRegex(Ring0Error, "DLL not found"):
                RustRing0Bridge()
            with RustRing0Bridge(dll) as bridge:
                self.assertTrue(bridge.verify_audit_chain())
        with patch.dict(os.environ):
            os.environ.pop("IUOS_RING0_DLL", None)
            with RustRing0Bridge() as bridge:
                self.assertTrue(bridge.verify_audit_chain())
