"""Durability, consistency and environment fences of the native HTTP adapter."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import json
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from southbound_kit.mock_receiver.wire import PLANE_B, decode, expect
from southbound_kit.mock_receiver.validation import validate
from southbound_kit.mock_receiver.topology import validate_topology
from tests.fakes.southbound_ports import BridgeFixture


class BridgeFreezeContract(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "bridge.sqlite3"
        self.peer = BridgeFixture()

    def test_persisted_events_are_aligned_to_checked_snapshot(self):
        with self.peer.serve(self.path) as service:
            base = service.callback_url + PLANE_B
            view = expect(base + "snapshot?bypass_cache=true")
            self.assertEqual(view["consistency"], "revision_checked")
            self.assertEqual(view["plant_namespace"], service.config.plant_namespace)
            self.assertTrue(view["event_watermarks"])
            stream = next(iter(view["event_watermarks"]))
            events = expect(base + "events?stream_id=" + stream + "&after_sequence_no=0")["events"]
            expected = list(range(1, view["event_watermarks"][stream] + 1))
            self.assertEqual([e["body"]["sequence_no"] for e in events], expected)
            for query, field in (("after_sequence_no=0", "stream_id"),
                                 ("stream_id=x&after_sequence_no=0&after_sequence_no=1", "after_sequence_no"),
                                 ("stream_id=x&after_sequence_no=-1", "after_sequence_no")):
                problem = expect(base + "events?" + query, status=422)["error"]
                self.assertEqual((problem["code"], problem["field_path"]), ("SCHEMA_INVALID", "$." + field))
        with self.peer.serve(self.path) as service:
            base = service.callback_url + PLANE_B
            self.assertEqual(expect(base + "events?stream_id=" + stream + "&after_sequence_no=0")["events"], events)

    def test_drift_during_native_reads_refuses_snapshot(self):
        with self.peer.serve(self.path) as service:
            original = service.source.sync_graph
            count = 0

            def moving(*args):
                nonlocal count
                from dataclasses import replace
                graph = original(*args)
                count += 1
                return replace(graph, version_tokens={**graph.version_tokens, "process:changed": str(count)})

            with patch.object(service.source, "sync_graph", side_effect=moving):
                result = expect(service.callback_url + PLANE_B + "snapshot", status=409)
            self.assertEqual(result["error"]["code"], "SNAPSHOT_DRIFT")

    def test_reading_unchanged_telemetry_does_not_publish_its_next_heartbeat(self):
        from southbound_kit.mock_receiver.server import running_receiver

        samples = self.peer.bundle.telemetry.samples
        sample = samples["M1"]
        with self.peer.serve(self.path) as bridge:
            root = bridge.callback_url + PLANE_B
            cut = expect(root + "snapshot?bypass_cache=true")
        stamp = datetime.fromisoformat(sample.observed_at) + timedelta(seconds=1)
        samples["M1"] = replace(sample, observed_at=stamp.isoformat())
        with self.peer.serve(self.path) as bridge, running_receiver() as receiver:
            root = bridge.callback_url + PLANE_B
            newer = expect(root + "snapshot?bypass_cache=true")
            self.assertEqual(newer["event_watermarks"], cut["event_watermarks"])
            self.assertNotEqual(newer["telemetry"], cut["telemetry"])
            expect(root + "push-once", {"receiver_url": receiver.base_url}, probe=True)
            head = expect(root + "snapshot")["event_watermarks"]["telemetry"]
            self.assertEqual(head, cut["event_watermarks"]["telemetry"] + 1)
            samples["M1"] = replace(samples["M1"], measurements={**sample.measurements, "alarm_code": "overload"})
            self.assertEqual(expect(root + "snapshot")["event_watermarks"]["telemetry"], head + 1)

    def test_stale_fuxa_reading_preserves_snapshot_but_blocks_dispatch(self):
        from iuos.adapters.southbound_ports import SouthboundSource
        from iuos.engine.solver import plan_schedule
        from iuos.engine.verifier import verify_plan
        from twin_hub.common import second
        from twin_hub.projection.mirror import Mirror

        with self.peer.serve(self.path) as service:
            url = service.callback_url + PLANE_B + "snapshot?bypass_cache=true"
            source = SouthboundSource(replace(service.config, raw_config={
                "southbound": {"adapter_url": service.callback_url}
            }))
            fresh = source.sync_graph()
            plan = plan_schedule(fresh)
            self.assertTrue(verify_plan(plan, fresh).verified)

            samples = self.peer.bundle.telemetry.samples
            sample = samples["M1"]
            samples["M1"] = replace(sample, measurements={**sample.measurements, "stale": True})
            view = expect(url)
            validate("snapshot", view)
            row = next(r for r in view["telemetry"] if r["resource_id"] == "M1")
            validate("sample", row, strict_unknown_fields=True)
            self.assertTrue(row["metrics"]["stale"])
            observed_at = next(s.observed_at for s in fresh.telemetry if s.resource_id == "M1")
            self.assertEqual(row["observed_at"], observed_at)
            twin = Mirror(view).view(second(row["observed_at"]), stale_after=10)
            self.assertTrue(next(r["telemetry_stale"] for r in twin["telemetry"] if r["resource_id"] == "M1"))
            self.assertEqual(view["revisions"], fresh.version_tokens)

            stale = source.sync_graph()
            self.assertFalse(verify_plan(plan, stale, live_recheck=True).verified)
            self.assertFalse(plan_schedule(stale).feasible)

            samples["M1"] = replace(samples["M1"], observed_at="")
            self.assertEqual(expect(url, status=422)["error"]["code"], "SCHEMA_INVALID")

    def test_aps_state_change_still_advances_physical_revision_with_stale_telemetry(self):
        from iuos.domain import OperationalState

        samples = self.peer.bundle.telemetry.samples
        samples["M1"] = replace(samples["M1"], measurements={**samples["M1"].measurements, "stale": True})
        with self.peer.serve(self.path) as service:
            url = service.callback_url + PLANE_B + "snapshot"
            stale = expect(url)
            resources = [replace(r, state=OperationalState.MAINTENANCE) if r.resource_id == "M1" else r
                         for r in self.peer.port.read_resources()]
            with patch.object(self.peer.port, "read_resources", return_value=resources):
                changed = expect(url)
            self.assertNotEqual(changed["revisions"]["process:physical"], stale["revisions"]["process:physical"])

    def test_position_revision_survives_station_release_and_restart(self):
        from iuos.domain import ExecutionRecord

        row = ExecutionRecord("card", "ORD-A", "cut", "running", resource_id="M1",
                              actual_starts_at="2026-12-03T08:00:00+00:00")
        self.peer.bundle.execution.records["card"] = row
        def located(service):
            return next(u for u in service.snapshot()["units"] if u["order_id"] == "ORD-A")
        with self.peer.serve(self.path) as service:
            observed = located(service)
            self.assertEqual(observed["current_position"]["ref_id"], "M1")
            self.assertEqual(located(service)["position_revision"], observed["position_revision"])
        self.peer.bundle.execution.records.clear()
        with self.peer.serve(self.path) as service:
            released = located(service)
            self.assertIsNone(released["current_position"])
            self.assertGreater(released["position_revision"], observed["position_revision"])

    def test_partial_or_unverified_snapshot_cannot_commit(self):
        from tests.contract.test_southbound_bridge import proposal
        with self.peer.serve(self.path) as service:
            base = service.callback_url + PLANE_B
            full = service.snapshot()
            body = proposal(service)
            scoped = expect(base + "snapshot?order_ids=ORD-A&bypass_cache=true")
            other = {**body, "snapshot_id": scoped["snapshot_id"]}
            self.assertTrue(scoped["event_watermarks"])
            problem = expect(base + "commits", other, status=409, probe=True)["error"]
            self.assertEqual(problem["code"], "STALE_REVISION")
            with patch.object(service, "snapshot", return_value={**full, "consistency": "unverified"}):
                problem = expect(base + "commits", body, status=409, probe=True)["error"]
            self.assertEqual(problem["code"], "STALE_REVISION")
            self.assertFalse(self.peer.rows)

    def test_production_probe_rejected_before_decoding_or_native_access(self):
        with self.peer.serve(self.path, environment_mode="production") as service:
            req = Request(service.callback_url + PLANE_B + "commits", data=b"{}",
                          headers={"Content-Type": "application/json", "X-IUOS-Validation-Probe": "1"})
            with self.assertRaises(HTTPError) as error:
                urlopen(req)
            with error.exception as response:
                self.assertEqual(response.code, 403)
                self.assertEqual(decode(response.read())["error"]["code"], "PRODUCTION_WRITE_FORBIDDEN")

    def test_flow_projection_qualifies_mes_and_uses_native_process_revision(self):
        from iuos.adapters.shift_graph import shift_graph
        from southbound_bridge.probes import _dispatch
        from tests.fakes.industrial import build_fake_bundle

        scenario = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        scene = json.loads(scenario.read_text(encoding="utf8"))
        with self.peer.serve(self.path) as service:
            scene["plant_namespace"] = service.config.plant_namespace
            graph = shift_graph(scene, build_fake_bundle())
            service.config.raw_config["southbound"] = dict(shift_supply_warehouse_id="line", shift_stock_uom="Nos")
            service.source.sync_graph = lambda: graph
            view = service.snapshot()
            validate("snapshot", view)
            validate_topology(view)
            self.assertEqual({(r["state"], r["evidence_kind"]) for r in view["telemetry"]}, {("unknown", "inferred")})
            initial = [e for b in view["buffers"] for lane in b["lanes"] for e in lane["units"]]
            self.assertTrue(initial and all(e["entered_at"] is None for e in initial))
            unit = view["units"][0]
            row = dict(order_id=unit["order_id"], operation_id=unit["route"][0], unit_id=unit["unit_id"],
                       starts_at=service.config.shift_start, ends_at=service.config.shift_start, resource_ids=["line"])
            self.assertEqual(_dispatch(view, row)["process_version"], graph.version_tokens["planning:spec"])
