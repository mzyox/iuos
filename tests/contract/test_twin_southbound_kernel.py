"""Both scheduling models reach independent verification and Ring-0 over protocol v1."""

from dataclasses import replace
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.mcp_server import McpRouter
from tests.fakes.twin_planning import serve_planning_peer
from tests.helpers.rework_cases import rework_view


ROOT = Path(__file__).resolve().parents[2]


class SouthboundKernel(TestCase):
    def open(self, model):
        secret = token_hex(32)
        self.enterContext(patch.dict("os.environ", {"IUOS_T2_FIXTURE_KEY": secret}))
        peer = self.enterContext(serve_planning_peer(model, secret))
        base = load_config(ROOT / "iuos.toml.example")
        settings = {"runtime": {}, "southbound": {"adapter_url": peer.url, "dispatch_key_env": "IUOS_T2_FIXTURE_KEY"}}
        config = replace(base, raw_config=settings, plant_namespace=peer.state["plant_namespace"],
                         timezone=peer.state["plant"]["plant_timezone"], planning_model=model,
                         state_dir=Path(self.enterContext(TemporaryDirectory())))
        runtime = build_runtime(config)
        self.addCleanup(runtime.close)
        return peer, runtime, McpRouter(runtime)

    def call(self, mcp, tool, **args):
        reply = mcp._request("tools/call", dict(name="iuos_" + tool, arguments=args))
        self.assertFalse(reply["isError"], reply)
        return reply["structuredContent"]

    def stage(self, mcp, control=False):
        candidate = self.call(mcp, "plan_schedule")
        self.assertTrue(candidate["feasible"], candidate)
        first, last = sorted(candidate["operations"], key=lambda r: r["start_s"])
        self.assertGreaterEqual(last["start_s"] - first["end_s"], 75)
        cert = self.call(mcp, "verify_plan", plan_id=candidate["plan_id"], include_plc_codegen=control)
        self.assertEqual(cert["smt_status"], "UNSAT", cert)
        ticket = self.call(mcp, "stage_dispatch", plan_id=candidate["plan_id"], cert_id=cert["cert_id"])
        self.assertEqual((ticket["snapshot_id"], cert["snapshot_id"]), (candidate["snapshot_id"],) * 2)
        return ticket

    def test_both_models_bind_original_cut_and_commit_only_after_approval(self):
        for model in ("flow_sequence", "discrete_job_shop"):
            with self.subTest(model=model):
                peer, runtime, mcp = self.open(model)
                control = model == "discrete_job_shop"
                if not control:
                    flow = runtime.sync_snapshot().planning.flow
                    self.assertEqual(flow.lines["machine-form"].max_run, 2)
                    self.assertEqual(flow.run_length_bounds["machine-form"].maximum, 2)
                ticket = self.stage(mcp, control)
                self.assertEqual(peer.actions, [])
                result = runtime.coordinator.decide(ticket["approval_id"], True, "workstation")
                self.assertEqual(result.status, "committed", runtime.wal_store.get_transaction(result.tx_id))
                targets = ["schedule", "execution"] + (["control"] if control else [])
                self.assertEqual(peer.actions, [("commit", t) for t in targets])
                for path, body in peer.requests:
                    if "/commits?" in path:
                        self.assertEqual(body["plan_snapshot_id"], ticket["snapshot_id"])
                self.assertTrue(runtime.ring0.verify_audit_chain())

    def test_unverified_and_revised_cuts_are_rejected_at_each_boundary(self):
        peer, runtime, mcp = self.open("discrete_job_shop")
        peer.state["consistency"] = "unverified"
        with self.assertRaisesRegex(ValueError, "revision_checked"):
            mcp._plan_schedule()
        peer.state["consistency"] = "revision_checked"
        plan = mcp._plan_schedule()
        peer.state["consistency"] = "unverified"
        with self.assertRaisesRegex(ValueError, "revision_checked"):
            mcp._verify_plan(plan.plan_id)
        peer.state["consistency"] = "revision_checked"
        proof = mcp._verify_plan(plan.plan_id)
        peer.state["revisions"]["inventory:stock"] = "changed"
        with self.assertRaisesRegex(ValueError, "revision vector"):
            mcp._stage_dispatch(plan.plan_id, proof.cert_id)
        ticket = self.stage(mcp)
        peer.state["consistency"] = "unverified"
        result = runtime.coordinator.decide(ticket["approval_id"], True, "workstation")
        self.assertEqual(result.status, "rolled_back")
        self.assertEqual(peer.actions, [])

    def test_missing_plc_capability_and_aged_samples_cannot_authorize_dispatch(self):
        peer, runtime, mcp = self.open("discrete_job_shop")
        plan = mcp._plan_schedule()
        peer.control_available = False
        with self.assertRaisesRegex(ValueError, "PLC"):
            mcp._verify_plan(plan.plan_id, True)
        peer.old_sample = "2020-01-01T00:00:00+00:00"
        self.assertFalse(mcp._verify_plan(plan.plan_id).verified)
        graph = runtime.sync_snapshot()
        self.assertTrue(all(s.measurements["stale"] for s in graph.telemetry))
        self.assertFalse(mcp._plan_schedule().feasible)
        self.assertFalse(peer.actions)

    def test_rework_and_repair_without_a_remaining_rework_route_are_refused(self):
        peer, _, mcp = self.open("flow_sequence")
        for status in ("repair", "rework"):
            with self.subTest(status=status):
                peer.state["units"][0]["status"] = status
                reply = mcp._request("tools/call", {"name": "iuos_plan_schedule", "arguments": {}})
                self.assertTrue(reply["isError"])
                self.assertEqual(reply["structuredContent"]["unsupported"]["missing_rework_route"], ["VIN-02"])
        self.assertFalse(peer.actions)

    def test_explicit_rework_route_dispatches_both_inspections_over_protocol_v1(self):
        for model in ("discrete_job_shop", "flow_sequence"):
            with self.subTest(model=model):
                peer, runtime, mcp = self.open(model)
                plant = peer.state["plant_namespace"]
                peer.state = rework_view(model, status="repair")
                peer.state["plant_namespace"] = peer.state["plant"]["plant_namespace"] = plant
                plan = self.call(mcp, "plan_schedule")
                cert = self.call(mcp, "verify_plan", plan_id=plan["plan_id"])
                self.assertTrue(cert["verified"], cert["violations"])
                ticket = self.call(mcp, "stage_dispatch", plan_id=plan["plan_id"], cert_id=cert["cert_id"])
                result = runtime.coordinator.decide(ticket["approval_id"], True, "workstation")
                self.assertEqual(result.status, "committed", runtime.wal_store.get_transaction(result.tx_id))
                graph = runtime.sync_snapshot()
                for rows in (graph.executions.values(), graph.schedules.values()):
                    self.assertEqual({(r.operation_instance_id, r.visit_index) for r in rows if r.operation_id == "inspect"},
                                     {("U-inspect-1", 1), ("U-inspect-2", 2)})

    def test_all_held_work_is_verified_without_a_dispatchable_schedule(self):
        peer, _, mcp = self.open("flow_sequence")
        peer.state["units"][0]["status"] = "hold"
        plan = self.call(mcp, "plan_schedule")
        self.assertTrue(plan["feasible"])
        self.assertFalse(plan["dispatch_executable"])
        self.assertEqual(plan["operations"], [])
        cert = self.call(mcp, "verify_plan", plan_id=plan["plan_id"])
        self.assertTrue(cert["verified"])
        refusal = mcp._request("tools/call", {"name": "iuos_stage_dispatch", "arguments": {
            "plan_id": plan["plan_id"], "cert_id": cert["cert_id"]}})
        self.assertTrue(refusal["isError"])
        self.assertFalse(peer.actions)

    def test_lost_commit_response_replays_identical_request_once(self):
        peer, runtime, mcp = self.open("discrete_job_shop")
        ticket = self.stage(mcp)
        peer.lose_first_ack = "execution"
        outcome = runtime.coordinator.decide(ticket["approval_id"], True, "workstation")
        self.assertEqual(outcome.status, "committed")
        for r in mcp._tools["iuos_approval_status"](ticket["approval_id"]).receipts:
            self.assertEqual(set(r.compensation), {"receipt_id"})
        self.assertEqual(peer.actions, [("commit", "schedule"), ("commit", "execution")])
        attempts = [b for path, b in peer.requests if "/commits?" in path and b["target"] == "execution"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])

    def test_control_conflict_compensates_execution_then_schedule(self):
        peer, runtime, mcp = self.open("discrete_job_shop")
        ticket = self.stage(mcp, control=True)
        peer.fail_target = "control"
        result = runtime.coordinator.decide(ticket["approval_id"], True, "workstation")
        self.assertEqual(result.status, "rolled_back", runtime.wal_store.get_transaction(result.tx_id))
        self.assertEqual(peer.actions, [("commit", "schedule"), ("commit", "execution"),
                                        ("compensate", "execution"), ("compensate", "schedule")])
        self.assertFalse(peer.state["schedules"] or peer.state["executions"])
        with self.assertRaises(PermissionError):
            runtime.adapters.schedule.prepare_write((), {})

    def test_control_readback_distinguishes_staleness_from_a_changed_measurement(self):
        for metrics, outcome in (({"stale": True}, "committed"),
                                 ({"stale": True, "spindle_temp_c": 75}, "rolled_back")):
            with self.subTest(metrics=metrics):
                peer, runtime, mcp = self.open("discrete_job_shop")
                ticket = self.stage(mcp, control=True)
                original_call = peer.call

                def during_compile(path, body, headers):
                    status, reply = original_call(path, body, headers)
                    if status == 200 and "/commits?" in path and body["target"] == "control":
                        target = next(r for r in peer.state["control"] if r["resource_id"] in body["payload"]["resource_ids"])
                        target["registers"]["setpoint"] = 42
                        peer.state["revisions"]["plant:measurements"] = "post-compile-registers"
                        sample = peer.state["telemetry"][0]
                        sample["metrics"] = {**sample["metrics"], **metrics}
                    return status, reply

                with patch.object(peer, "call", side_effect=during_compile):
                    result = runtime.coordinator.decide(ticket["approval_id"], True, "workstation")
                transaction = runtime.wal_store.get_transaction(result.tx_id)
                self.assertEqual(result.status, outcome, transaction.steps[-1].error)
                if outcome == "rolled_back":
                    self.assertIn("revision change", transaction.steps[-1].error)
