"""Exercise frozen plan binding and drift over the real HTTP transport."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.http_api import create_http_server
from iuos.domain import sha256_hex
from tests.fakes.automotive_emitter.model import example
from tests.fakes.twin_planning import serve_planning_peer


ROOT = Path(__file__).resolve().parents[2]
RUNS = "/api/v1/twin/what-if/runs"


class HttpFixture(TestCase):
    model = "flow_sequence"

    def setUp(self):
        self.peer = self.enterContext(serve_planning_peer(self.model, "test"))
        state = self.peer.state
        base = load_config(ROOT / "iuos.toml.example")
        config = replace(base, raw_config={"runtime": {}, "southbound": {"adapter_url": self.peer.url}},
                         plant_namespace=state["plant_namespace"], timezone=state["plant"]["plant_timezone"],
                         planning_model=self.model, state_dir=Path(self.enterContext(TemporaryDirectory())))
        self.runtime = build_runtime(config)
        self.addCleanup(self.runtime.close)
        self.server = self.enterContext(create_http_server(self.runtime, host="127.0.0.1", port=0))
        self.thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, method, route=RUNS, data=None, expected=200):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=15)
        try:
            client.request(method, route, json.dumps(data) if data is not None else None,
                           {"Content-Type": "application/json"})
            with client.getresponse() as response:
                raw = response.read()
                if expected is None:
                    return response.status, json.loads(raw)
                self.assertEqual(response.status, expected, raw)
                return json.loads(raw) if raw else None
        finally:
            client.close()

    def plan(self, **arguments):
        reply = self.server.mcp._request("tools/call", dict(name="iuos_plan_schedule", arguments=arguments))
        self.assertFalse(reply["isError"], reply)
        return reply["structuredContent"]

    def hashes(self):
        hub = self.server.twin
        at = hub.hot.state["as_of"]
        with patch("twin_hub.gateway.hub.time", return_value=datetime.fromisoformat(at).timestamp()):
            return sha256_hex(hub.live()["state"]), hub.replay(at)["state_sha256"], hub.store.db.total_changes


class SimulationHttp(HttpFixture):

    def test_cockpit_can_simulate_state_candidate_without_operator_credentials(self):
        plan = self.plan()
        candidate = self.request("GET", "/api/v1/state")["planning"]["candidate_plan"]
        binding = {key: candidate[key] for key in ("plan_id", "snapshot_id")}
        self.assertEqual(binding, {key: plan[key] for key in binding})
        origin = "http://localhost:8080"
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(client.close)
        client.request("OPTIONS", RUNS, headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                                                  "Access-Control-Request-Headers": "content-type"})
        with client.getresponse() as response:
            self.assertEqual(response.status, 204)
            self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin)
            self.assertIn("content-type", response.getheader("Access-Control-Allow-Headers").lower())
            self.assertIn("POST", response.getheader("Access-Control-Allow-Methods"))
            response.read()
        client.request("POST", RUNS, json.dumps(binding), {"Origin": origin, "Content-Type": "application/json"})
        with client.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin)
            run = json.load(response)
        self.assertEqual({k: run[k] for k in binding}, binding)
        self.assertFalse(run["stale_simulation"])
        self.assertFalse(self.peer.actions)

    def test_frozen_plan_survives_later_syncs_and_reports_uncached_revisions(self):
        plan = self.plan()
        self.assertNotEqual(self.runtime.sync_snapshot().snapshot_id, plan["snapshot_id"])
        before = self.hashes()
        run = self.request("POST", data={"plan_id": plan["plan_id"], "title": "Shift comparison"})
        self.assertEqual(run["snapshot_id"], plan["snapshot_id"])
        self.assertFalse(run["stale_simulation"], run["stale_reasons"])
        route = RUNS + "/" + run["run_id"]
        at = self.request("GET", route + "/frame?offset_s=0")
        self.assertEqual(at["mode"], "what_if")
        self.assertEqual(at, self.request("GET", route + "/frame?" + urlencode({"at": run["as_of"]})))
        self.peer.state["revisions"]["inventory:stock"] = "revision-after-plan"
        for payload in (self.request("GET", route), self.request("GET")[0],
                        self.request("GET", route + "/frame?offset_s=0")):
            self.assertTrue(payload["stale_simulation"])
            self.assertEqual(payload["status"], "STALE_SIMULATION")
            self.assertIn("inventory:stock", " ".join(payload["stale_reasons"]))
        self.assertEqual(self.hashes(), before)
        self.assertFalse(self.peer.actions)
        self.assertFalse(any(body is not None for _, body in self.peer.requests))

    def test_station_observation_alone_retires_the_bound_forecast(self):
        hub = self.server.twin
        registered = dict(example("push")["register"], callback_base_url=self.peer.url)
        hub.receive("register", registered)
        plan = self.plan()
        run = self.request("POST", data={"plan_id": plan["plan_id"]})
        self.assertFalse(run["stale_simulation"])
        event = dict(example("push")["station_event"], source_id=hub.plant, stream_id="mes", sequence_no=2,
                     kind="operation_start", resource_id="machine-form", operation_id="form", unit_id="VIN-02",
                     occurred_at=run["as_of"])
        del event["buffer_id"]
        hub.receive("ingest/station-events", event)
        frame = self.request("GET", RUNS + "/" + run["run_id"] + "/frame?offset_s=0")
        self.assertTrue(frame["stale_simulation"])
        self.assertIn("mes", " ".join(frame["stale_reasons"]))
        self.assertFalse(self.peer.actions)

    def test_plane_a_telemetry_heartbeat_preserves_forecast_until_machine_fault(self):
        plane_a = "/api/southbound/v1/"
        push = example("push")
        self.request("POST", plane_a + "register", dict(push["register"], callback_base_url=self.peer.url))
        mirror = self.server.twin.sync()
        clock = self.enterContext(patch("tests.fakes.twin_planning.datetime"))
        clock.now.return_value = datetime.fromisoformat(mirror["as_of"]) + timedelta(seconds=1)
        self.peer.state["telemetry"][1]["state"] = "running"
        cut = self.server.twin.reader.snapshot()
        self.assertNotEqual(cut["snapshot_id"], mirror["snapshot_id"])
        run = self.request("POST", data={"snapshot": cut, "candidate_allocations": []})
        self.assertFalse(run["stale_simulation"], run["stale_reasons"])
        route = RUNS + "/" + run["run_id"]
        sample = cut["telemetry"][0]

        def ingest(step, state):
            observed = (datetime.fromisoformat(sample["observed_at"]) + timedelta(seconds=step)).isoformat()
            seq = cut["event_watermarks"]["telemetry"] + step
            packet = dict(push["telemetry"], source_id=cut.get("source_id", cut["plant_namespace"]),
                          sequence_no=seq, event_id=f"telemetry-{seq}", occurred_at=observed,
                          samples=[dict(sample, state=state, observed_at=observed)])
            receipt = self.request("POST", plane_a + "ingest/telemetry", packet)
            self.assertEqual(receipt["acked_sequence_no"], seq)
            self.assertFalse(receipt["late_ignored"])

        ingest(1, sample["state"])
        result = self.request("GET", route)
        self.assertFalse(result["stale_simulation"], result["stale_reasons"])
        self.assertEqual(result["status"], "READY")

        ingest(2, "fault")
        result = self.request("GET", route)
        self.assertTrue(result["stale_simulation"])
        self.assertEqual(result["status"], "STALE_SIMULATION")
        self.assertEqual(result["stale_reasons"], ["telemetry." + sample["resource_id"]])

    def test_plane_b_timestamp_jitter_preserves_forecast_but_measurement_drift_retires_it(self):
        state = self.peer.state
        state["revisions"]["plant:measurements"] = "m1"
        cut = self.server.twin.sync()
        run = self.request("POST", data={"snapshot_id": cut["snapshot_id"], "candidate_allocations": []})
        route = RUNS + "/" + run["run_id"]
        sample, *others = cut["telemetry"]
        observed = datetime.fromisoformat(sample["observed_at"])
        self.peer.old_sample = (observed - timedelta(seconds=1)).isoformat()
        with patch.dict(state["event_watermarks"], telemetry=cut["event_watermarks"]["telemetry"] + 1):
            result = self.request("GET", route)
            self.assertFalse(result["stale_simulation"], result["stale_reasons"])

        self.peer.old_sample = sample["observed_at"]
        for change in ({"metrics": dict(sample["metrics"], power_kw=0)}, {"alarm_code": 17},
                       {"telemetry_stale": True}, {"metrics": dict(sample["metrics"], stale=True)}, None):
            rows = [dict(sample, **change), *others] if change is not None else others
            with self.subTest(change=change), patch.dict(state, telemetry=rows):
                result = self.request("GET", route)
                self.assertTrue(result["stale_simulation"])
                self.assertIn("telemetry." + sample["resource_id"], result["stale_reasons"])

        state["revisions"]["plant:measurements"] = "m2"
        result = self.request("GET", route)
        self.assertTrue(result["stale_simulation"])
        self.assertIn("revisions.plant:measurements", result["stale_reasons"])

    def test_reject_mismatched_cut_and_serve_explicit_snapshot_ids(self):
        first = self.server.twin.sync()
        plan = self.plan()
        self.server.twin.sync()
        for supplied in ({"snapshot_id": first["snapshot_id"]}, {"snapshot": first}):
            reply = self.request("POST", data={"plan_id": plan["plan_id"], **supplied}, expected=409)
            self.assertEqual(reply["error"]["code"], "SNAPSHOT_MISMATCH")
        run = self.request("POST", data={"snapshot_id": first["snapshot_id"], "candidate_allocations": []})
        self.assertEqual(run["snapshot_id"], first["snapshot_id"])
        changed = {**first, "orders": [dict(first["orders"][0], quantity=12)]}
        for payload in ({"snapshot": changed, "candidate_allocations": []},
                        {"snapshot": first, "candidate_allocations": [], "snapshot_id": "other"}):
            self.assertEqual(self.request("POST", data=payload, expected=409)["error"]["code"], "SNAPSHOT_MISMATCH")
        posted = self.request("POST", data={"snapshot": first, "candidate_allocations": []})
        self.assertEqual(posted["snapshot_id"], first["snapshot_id"])
        self.assertEqual(len(self.request("GET")), 2)
        self.request("GET", RUNS + "/" + run["run_id"] + "/frame?offset_s=0&offset_s=1", expected=422)
        self.request("POST", RUNS + "/" + run["run_id"], data={}, expected=405)
        self.request("GET", RUNS + "/missing", expected=404)
        self.assertFalse(self.peer.actions)

    def test_explicit_only_cut_is_session_addressable_and_scoped_to_its_source(self):
        supplied = dict(self.server.twin.sync(), snapshot_id="isolated-cut")
        run = self.request("POST", data={"snapshot": supplied, "candidate_allocations": []})
        again = self.request("POST", data={"snapshot_id": "isolated-cut", "candidate_allocations": []})
        self.assertEqual(run["metrics"], again["metrics"])
        for change, code in (({"source_id": "other-source"}, "SCOPE_MISMATCH"),
                             ({"plant_namespace": "plant.other"}, "SCOPE_MISMATCH"),
                             ({"revisions": {"inventory:stock": "different"}}, "SNAPSHOT_MISMATCH")):
            reply = self.request("POST", data={"snapshot": dict(supplied, **change),
                                                "candidate_allocations": []}, expected=409)
            self.assertEqual(reply["error"]["code"], code)
        self.assertEqual(len(self.request("GET")), 2)

    def test_independent_same_second_hub_refresh_marks_an_existing_run_stale(self):
        hub = self.server.twin
        cut = hub.sync()
        run = self.request("POST", data={"snapshot": cut, "candidate_allocations": []})
        self.assertFalse(run["stale_simulation"])
        changed = dict(cut, snapshot_id=cut["snapshot_id"] + "-revised",
                       revisions={**cut["revisions"], "inventory:stock": "updated-at-hub"})
        with patch.object(hub.reader, "snapshot", return_value=changed):
            hub.sync()
        run = self.request("GET", RUNS + "/" + run["run_id"])
        self.assertTrue(run["stale_simulation"])

        self.assertIn("revisions.inventory:stock", run["stale_reasons"])

    def test_malformed_allocations_and_assumptions_return_structured_errors(self):
        cut = self.server.twin.sync()
        row = {"order_id": "ORDER-A", "operation_id": "form"}
        base = {"snapshot_id": cut["snapshot_id"], "candidate_allocations": []}
        for candidate in ({}, {"order_id": "ORDER-A"}, dict(row, start_s=0.5), dict(row, resource_ids="machine-form")):
            reply = self.request("POST", data=dict(base, candidate_allocations=[candidate]), expected=422)
            self.assertEqual(reply["error"]["code"], "SCHEMA_INVALID")
        for assumption in ({"ad_hoc_unavailable_windows": [1]}, {"ad_hoc_unavailable_windows": [{}]},
                           {"ad_hoc_unavailable_windows": [{"resource_id": "machine-form", "start_s": True}]},
                           {"material_delays": [{"supply_id": "part", "delay_s": "10"}]}):
            reply = self.request("POST", data=dict(base, assumptions=assumption), expected=422)
            self.assertEqual(reply["error"]["code"], "SCHEMA_INVALID")
        self.assertEqual(self.request("GET"), [])

    def test_concurrent_explicit_runs_cannot_rebind_one_snapshot_id(self):
        supplied = dict(self.server.twin.sync(), snapshot_id="concurrent")
        cuts = [supplied, dict(supplied, revisions={**supplied["revisions"], "inventory:stock": "other"})]
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda cut: self.request("POST", expected=None,
                                data={"snapshot": cut, "candidate_allocations": []}), cuts))
        self.assertEqual(sorted(status for status, _ in replies), [200, 409])
        self.assertEqual(next(r for code, r in replies if code == 409)["error"]["code"], "SNAPSHOT_MISMATCH")
        self.assertEqual(len(self.request("GET")), 1)

    def test_adapter_cannot_replace_an_existing_plans_wire_cut(self):
        plan = self.plan()
        original = self.peer.call

        def reused(path, body, headers):
            status, wire = original(path, body, headers)
            if "snapshot?" in path:
                wire["snapshot_id"] = plan["snapshot_id"]
            return status, wire

        self.peer.state["revisions"]["inventory:stock"] = "changed"
        with patch.object(self.peer, "call", reused):
            reply = self.server.mcp._request("tools/call", dict(name="iuos_plan_schedule", arguments={}))
        self.assertTrue(reply["isError"])
        self.assertIn("snapshot identifier was reused", reply["content"][0]["text"])
        run = self.request("POST", data={"plan_id": plan["plan_id"]})
        self.assertEqual(run["snapshot_id"], plan["snapshot_id"])
        self.assertNotEqual(run["revisions"]["inventory:stock"], "changed")
        self.assertTrue(run["stale_simulation"])

    def test_legacy_digest_only_cut_recovers_only_the_identical_live_payload(self):
        hub = self.server.twin
        frozen = hub.sync()
        sid = frozen["snapshot_id"]
        with hub.lock, hub.store.db:
            hub.store.db.execute("DELETE FROM snapshot_payloads WHERE id=?", (sid,))
        self.assertIsNone(hub.store.frozen_snapshot(sid))
        self.assertIsNotNone(hub.store.db.execute("SELECT hash FROM snapshots WHERE id=?", (sid,)).fetchone())
        before = self.hashes()
        request = {"snapshot_id": sid, "candidate_allocations": []}
        self.request("POST", data=request, expected=404)  # Provider already issued a different ID.
        original = self.peer.call

        def same_id(path, body, headers):
            status, _ = original(path, body, headers)
            return status, payload

        with patch.object(self.peer, "call", same_id):
            payload = dict(frozen, revisions={**frozen["revisions"], "inventory:stock": "different"})
            reply = self.request("POST", data=request, expected=409)
            self.assertEqual(reply["error"]["code"], "SNAPSHOT_MISMATCH")
            payload = frozen
            run = self.request("POST", data=request)
        self.assertEqual(run["snapshot_id"], sid)
        self.assertEqual(self.hashes(), before)
        self.assertIsNone(hub.store.frozen_snapshot(sid))
        self.assertFalse(self.peer.actions)


class ScopedSimulationHttp(HttpFixture):
    model = "discrete_job_shop"

    def test_partial_plan_preserves_other_orders_aps_assignments(self):
        state = self.peer.state
        shift = datetime.now(UTC).replace(microsecond=0)
        state["plant"]["shift_start"] = shift.isoformat()
        state["orders"][0]["due_at"] = (shift + timedelta(seconds=state["orders"][0]["due_s"])).isoformat()
        state["orders"].append(dict(state["orders"][0], order_id="outside-scope"))
        state["units"].append(dict(state["units"][0], unit_id="outside-unit", order_id="outside-scope"))
        for domain in ("schedule", "execution", "order"):
            state["revisions"][domain + ":outside-scope"] = "v1"
        for op, offset in (("form", 500), ("finish", 635)):
            start = shift + timedelta(seconds=offset)
            state["schedules"].append(dict(allocation_id=op, order_id="outside-scope", operation_id=op,
                quantity=1, resource_ids=["machine-" + op], starts_at=start.isoformat(),
                ends_at=(start + timedelta(seconds=60)).isoformat()))
        plan = self.plan(work_order_ids=["ORDER-A"])
        self.assertTrue(plan["feasible"], plan)
        self.assertEqual(plan["order_ids"], ["ORDER-A"])
        run = self.request("POST", data={"plan_id": plan["plan_id"]})
        external = [[r for r in run["tracks"][name]["operations"] if r["order_id"] == "outside-scope"]
                    for name in ("baseline", "candidate")]
        self.assertEqual(external[0], external[1])
        self.assertEqual(len(external[0]), 2)
        cut = datetime.fromisoformat(run["as_of"])
        self.assertEqual(external[1][0]["start_s"], int((shift - cut).total_seconds()) + 500)
