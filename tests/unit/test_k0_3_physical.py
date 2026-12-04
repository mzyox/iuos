"""K0.3 constraint preservation across raw protocol, planner inputs and verification."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import json
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.domain.flow import FlowSpec
from southbound_bridge.positions import physical_view
from tests.fakes.k0_snapshots import example, schedulable_view, translate


MODELS = ("discrete_job_shop", "flow_sequence")


class PhysicalCoverageTests(TestCase):
    def test_native_flow_buffer_policy_and_intake_round_trip(self):
        path = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        scene = json.loads(path.read_text(encoding="utf-8"))
        policy = dict(allow_resequence=False, max_swap_window=0)
        scene["buffers"]["PA"].update(kind="soak_rack", resequence_policy=policy, intake_window_s=20, intake_limit=3)
        spec = FlowSpec.from_source(scene)
        buf = spec.inter_stage_buffers["PA"]
        self.assertEqual((buf.kind, buf.resequence_policy, buf.intake_window_s, buf.intake_limit),
                         ("soak_rack", policy, 20, 3))
        self.assertEqual(spec.to_source()["buffers"]["PA"], scene["buffers"]["PA"])

    def test_flow_refuses_an_intake_limit_without_a_positive_time_window(self):
        view = schedulable_view("flow_sequence")
        view["buffers"][0].update(intake_limit=1, intake_window_s=0)
        self._reject(view, "buffer_intake_window")

    def test_bridge_aggregate_inventory_has_no_invented_fifo_order(self):
        view = schedulable_view("flow_sequence")
        view["units"].append(dict(view["units"][0], unit_id="other-unit"))
        view["orders"][0]["quantity"] = 2
        row = view["buffers"][0]
        for key in ("kind", "lanes", "resequence_policy"):
            row.pop(key)
        physical_view(view, {})
        self.assertEqual(row["kind"], "random_access")
        self.assertTrue(row["resequence_policy"]["allow_resequence"])
        self.assertGreaterEqual(row["resequence_policy"]["max_swap_window"], 2)
        graph = translate(view)
        plan = plan_schedule(graph, approval_lead_seconds=0)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)

    def _reject(self, view, *domains):
        model = view["plant"]["planning_model"]
        base = translate(schedulable_view(model))
        candidate = plan_schedule(base, approval_lead_seconds=0)
        self.assertTrue(candidate.feasible)
        graph = translate(view)
        with self.assertRaises(CoverageError) as exc:
            plan_schedule(graph)
        self.assertTrue(set(domains) <= exc.exception.unsupported.keys(), exc.exception.unsupported)
        cert = verify_plan(candidate, graph)
        self.assertFalse(cert.verified)
        for domain in domains:
            self.assertIn(domain, str(cert.violations))
        return graph

    def test_buffer_fields_survive_into_typed_inputs_and_are_independently_audited(self):
        for model in MODELS:
            with self.subTest(model=model):
                view = schedulable_view(model)
                row = view["buffers"][0]
                policy = dict(allow_resequence=False, max_swap_window=0)
                row.update(kind="soak_rack", resequence_policy=policy, intake_limit=2, intake_window_s=60)
                graph = self._reject(view, "buffer_soak_rack")
                spec = graph.planning
                buf = spec.flow.inter_stage_buffers["queue"] if spec.flow else spec.inter_stage_buffers[0]
                self.assertEqual((buf.kind, buf.resequence_policy, buf.intake_limit, buf.intake_window_s),
                                 ("soak_rack", policy, 2, 60))
                changed = replace(buf, kind="random_access")
                if spec.flow:
                    spec = replace(spec, flow=replace(spec.flow, inter_stage_buffers={"queue": changed}))
                else:
                    spec = replace(spec, inter_stage_buffers=(changed,))
                with self.assertRaises(FidelityError):
                    verify_input_fidelity(view, replace(graph, planning=spec))

    def test_multi_lane_no_resequence_and_discrete_random_access_order_are_refused(self):
        for model, kind in ((MODELS[0], "random_access"), (MODELS[0], "multi_lane"), (MODELS[1], "multi_lane")):
            with self.subTest(model=model, kind=kind):
                view = schedulable_view(model)
                view["buffers"][0].update(kind=kind, resequence_policy=dict(allow_resequence=False, max_swap_window=0))
                self._reject(view, "buffer_resequence_policy")

    def test_overlapping_earmarked_receipts_preserve_order_and_end_issue_in_the_planner_input(self):
        for model in MODELS:
            with self.subTest(model=model):
                view = schedulable_view(model)
                stock = deepcopy(example("assembly")["materials"])
                first = stock["requirements"][0]
                oid = view["orders"][0]["order_id"]
                first.update(order_id=oid, operation_id="finish", allowed_warehouse_ids=["line-side", "extra"], consume_at="end")
                stock["requirements"].append(dict(first, demand_id="second", allowed_warehouse_ids=["line-side"]))
                stock["supplies"][0].update(order_id=oid, operation_id="finish")
                view["materials"] = stock
                graph = translate(view)
                failed = plan_schedule(graph, approval_lead_seconds=0)
                self.assertEqual(failed.status, "INFEASIBLE")  # Two net issues compete for the same single unit.
                stock["supplies"][0].update(available=2, on_hand=2)
                graph = translate(view)
                plan = plan_schedule(graph, approval_lead_seconds=0)
                self.assertTrue(plan.feasible)
                self.assertTrue(verify_plan(plan, graph).verified)
                self.assertEqual({r["demand_id"] for r in plan.material_lot_allocations}, {first["demand_id"], "second"})
                self.assertEqual(sum(r["allocated_quantity"] for r in plan.material_lot_allocations), 2)
                self.assertTrue(plan.dispatch_executable)
                if graph.planning.flow:
                    inputs = graph.planning.flow.time_phased_materials
                    self.assertIsNotNone(inputs)
                    self.assertTrue(all(r["order_id"] == oid and r["consume_at"] == "end" for r in inputs.requirements))
                    self.assertEqual(set(inputs.requirements[0]["allowed_warehouse_ids"]), {"line-side", "extra"})
                    self.assertEqual(inputs.supplies[0]["operation_id"], "finish")
                else:
                    inputs = graph.planning.time_phased_materials
                    self.assertEqual(len(inputs.requirements), 2)
                    self.assertTrue(all(r.order_id == oid and r.consume_at == "end" for r in inputs.requirements))
                    self.assertEqual(set(inputs.requirements[0].allowed_warehouse_ids), {"line-side", "extra"})
                    self.assertEqual(inputs.supplies[0].operation_id, "finish")

    def test_unmapped_station_or_buffer_position_cannot_be_certified(self):
        for model in MODELS:
            for kind, ref in (("station", "machine-form"), ("buffer", "queue")):
                with self.subTest(model=model, kind=kind):
                    view = schedulable_view(model)
                    view["units"][0]["current_position"] = dict(kind=kind, ref_id=ref, lane_id=None, position_index=None)
                    self._reject(view, "unmapped_unit_position")

    def test_discrete_cycle_override_and_ready_assembly_are_always_checked(self):
        view = schedulable_view(MODELS[0])
        view["processes"]["operations"][0]["parameters"]["resource_cycle_s"] = {"machine-form": 2}
        self._reject(view, "resource_cycle_s")
        for model in MODELS:
            with self.subTest(model=model):
                view = schedulable_view(model)
                view["assemblies"] = [dict(parent_unit_id=view["units"][0]["unit_id"], operation_id="finish",
                                           kitting_ready=True, slots=[])]
                self._reject(view, "assembly_kitting")
