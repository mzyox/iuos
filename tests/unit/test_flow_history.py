"""Rolling stage flow respects physical facts and independently rechecks remaining decisions."""

from dataclasses import replace
from datetime import timedelta
from json import loads
from pathlib import Path
from unittest import TestCase

from iuos.adapters.shift_graph import shift_graph
from iuos.domain import ExecutionRecord
from iuos.domain.flow import FlowSpec
from iuos.engine._execution_windows import shift_anchor
from iuos.engine.solver import diagnose_material_shortages, plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.industrial import build_fake_bundle


class HistoryTests(TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        self.scene = loads(source.read_text(encoding="utf-8"))
        self.anchor = shift_anchor(self.scene)

    def at(self, second):
        return (self.anchor + timedelta(seconds=second)).isoformat()

    def record(self, line, index, start, end, state="completed"):
        row = self.scene["vehicles"][index]
        key = f"{line}/{row['id']}"
        return ExecutionRecord(key, row["order"], key, state, 1, line, "old-process",
                               self.at(start), self.at(end), row["id"], actual_starts_at=self.at(start),
                               actual_ends_at=self.at(end) if state == "completed" else "")

    def test_past_short_setup_and_short_run_do_not_disqualify_remaining_work(self):
        scene = self.scene
        scene["vehicles"] = [{**row, "initial": "white", "options": [], "color": color}
                             for row, color in zip(scene["vehicles"], ["white", "blue", "blue"])]
        scene["orders"] = [{**scene["orders"][0], "quantity": 3}]
        # First run contains one unit instead of two. The second setup took 50s instead of 60s.
        locks = self.record("P", 0, 0, 135), self.record("P", 1, 185, 320, "running")
        graph = shift_graph(scene, build_fake_bundle(executions=locks))
        plan = plan_schedule(graph, as_of=self.at(200))
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        self.assertTrue(verify_plan(plan, graph).verified)
        rows = plan.flow_result["stages"]["P"]
        self.assertEqual([r["start_s"] for r in rows[:2]], [0, 185])
        self.assertGreaterEqual(rows[2]["start_s"], 320)
        # The same exception never permits physical overlap.
        overlap = (locks[0], self.record("P", 1, 134, 269, "running"))
        invalid = shift_graph(scene, build_fake_bundle(executions=overlap))
        self.assertFalse(plan_schedule(invalid, as_of=self.at(200)).feasible)

    def test_emergency_batches_release_to_a_different_setup_and_keep_their_trailing_count(self):
        scene = self.scene
        for past, cap in [(1, 2), (3, 2)]:
            with self.subTest(history_length=past):
                colors = ["white"] * past + ["blue", "blue"]
                scene["vehicles"] = [dict(id=f"part-{index}", order="SO-01", model="A", body="GA",
                                          initial="white", options=[], color=color)
                                     for index, color in enumerate(colors)]
                scene["orders"] = [dict(id="SO-01", quantity=len(colors), due_s=2200)]
                scene["buffers"]["WP"]["capacity"] = len(colors)
                scene["paint_run"]["maximum"] = cap
                locks = tuple(self.record("P", i, 135 * i, 135 * (i + 1)) for i in range(past))
                graph = shift_graph(scene, build_fake_bundle(executions=locks))
                plan = plan_schedule(graph, as_of=self.at(135 * past))
                self.assertTrue(plan.feasible)
                self.assertTrue(verify_plan(plan, graph).verified)
                self.assertGreaterEqual(plan.flow_result["stages"]["P"][past]["start_s"], 135 * past + 60)
                # Extending the same run past its cap remains prohibited.
                if past > cap:
                    for unit in scene["vehicles"]:
                        unit["color"] = "white"
                    updated = shift_graph(scene, build_fake_bundle(executions=locks))
                    self.assertFalse(plan_schedule(updated, as_of=self.at(135 * past)).feasible)

    def test_late_order_has_already_used_the_urgent_orders_opening_stock(self):
        scene = self.scene
        scene["vehicles"] = [{**row, "initial": "painted", "options": ["battery"], "order": order}
                             for row, order in zip(scene["vehicles"], ["SO-01", "SO-02"])]
        scene["orders"] = [dict(id="SO-01", quantity=1, due_s=500, tardiness_weight=3),
                           dict(id="SO-02", quantity=1, due_s=2000)]
        scene["materials"]["supplies"][0]["quantity"] = 1
        self.assertEqual(diagnose_material_shortages(shift_graph(scene, build_fake_bundle())), [])
        for state, cutoff in [("running", 50), ("completed", 155)]:
            with self.subTest(state=state):
                locked = self.record("A", 1, 0, 150, state)
                graph = shift_graph(scene, build_fake_bundle(executions=(locked,)))
                row, = diagnose_material_shortages(graph)
                self.assertEqual((row["orders"], row["units"], row["available_qty"]), (["SO-01"], ["V01"], 0))
                self.assertEqual((row["shortage_qty"], row["next_supply"]["available_s"]), (1, 600))
                plan = plan_schedule(graph, as_of=self.at(cutoff))
                self.assertEqual(plan.status, "INFEASIBLE")
                self.assertEqual(plan.material_shortages[0]["shortage_qty"], 1)
                core = plan.infeasibility_explanation["sufficient_conflict_set"]
                self.assertIn("PACK-STD", {r["object_id"] for r in core})
                soft = plan_schedule(graph, as_of=self.at(cutoff), allow_tardiness=True)
                self.assertTrue(verify_plan(soft, graph).verified)
                self.assertEqual((soft.tardiness_s["SO-01"], soft.total_tardiness_s), (250, 750))
                self.assertFalse(verify_plan(replace(soft, total_tardiness_s=0), graph).verified)

    def test_outage_and_threshold_are_verified_at_one_second_resolution(self):
        scene = self.scene
        scene["vehicles"] = scene["vehicles"][:1]
        scene["orders"] = [dict(id="SO-01", quantity=1, due_s=460)]
        graph = shift_graph(scene, build_fake_bundle())
        outage = dict(resource_id="A", starts_at=self.at(0), ends_at=self.at(311), reason="inspection")
        failed = plan_schedule(graph, ad_hoc_unavailable_windows=[outage], diagnose_thresholds=True)
        self.assertEqual(failed.status, "INFEASIBLE")
        self.assertEqual(failed.critical_thresholds[0]["earliest_feasible_due_s"], 461)
        self.assertIn("A", {r["object_id"] for r in failed.infeasibility_explanation["sufficient_conflict_set"]})
        baseline = plan_schedule(graph)
        self.assertFalse(verify_plan(replace(baseline, ad_hoc_unavailable_windows=(outage,)), graph).verified)
        scene["orders"][0]["due_s"] = 461
        graph = shift_graph(scene, build_fake_bundle())
        plan = plan_schedule(graph, ad_hoc_unavailable_windows=[outage])
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual((plan.operations[0].start_s, plan.operations[0].end_s), (311, 461))

    def test_typed_flow_codec_preserves_the_existing_source(self):
        flow = FlowSpec.from_source(self.scene)
        self.assertEqual(flow.to_source(), self.scene)
        self.assertEqual(flow.units[1].route, flow.stages[1:])
        self.assertEqual(flow.inter_stage_buffers["PA"].opening, 2)
