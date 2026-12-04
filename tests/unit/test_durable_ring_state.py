"""Durability and fail-stop boundaries against the real Rust DLL and one approval database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from iuos.domain import canonical_json, sha256_hex
from iuos.engine._approval_history import ApprovalHistory
from iuos.ring0 import Ring0Error, RustRing0Bridge
from iuos.ring0._state import StateStore


class DurableRingTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "store.sqlite3"
        self.key = os.urandom(32)

    def boot(self):
        bridge = self.enterContext(RustRing0Bridge(state_key=self.key))
        history = ApprovalHistory(self.db)
        self.addCleanup(history.close)
        try:
            history.load(bridge)
        except BaseException:
            history.close()
            raise
        return history, bridge

    def state(self):
        with closing(sqlite3.connect(self.db)) as c:
            row, = c.execute("SELECT envelope FROM ring0_state").fetchone()
        return json.loads(row)

    def test_fence_survives_restart_and_single_writer_is_mandatory(self):
        history, bridge = self.boot()
        with self.assertRaises(RuntimeError):
            ApprovalHistory(self.db)
        with ThreadPoolExecutor(max_workers=4) as pool:
            grants = list(pool.map(lambda i: bridge.acquire_leases(str(i), [str(i)], 120), range(12)))
        self.assertEqual(sorted(g.epoch for g in grants), list(range(1, 13)))
        self.assertEqual(self.state()["body"]["epoch"], 12)
        history.close()
        _, newer = self.boot()
        self.assertFalse(newer.lease_status())
        self.assertFalse(newer.release_leases(grants[0].holder_id, grants[0].epoch))
        self.assertEqual(newer.acquire_leases("new", ["0"], 120).epoch, 13)

    def test_consumption_mark_is_durable_and_no_bearer_is_persisted(self):
        history, bridge = self.boot()
        binding = ("approval", "digest", "certificate", 0, int(time.time())+120)
        unused = ("other", *binding[1:])
        token = bridge.mint_token(*binding)
        stale = bridge.mint_token(*unused)
        with self.assertRaisesRegex(Ring0Error, "no longer held"):
            bridge.verify_and_consume_token(token, *binding, lease_epoch=2)
        lease = bridge.acquire_leases("approval", ["machine"], 60)
        self.assertTrue(bridge.verify_and_consume_token(token, *binding, lease_epoch=lease.epoch))
        body = self.state()["body"]
        self.assertEqual(len(body["consumed"]), 1)
        self.assertGreaterEqual(body["latest_unix"], binding[-1]-120)
        history.close()
        self.assertFalse(any(t.encode() in self.db.read_bytes() for t in (token, stale)))
        _, newer = self.boot()
        with self.assertRaisesRegex(Ring0Error, "replay"):
            newer.mint_token(*binding)
        with self.assertRaisesRegex(Ring0Error, "invalid approval"):
            newer.verify_and_consume_token(stale, *unused)
        self.assertNotEqual(stale, newer.mint_token(*unused))

    def test_failure_before_persistence_yields_no_grant_and_closes_bridge(self):
        history, bridge = self.boot()
        with patch.object(StateStore, "save", side_effect=sqlite3.OperationalError("database or disk is full")):
            with self.assertRaises(sqlite3.OperationalError):
                bridge.acquire_leases("a", ["cell"], 60)
        with self.assertRaisesRegex(Ring0Error, "closed"):
            bridge.lease_status()
        history.close()
        _, newer = self.boot()
        self.assertEqual(newer.acquire_leases("a", ["cell"], 60).epoch, 1)

    def test_lost_response_after_consumption_commit_cannot_reissue(self):
        history, ring = self.boot()
        binding = ("approve", "digest", "cert", 0, int(time.time())+60)
        token = ring.mint_token(*binding)
        save = StateStore.save

        def lost(store, seal):
            save(store, seal)
            raise OSError("lost commit response")

        with patch.object(StateStore, "save", lost), self.assertRaises(OSError):
            ring.verify_and_consume_token(token, *binding)
        history.close()
        _, newer = self.boot()
        with self.assertRaisesRegex(Ring0Error, "replay"):
            newer.mint_token(*binding)

    def test_live_state_drift_and_missing_row_block_publication(self):
        history, ring = self.boot()
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DELETE FROM ring0_state")
        with self.assertRaisesRegex(RuntimeError, "outside the owner"):
            ring.acquire_leases("a", ["cell"], 60)
        history.close()
        with self.assertRaises(ValueError):
            self.boot()

    def test_modified_watermark_and_wrong_key_are_rejected(self):
        history, _ = self.boot()
        history.close()
        old, self.key = self.key, os.urandom(32)
        with self.assertRaisesRegex(Ring0Error, "invalid Ring-0 seal"):
            self.boot()
        self.key = old
        envelope = self.state()
        envelope["body"]["latest_unix"] = 0
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE ring0_state SET envelope=?", (json.dumps(envelope),))
        with self.assertRaisesRegex(Ring0Error, "invalid Ring-0 seal"):
            self.boot()

    def test_reject_unpaired_head_and_nondurable_audit_transaction(self):
        history, ring = self.boot()
        payload = {"after": {"execution_id": "x"}}
        entry = ring.prepare_audit("u", "execution.started", "x", sha256_hex(payload))
        with self.assertRaises(Ring0Error):
            ring.extend_audit([entry])
        with self.assertRaises(Ring0Error):
            ring.append_audit("u", "action", "x", "hash")
        with self.assertRaisesRegex(RuntimeError, "durable approval transaction"):
            with closing(sqlite3.connect(self.db)) as c, c:
                c.execute("PRAGMA synchronous=OFF")
                c.execute("INSERT INTO approval_events VALUES (1,?,?)", (canonical_json(entry), canonical_json(payload)))
                ring.commit_audit(c, entry)
        history.close()
        _, newer = self.boot()
        self.assertFalse(newer.list_audit())

    @skipUnless(os.name == "nt", "DPAPI is Windows-specific")
    def test_protected_key_is_never_regenerated_after_loss(self):
        self.key = None
        history, ring = self.boot()
        ring.acquire_leases("owner", ["a"], 30)
        history.close()
        path = self.db.with_suffix(".ring0.dpapi")
        self.assertGreater(path.stat().st_size, 32)
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.boot()
        self.assertFalse(path.exists())

    def test_live_removal_of_an_interior_event_blocks_the_next_grant(self):
        history, ring = self.boot()
        for uid in ("a", "b"):
            history.finish_execution(ring, "operator", "execution.started", uid, {"after": {"execution_id": uid}})
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DELETE FROM approval_events WHERE seq=1")
        with self.assertRaisesRegex(ValueError, "audit head"):
            ring.acquire_leases("operator", ["x"], 60)

    def test_uncertain_native_ack_requires_a_fresh_owner(self):
        history, ring = self.boot()
        call = ring._native

        def interrupted(op, **kwargs):
            result = call(op, **kwargs)
            if op == "state.ack":
                raise OSError("response lost")
            return result

        with patch.object(ring, "_native", interrupted), self.assertRaises(OSError):
            ring.acquire_leases("operator", ["x"], 60)
        with self.assertRaisesRegex(Ring0Error, "closed"):
            ring.lease_status()
        history.close()
        _, newer = self.boot()
        self.assertEqual(newer.acquire_leases("operator", ["x"], 60).epoch, 2)
