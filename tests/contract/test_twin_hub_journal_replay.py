"""Contract for the reader-side event journal, recovery and historical MES facts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from random import Random
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from southbound_kit.mock_receiver.wire import encode
from tests.fakes.automotive_emitter import AutomotiveEmitter
from tests.fakes.southbound_resume import archive
from twin_hub.gateway import HubError, TwinHub


@contextmanager
def line(case="network_drop_and_retransmit", *, expired=False):
    model = AutomotiveEmitter(scenario=case)
    snapshot, records, notices = deepcopy(model.state), [], []
    with archive(records, snapshot, expired=expired, scope_events=True) as (url, queries), TemporaryDirectory() as temp, ExitStack() as stack:
        def connect(stale_seconds=10):
            reader = TwinHub(temp, snapshot["plant_namespace"], url, lambda *args: notices.append(args),
                             keyframe_interval=2, poll_stale_seconds=stale_seconds)
            stack.callback(reader.close)
            return reader
        hub = connect()
        register = dict(model.push["register"], callback_base_url=url)
        hub.receive("register", register)
        yield model, hub, snapshot, records, queries, notices, connect


def ingest(hub, packet):
    return hub.receive(packet["route"], packet["body"])


class TwinJournalContract(TestCase):
    def test_gap_retransmission_restarts_with_original_receipt_and_repeatable_history(self):
        with line() as (model, hub, _, records, queries, notices, connect):
            events = [model.advance() for _ in range(7)]
            records.extend(events)
            receipt = ingest(hub, events[-1])
            self.assertEqual(receipt["acked_sequence_no"], 10)
            pulls = [q for p, q in queries if p.endswith("/events")]
            self.assertEqual([q["after_sequence_no"][0] for q in pulls], list(map(str, range(3, 9))))
            self.assertEqual(len([n for n in notices if n[0] == "twin.updated"]), 8)
            self.assertEqual(hub.timeline()["data_gaps"], [])
            self.assertGreaterEqual(len(hub.timeline()["keyframes"]), 4)
            times = [model.time(s) for s in range(2, 10)]
            expected = {}
            for at in times:
                reply = hub.replay(at)
                self.assertEqual(reply["state_sha256"], hashlib.sha256(encode(reply["state"])).hexdigest())
                self.assertEqual(datetime.fromisoformat(reply["state"]["telemetry"][0]["observed_at"]),
                                 datetime.fromisoformat(at))
                expected[at] = reply
            hub.close()
            reopened = connect()
            Random(21).shuffle(times)
            for at in times * 3:
                self.assertEqual(reopened.replay(at), expected[at])
            self.assertEqual(ingest(reopened, events[-1]), {**receipt, "replayed": True})
            bad = deepcopy(events[-1])
            bad["body"]["samples"][0]["state"] = "fault"
            with self.assertRaises(HubError) as caught:
                ingest(reopened, bad)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, "IDEMPOTENCY_CONFLICT"))

    def test_410_requires_checked_snapshot_and_persists_the_missing_interval(self):
        with line(expired=True) as (model, hub, snapshot, _, queries, _, connect):
            old = hub.replay(model.time())
            missing = model.advance()
            event = model.advance()
            snapshot.update(deepcopy(model.state), consistency="unverified")
            with self.assertRaises(ValueError):
                ingest(hub, event)
            self.assertEqual(hub.replay(model.time(2)), old)
            snapshot["consistency"] = "revision_checked"
            receipt = ingest(hub, event)
            self.assertEqual(receipt["acked_sequence_no"], 5)
            self.assertEqual(queries[-1][1], {"bypass_cache": ["true"]})
            gap, = hub.timeline()["data_gaps"]
            self.assertEqual((gap["from_sequence_no"], gap["to_sequence_no"], gap["snapshot_id"]),
                             (4, 4, snapshot["snapshot_id"]))
            self.assertEqual(hub.replay(model.time(3))["active_gaps"], [gap])
            self.assertTrue(ingest(hub, missing)["late_ignored"])
            restored = hub.replay(model.time())
            self.assertEqual(restored["state"]["snapshot_id"], snapshot["snapshot_id"])
            hub.close()
            reopened = connect()
            self.assertEqual(reopened.timeline()["data_gaps"], [gap])
            self.assertEqual(reopened.replay(model.time()), restored)

    def test_facts_require_authoritative_evidence_and_staleness_is_time_dependent(self):
        with line("marriage_shortage") as (model, hub, snapshot, _, _, _, _):
            pending = deepcopy(snapshot["conformance"]["execution"])
            snapshot["executions"] = [pending]
            snapshot["schedules"] = [deepcopy(snapshot["conformance"]["schedule"])]
            snapshot["snapshot_id"] += "-facts"
            snapshot["units"][0]["position_basis"] = "logical_projection"
            hub.sync()
            packet = model.advance(180)
            ingest(hub, packet)
            fresh = hub.replay(model.time())["state"]
            self.assertEqual(fresh["executions"][0]["state"], "scheduled")
            self.assertFalse(fresh["assemblies"][0]["kitting_ready"])
            self.assertEqual(fresh["units"][0]["evidence_kind"], "logical_projection")
            self.assertFalse(fresh["telemetry"][0]["telemetry_stale"])
            old = model.advance()
            old["body"]["samples"][0].update(observed_at=model.time(5), state="fault")
            self.assertTrue(ingest(hub, old)["late_ignored"])
            self.assertEqual(hub.replay(model.time())["state"]["telemetry"][0]["observed_at"], model.time(182))
            self.assertTrue(hub.replay(model.time(175))["state"]["telemetry"][0]["telemetry_stale"])
            self.assertEqual(json.loads(hub.live_bytes())["state"]["executions"], [pending])

    def test_same_second_mes_order_and_unknown_position_never_invent_a_lane(self):
        with line("buffer_full") as (model, hub, _, _, _, _, _):
            seed = dict(model.push["station_event"], occurred_at=model.time(3), sequence_no=1)
            start = dict(seed, kind="operation_start", stream_id="z", event_id="z-start", resource_id="W1")
            start.pop("buffer_id")
            end = dict(start, kind="operation_complete", stream_id="a", event_id="a-end")
            for row in (start, end):
                hub.receive("ingest/station-events", row)
            state = hub.replay(model.time(3))["state"]
            unit = next(u for u in state["units"] if u["unit_id"] == start["unit_id"])
            self.assertEqual((unit["current_position"]["ref_id"], unit["evidence_kind"]), ("W1", "confirmed"))
            self.assertGreater(unit["position_revision"], 0)
            self.assertEqual(state["executions"][-1]["state"], "running")
            self.assertEqual(hub.live()["state"]["units"], state["units"])
            self.assertTrue(any(a["kind"] == "buffer_full" for a in hub.timeline()["anchors"]))

    def test_domain_notice_loads_authoritative_fields_and_history_survives_refresh(self):
        with line() as (model, hub, snapshot, records, queries, notices, _):
            before = hub.replay(model.time())
            records.append(model.advance())
            model.state["orders"][0]["quantity"] = 42
            model.record("domain_event", dict(model.push["domain_event"], domain="order"))
            snapshot.update(deepcopy(model.state))
            change = model.history[-1]
            ack = ingest(hub, change)
            self.assertEqual(hub.live()["state"]["orders"][0]["quantity"], 42)
            self.assertEqual(hub.replay(model.time(2))["state_sha256"], before["state_sha256"])
            self.assertIn(("/api/adapter/v1/snapshot", {"bypass_cache": ["true"]}), queries)
            self.assertTrue(any(n[1].get("event_id") == change["body"]["event_id"] for n in notices))
            self.assertEqual(ingest(hub, change), dict(ack, replayed=True))

    def test_live_readers_and_protocol_callers_cannot_mutate_the_committed_mirror(self):
        with line() as (model, hub, _, _, _, _, _):
            packet = model.advance()
            packet["body"]["samples"][0]["metrics"]["stale"] = True
            ingest(hub, packet)
            packet["body"]["samples"][0]["state"] = "fault"
            state = hub.live()["state"]
            state["orders"].clear()
            state["telemetry"][0]["metrics"].clear()
            committed = hub.replay(model.time())["state"]
            observed = hub.live()["state"]
            self.assertEqual(observed["orders"], committed["orders"])
            self.assertEqual(observed["telemetry"][0]["state"], committed["telemetry"][0]["state"])
            self.assertTrue(committed["telemetry"][0]["telemetry_stale"])

    def test_only_bound_sources_may_submit_observations_and_inferred_health_stays_unknown(self):
        with line() as (model, hub, _, _, _, _, _):
            packet = model.advance()
            for foreign in ("other-edge", "plant.default.discrete"):
                body = dict(packet["body"], source_id=foreign, sequence_no=1)
                with self.assertRaises(HubError) as error:
                    hub.receive(packet["route"], body)
                self.assertEqual(error.exception.status, 403)
            sample = packet["body"]["samples"][0]
            sample.update(evidence_kind="inferred", state="idle")
            ingest(hub, packet)
            sample = hub.live()["state"]["telemetry"][0]
            self.assertEqual((sample["evidence_kind"], sample["state"]), ("inferred", "unknown"))

    def test_permuted_same_second_telemetry_has_identical_state_and_watermarks(self):
        results = []
        for streams in (("a", "z"), ("z", "a")):
            with line() as (model, hub, _, _, _, _, _):
                seed = model.advance()["body"]
                for stream in streams:
                    sample = dict(seed["samples"][0], state="idle" if stream == "a" else "running")
                    body = dict(seed, sequence_no=1, event_id=stream, stream_id=stream, samples=[sample])
                    hub.receive("ingest/telemetry", body)
                state = hub.replay(model.time())
                self.assertEqual(state["state"]["telemetry"][0]["state"], "running")
                results.append(state["state_sha256"])
        self.assertEqual(*results)

    def test_delayed_adapter_refresh_does_not_block_historical_readers(self):
        with line() as (model, hub, snapshot, _, _, _, _):
            entered, resume = Event(), Event()
            def delayed():
                entered.set()
                resume.wait(5)
                return deepcopy(snapshot)
            with patch.object(hub.reader, "snapshot", delayed), ThreadPoolExecutor(2) as pool:
                writing = pool.submit(hub.sync)
                self.assertTrue(entered.wait(2))
                try:
                    historical = pool.submit(hub.replay, model.time()).result(timeout=1)
                    self.assertEqual(historical["state"]["snapshot_id"], snapshot["snapshot_id"])
                finally:
                    resume.set()
                writing.result()

    def test_historical_staleness_policy_survives_a_configuration_change(self):
        with line() as (model, hub, _, _, _, _, connect):
            ingest(hub, model.advance(18))
            prior = hub.replay(model.time(15))
            self.assertTrue(prior["state"]["telemetry"][0]["telemetry_stale"])
            hub.close()
            self.assertEqual(connect(stale_seconds=60).replay(model.time(15)), prior)

    def test_same_second_frames_retain_all_valid_cuts_and_stable_snapshot_identity(self):
        with line() as (model, hub, snapshot, _, _, _, _):
            first = model.advance()
            for i in range(6):
                packet = deepcopy(first)
                packet["body"].update(sequence_no=4+i, event_id=f"frame-{i}")
                ingest(hub, packet)
            cuts = hub.timeline()["keyframes"]
            self.assertEqual(len(cuts), 4)
            snapshot.update(as_of=model.time(), captured_at=model.time(), event_watermarks={"telemetry": 9, "wms": 1, "mes": 1})
            with self.assertRaises(HubError) as err:
                hub.sync()
            self.assertEqual(err.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_refresh_retains_cross_stream_mes_history_before_new_domain_cut(self):
        with line() as (model, hub, snapshot, records, _, _, _):
            before = len(model.history)
            model.advance(8)
            model.advance()
            model.record("domain_event", dict(model.push["domain_event"], domain="order"))
            records.extend(model.history[before:])
            snapshot.update(deepcopy(model.state))
            mes = next(r["body"] for r in records if r["body"].get("kind") == "operation_start")
            ingest(hub, records[-1])
            state = hub.replay(mes["occurred_at"])["state"]
            unit = next(u for u in state["units"] if u["unit_id"] == mes["unit_id"])
            self.assertEqual((unit["current_position"]["ref_id"], unit["evidence_kind"]),
                             (mes["resource_id"], "confirmed"))
            self.assertEqual(hub.timeline()["data_gaps"], [])

    def test_future_device_clock_does_not_advance_mes_or_block_a_checked_cut(self):
        with line() as (model, hub, snapshot, _, _, _, _):
            packet = model.advance()
            packet["body"].update(occurred_at=model.time(73))
            packet["body"]["samples"][0].update(observed_at=model.time(73), state="fault")
            ingest(hub, packet)
            model.record("domain_event", model.push["domain_event"])
            snapshot.update(snapshot_id="cut-without-future-sample", as_of=model.time(), captured_at=model.time())
            snapshot["event_watermarks"]["wms"] = 2
            ingest(hub, model.history[-1])
            self.assertEqual(hub.live()["state"]["telemetry"][0]["state"], "fault")
            self.assertNotEqual(hub.replay(model.time(3))["state"]["telemetry"][0]["state"], "fault")
            snapshot.update(snapshot_id="cut-with-future-sample", as_of=model.time(4), captured_at=model.time(4))
            snapshot["event_watermarks"]["telemetry"] = 4
            snapshot["telemetry"] = deepcopy(packet["body"]["samples"])
            hub.sync()
            sample = hub.replay(model.time(4))["state"]["telemetry"][0]
            self.assertTrue(sample["clock_anomaly"] and sample["telemetry_stale"])
            station = dict(model.push["station_event"], kind="operation_start", occurred_at=model.time(5),
                           resource_id="W1", stream_id="another-mes", sequence_no=1, event_id="start")
            station.pop("buffer_id")
            hub.receive("ingest/station-events", station)
            self.assertEqual(hub.replay(model.time(4))["state"]["executions"], [])
            self.assertEqual(len(hub.replay(model.time(5))["state"]["executions"]), 1)
            self.assertEqual(len(hub.replay(model.time(73))["state"]["executions"]), 1)

    def test_idle_plant_has_replayable_empty_orders_without_dangling_references(self):
        with line() as (model, hub, snapshot, _, _, _, _):
            snapshot.update(snapshot_id="idle", resources=[], buffers=[], units=[], orders=[], assemblies=[],
                            telemetry=[], schedules=[], executions=[], control=[], revisions={"plant:shift":"s1"},
                            conformance={}, materials={"requirements": [], "supplies": []})
            snapshot["processes"].update(operations=[], sequence_setup={}, run_length_bounds={}, sliding_window_caps=[])
            hub.sync()
            self.assertEqual(hub.replay(model.time())["state"]["orders"], [])
            snapshot.update(snapshot_id="invalid-idle", units=deepcopy(model.state["units"]))
            with self.assertRaises(ValueError):
                hub.sync()

    def test_an_opening_queue_projection_never_becomes_a_confirmed_mes_movement(self):
        with line() as (model, hub, _, _, _, _, _):
            original = hub.live()["state"]["units"]
            before = hub.live()["state"]["buffers"]
            seed = dict(model.push["station_event"], occurred_at=model.time(3), sequence_no=2,
                        event_id="opening", evidence_kind="logical_projection")
            receipt = hub.receive("ingest/station-events", seed)
            self.assertEqual(receipt["acked_sequence_no"], 2)
            self.assertEqual(hub.live()["state"]["units"], original)
            self.assertEqual(hub.live()["state"]["buffers"], before)
            self.assertTrue(hub.receive("ingest/station-events", seed)["replayed"])

    def test_late_mes_stays_in_protocol_order_across_a_partially_covered_keyframe(self):
        with line() as (model, hub, snapshot, _, _, _, connect):
            operation = dict(model.push["station_event"], kind="operation_start", resource_id="W1",
                             stream_id="mes", sequence_no=2, occurred_at=model.time(4), event_id="newer-start")
            operation.pop("buffer_id")
            hub.receive("ingest/station-events", operation)
            prior = hub.replay(model.time(4))
            snapshot.update(as_of=model.time(5), captured_at=model.time(5), snapshot_id="partial-mes")
            hub.sync()
            complete = dict(operation, kind="operation_complete", sequence_no=3, occurred_at=model.time(3),
                            event_id="earlier-end")
            hub.receive("ingest/station-events", complete)
            row = hub.replay(model.time(5))["state"]["units"][0]
            self.assertEqual(row["current_position"]["ref_id"], "W1")
            self.assertEqual(hub.live()["state"]["units"][0], row)
            projected = hub.replay(model.time(5))
            self.assertEqual([(e["execution_id"], e["state"]) for e in projected["state"]["executions"]],
                             [("earlier-end", "completed"), ("newer-start", "running")])
            self.assertEqual(hub.replay(model.time(4)), prior)
            frames = hub.timeline()["keyframes"]
            self.assertEqual(frames[-1]["state_sha256"], hashlib.sha256(encode(projected["state"])).hexdigest())
            self.assertEqual(projected["state_sha256"], frames[-1]["state_sha256"])
            hub.close()
            reopened = connect()
            self.assertEqual(reopened.timeline()["keyframes"], frames)
            self.assertEqual(reopened.replay(model.time(5)), projected)
            tied = dict(operation, stream_id="a-mes", sequence_no=1, occurred_at=model.time(3), event_id="tie-start")
            reopened.receive("ingest/station-events", tied)
            reordered = reopened.replay(model.time(5))["state"]
            self.assertEqual([(e["execution_id"], e["state"]) for e in reordered["executions"]],
                             [("tie-start", "completed"), ("newer-start", "running")])
            self.assertEqual(reopened.live()["state"]["executions"], reordered["executions"])
            self.assertEqual(reopened.replay(model.time(4)), prior)
