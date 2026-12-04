"""A device's observation clock wins independently of delivery and replay order."""

import json
import zlib
from unittest import TestCase

from southbound_kit.mock_receiver.journal import Journal
from southbound_kit.mock_receiver.wire import digest, encode
from twin_hub.common import HubError
from twin_hub.projection.mirror import Mirror
from tests.contract.test_southbound_journal import reading
from tests.contract.test_twin_hub_journal_replay import line
from tests.fakes.southbound import example


ROUTE = "ingest/telemetry"


def packet(seed, stream, observed, state, occurred):
    sample = dict(seed["samples"][0], observed_at=observed, state=state)
    return dict(seed, stream_id=stream, sequence_no=1, event_id=stream, occurred_at=occurred, samples=[sample])


class TelemetryRebase(TestCase):
    def test_legacy_partial_frame_checks_old_digest_then_reprojects(self):
        with line() as (model, hub, snapshot, _, _, _, connect):
            event = packet(model.advance()["body"], "z", model.time(3), "running", model.time(5))
            hub.receive(ROUTE, event)
            snapshot.update(snapshot_id="fresh", as_of=model.time(6), captured_at=model.time(6))
            snapshot["telemetry"][0].update(observed_at=model.time(4), state="fault")
            hub.sync()
            db = hub.store.db
            at, raw = db.execute("SELECT at,payload FROM frames WHERE snapshot_id='fresh'").fetchone()
            fields = json.loads(zlib.decompress(raw))["authority"]
            legacy = Mirror(*fields).apply(ROUTE, event)
            with db:
                db.execute("UPDATE frames SET payload=?,state_sha256=? WHERE snapshot_id='fresh'",
                           (zlib.compress(encode({"authority": fields})), digest(legacy.view(at, fields[2]))))
            hub.close()
            restored = connect()
            self.assertEqual(restored.replay(model.time(6))["state"]["telemetry"][0]["state"], "fault")
            with restored.store.db as db:
                db.execute("UPDATE frames SET state_sha256='bad' WHERE snapshot_id='fresh'")
            with self.assertRaises(HubError) as ctx:
                restored.replay(model.time(6))
            self.assertEqual(ctx.exception.code, "KEYFRAME_CORRUPT")

    def test_receiver_gap_backfill_uses_observation_before_sequence_or_envelope(self):
        for sequence in ((1, 2), (2, 1)):
            with self.subTest(sequence=sequence):
                journal = Journal(":memory:")
                self.addCleanup(journal.close)
                for n in sequence:
                    event = reading(n)
                    event["samples"][0]["observed_at"] = f"2026-12-03T08:00:0{3-n}+08:00"
                    _, receipt = journal.append(ROUTE, event)
                self.assertEqual(receipt["acked_sequence_no"], 2)
                self.assertEqual(journal.overview()["device_states"][0]["sequence_no"], 1)
                self.assertEqual(receipt["late_ignored"], sequence[-1] == 2)

    def test_receiver_fresh_snapshot_beats_older_uncovered_sample(self):
        journal = Journal(":memory:")
        self.addCleanup(journal.close)
        event = reading(3)
        event["samples"][0]["observed_at"] = "2026-12-03T08:00:03+08:00"
        journal.append(ROUTE, event)
        sample = dict(event["samples"][0], observed_at="2026-12-03T08:00:04+08:00")
        snapshot = dict(example("automotive"), telemetry=[sample], event_watermarks={"scada": 2}, source_id="edge")
        key = (event["plant_namespace"], "edge", "scada")
        self.assertEqual(journal.rebase(key, snapshot), 3)
        self.assertEqual(journal.overview()["device_states"][0]["sample"], sample)

    def test_live_replay_and_restart_agree_for_crossed_clocks(self):
        for streams in (("a", "z"), ("z", "a")):
            with self.subTest(streams=streams), line() as (model, hub, _, _, _, _, connect):
                seed = model.advance()["body"]
                for stream in streams:
                    fresh = stream == "a"
                    event = packet(seed, stream, model.time(4 if fresh else 3),
                                   "fault" if fresh else "running", model.time(5))
                    receipt = hub.receive(ROUTE, event)
                    self.assertEqual(receipt["late_ignored"], not fresh and stream == streams[-1])
                self.assertEqual(hub.live()["state"]["telemetry"][0]["state"], "fault")
                expected = hub.replay(model.time(5))["state"]
                self.assertEqual(expected["telemetry"][0]["state"], "fault")
                self.assertEqual([expected["event_watermarks"][s] for s in streams], [1, 1])
                hub.close()
                self.assertEqual(connect().replay(model.time(5))["state"], expected)

    def test_rebase_rechecks_uncovered_sample_against_newer_snapshot(self):
        with line() as (model, hub, snapshot, _, _, _, connect):
            seed = model.advance()["body"]
            hub.receive(ROUTE, packet(seed, "z", model.time(3), "running", model.time(5)))
            snapshot.update(snapshot_id="fresh", as_of=model.time(6), captured_at=model.time(6))
            snapshot["telemetry"][0].update(observed_at=model.time(4), state="fault")
            hub.sync()
            self.assertEqual(hub.live()["state"]["telemetry"][0]["state"], "fault")
            self.assertEqual(hub.replay(model.time(5))["state"]["telemetry"][0]["state"], "running")
            hub.close()
            state = connect().replay(model.time(6))["state"]
            self.assertEqual(state["telemetry"][0]["state"], "fault")
            self.assertEqual(state["event_watermarks"]["z"], 1)

    def test_late_delivery_still_projects_at_its_historical_cut(self):
        with line() as (model, hub, _, _, _, _, _):
            seed = model.advance()["body"]
            hub.receive(ROUTE, packet(seed, "a", model.time(5), "fault", model.time(5)))
            late = packet(seed, "z", model.time(3), "running", model.time(3))
            self.assertTrue(hub.receive(ROUTE, late)["late_ignored"])
            self.assertEqual(hub.replay(model.time(3))["state"]["telemetry"][0]["state"], "running")
            self.assertEqual(hub.live()["state"]["telemetry"][0]["state"], "fault")
