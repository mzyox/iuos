"""Exercise white-box scheduling over the shared MCP wire contract and real approval boundary."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.mcp_server import McpRouter
from tests.fakes.industrial import build_fake_bundle
from tests.unit.test_planning_contract import ROOT, at, simple


class PlanningTools(TestCase):
    def setUp(self):
        temp = Path(self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp")))
        config = replace(load_config(ROOT / "iuos.toml.example"), state_dir=temp)
        self.runtime = build_runtime(config, adapters=build_fake_bundle())
        self.addCleanup(self.runtime.close)
        self.graph = simple()
        self.runtime.source.sync_graph = lambda *_: self.graph
        self.runtime.coordinator._sync_graph = self.runtime.source.sync_graph
        self.router = McpRouter(self.runtime)

    def call(self, name, *, error=False, **options):
        reply = self.router._request("tools/call", {"name": "iuos_" + name, "arguments": options})
        self.assertEqual(reply["isError"], error, reply)
        return reply["structuredContent"]

    def test_outage_threshold_soft_due_and_approval(self):
        window = dict(resource_id="O1", starts_at=at(self.graph, 0), ends_at=at(self.graph, 13), reason="inspection")
        request = dict(ad_hoc_unavailable_windows=[window], objective="makespan")
        hard = self.call("plan_schedule", **request, diagnose_thresholds=True)
        self.assertFalse(hard["feasible"])
        self.assertTrue(hard["infeasibility_explanation"]["sufficient_conflict_set"])
        self.assertEqual(hard["critical_thresholds"][0]["earliest_feasible_due_s"], 88)
        soft = self.call("plan_schedule", **request, allow_tardiness=True)
        self.assertEqual(soft["operations"][0]["start_s"], 13)
        self.assertEqual(soft["ad_hoc_unavailable_windows"], [window])
        proof = self.call("verify_plan", plan_id=soft["plan_id"])
        self.assertEqual(proof["smt_status"], "UNSAT")
        self.assertEqual(proof["covered_constraints"], soft["covered_constraints"])
        ticket = self.call("stage_dispatch", plan_id=soft["plan_id"], cert_id=proof["cert_id"])
        self.assertEqual(ticket["ad_hoc_unavailable_windows"], [window])
        self.assertEqual((ticket["tardiness_s"], ticket["total_tardiness_s"]), ({"J": 28}, 56))
        self.assertEqual(ticket["status"], "pending")

    def test_unknown_extension_and_incompatible_strategy_have_actionable_errors(self):
        failure = self.call("plan_schedule", error=True, strategy="flow_sequence")
        self.assertIn("operation_dag", failure["unsupported"])
        self.graph = replace(self.graph, constraints=({"kind": "max_wait_s", "object_id": "cure"},))
        refusal = self.call("plan_schedule", error=True)
        self.assertEqual(refusal["unsupported"], {"max_wait_s": ["cure"]})
        self.assertFalse(self.runtime.plans)


class RerouteContract(TestCase):
    def test_outage_is_verified_without_a_write_lease_on_the_unused_machine(self):
        from datetime import timedelta
        from tests.fakes.industrial import snapshots_at_shift_start
        from iuos.engine.saga import dispatch_targets

        start = self.enterContext(snapshots_at_shift_start())
        ports = build_fake_bundle()
        line = ports.schedule.resources["M1"]
        ports.schedule.resources["M2"] = replace(line, resource_id="M2")
        temp = Path(self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp")))
        config = replace(load_config(ROOT / "iuos.toml.example"), state_dir=temp, timezone="UTC")
        runtime = build_runtime(config, adapters=ports)
        self.addCleanup(runtime.close)
        router = McpRouter(runtime)

        def call(name, **args):
            result = router._request("tools/call", {"name": "iuos_" + name, "arguments": args})
            self.assertFalse(result["isError"], result["content"])
            return result["structuredContent"]

        window = dict(resource_id="M1", starts_at=start.isoformat(),
                      ends_at=(start + timedelta(hours=3)).isoformat(), reason="maintenance")
        plan = call("plan_schedule", order_ids=["ORD-A"], ad_hoc_unavailable_windows=[window])
        candidate = runtime.plans[plan["plan_id"]]
        self.assertEqual(dispatch_targets(candidate)[1], ("M2", "M3"))
        proof = call("verify_plan", plan_id=candidate.plan_id)
        self.assertTrue(proof["verified"], proof)
        ticket = call("stage_dispatch", plan_id=candidate.plan_id, cert_id=proof["cert_id"])
        self.assertEqual(ticket["ad_hoc_unavailable_windows"], [window])
        self.assertEqual(runtime.coordinator.decide(ticket["approval_id"], True, "operator").status, "committed")
        self.assertEqual(ports.execution.read_executions()[0].resource_id, "M2")
