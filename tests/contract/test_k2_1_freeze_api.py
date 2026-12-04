"""Exercise freeze inputs through the public tool router using an isolated kernel runtime."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.mcp_server import McpRouter
from iuos.engine import verify_plan
from iuos.ring0 import RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class FreezeApiContract(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.enterContext(snapshots_at_shift_start())
        state = self.enterContext(TemporaryDirectory(dir=root / ".tmp"))
        config = replace(load_config(root / "iuos.toml.example"), state_dir=Path(state))
        ring = self.enterContext(RustRing0Bridge())
        self.runtime = build_runtime(config, adapters=build_fake_bundle(), ring0=ring)
        self.addCleanup(self.runtime.close)
        self.router = McpRouter(self.runtime)

    def request(self, name, **args):
        packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        _, reply, _ = self.router.handle_jsonrpc(packet, {})
        return reply

    def call(self, name, **args):
        result = self.request(name, **args)["result"]
        self.assertFalse(result["isError"], result["content"])
        return result["structuredContent"]

    def test_retained_baseline_roundtrip_and_independent_replay(self):
        options = dict(order_ids=["ORD-A"], horizon_min=120)
        initial = self.call("iuos_plan_schedule", **options)
        frozen = self.call("iuos_plan_schedule", **options, freeze_horizon_s=7200,
                           baseline_plan={"plan_id": initial["plan_id"]})
        self.assertEqual(frozen["baseline_plan_id"], initial["plan_id"])
        self.assertEqual(frozen["operations"], initial["operations"])
        self.assertTrue(frozen["has_baseline"])
        self.assertEqual(frozen["frozen_violations_count"], 0)
        self.assertNotIn("baseline_operations", frozen)
        cert = self.call("iuos_verify_plan", plan_id=frozen["plan_id"])
        self.assertTrue(cert["verified"], cert["violations"])
        self.assertIn("freeze_window", cert["checked_invariants"])
        plan = self.runtime.plans[frozen["plan_id"]]
        graph, _ = self.runtime.planning_cut(["ORD-A"])
        changed = replace(plan, freeze_horizon_s=0, baseline_plan_id=None, baseline_operations=(), has_baseline=False)
        self.assertFalse(verify_plan(changed, graph).verified)
        snapshot = self.call("iuos_snapshot", order_ids=["ORD-A"])
        self.assertEqual(snapshot["planning"]["candidate_plan"]["freeze_horizon_s"], 7200)

    def test_rejects_invalid_windows_and_unknown_baseline_references(self):
        for value in (-1, True, 2.5):
            with self.subTest(value=value):
                response = self.request("iuos_plan_schedule", freeze_horizon_s=value)
                self.assertEqual(response["error"]["code"], -32602)
        result = self.request("iuos_plan_schedule", baseline_plan_id="missing")["result"]
        self.assertTrue(result["isError"])
        self.assertFalse(self.runtime.plans)
