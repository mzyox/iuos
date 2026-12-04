"""Exact hybrid production and cross-segment transfer constraints on one shift clock."""
from copy import deepcopy
from unittest import TestCase

from tests.fakes.hybrid_fixture import hybrid_candidate, hybrid_cut, hybrid_graph, stamp
from iuos.domain.plan_identity import candidate_id
from iuos.engine.solver import CoverageError, plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.batch_fixture import report


class HybridCP(TestCase):
    def test_joint_clock_identity_and_model_metrics(self):
        wire = hybrid_cut()
        plan = hybrid_candidate(wire)
        self.assertEqual((plan.status, plan.objective_score, plan.makespan_s), ("OPTIMAL", 22, 22))
        self.assertFalse(plan.dispatch_executable)
        self.assertEqual(plan.plan_id, candidate_id(plan))
        self.assertEqual(plan.strategy_id, "hybrid_plant")
        self.assertEqual(set(plan.flow_result), {"batches", "handoffs"})
        self.assertEqual(plan.flow_result["batches"][0]["segment_id"], "prep")
        self.assertEqual(list(plan.flow_result["handoffs"]),
                         [dict(h, withdrawn_s=18) for h in wire["topology"]["handoffs"]])
        self.assertEqual({(op.batch_id, op.segment_id, op.slot_id) for op in plan.operations},
                         {("batch-1", "prep", ""), ("", "finish", "slot-0"), ("", "finish", "slot-1")})
        metrics = plan.search_telemetry["hybrid"]
        self.assertTrue(metrics["has_global_bound"])
        self.assertEqual((metrics["mode"], metrics["best_bound"], metrics["gap_pct"]), ("exact", 22, 0))
        self.assertGreater(metrics["variables"], 0)
        self.assertGreater(metrics["constraints"], 0)
        self.assertEqual(metrics["arcs"], 0)

    def test_zero_dwell_still_requires_an_admission_slot(self):
        for size, slots, expected in ((2, 1, 26), (3, 1, 0), (3, 2, 26), (4, 2, 0)):
            with self.subTest(size=size, slots=slots):
                plan = hybrid_candidate(hybrid_cut(size=size, slots=slots, capacity=1))
                self.assertEqual(plan.status, "OPTIMAL" if expected else "INFEASIBLE")
                self.assertEqual(plan.makespan_s, expected)

    def test_transfer_clock_begins_on_actual_release(self):
        for available in (16, 17):
            w = hybrid_cut(available=available)
            self.assertEqual(hybrid_candidate(w).feasible, available == 17)
        w = hybrid_cut(available=22)
        report(w, "running", waiting=True)
        w["topology"]["batches"][0]["cycle"]["unload_windows_s"] = [[18, 20]]
        self.assertEqual(hybrid_candidate(w, 15).makespan_s, 11)
        w["topology"]["handoffs"][1]["transfer_s"] = 3
        self.assertEqual(hybrid_candidate(w, 15).status, "INFEASIBLE")

    def test_max_wait_from_process_end_includes_waiting_for_unload(self):
        w = hybrid_cut(available=24)
        report(w, "completed")
        op = w["processes"]["operations"][1]
        op["parameters"]["max_wait_s"] = 10
        self.assertEqual(hybrid_candidate(w, 16).status, "INFEASIBLE")
        op["parameters"]["max_wait_s"] = 11
        self.assertEqual(hybrid_candidate(w, 16).makespan_s, 12)

    def test_handler_collision_cannot_be_solved_per_segment(self):
        w = hybrid_cut(groups=2, interval=0, capacity=4)
        self.assertEqual(hybrid_candidate(w).status, "INFEASIBLE")
        w = hybrid_cut(groups=2, interval=2, capacity=4)
        self.assertEqual(hybrid_candidate(w).makespan_s, 26)

    def test_slot_calendar_and_parent_quota(self):
        w = hybrid_cut()
        w["topology"]["slots"][0]["unavailable_windows"] = [[stamp(w, 18), stamp(w, 22)]]
        self.assertEqual(hybrid_candidate(w).makespan_s, 26)
        w["resources"][-1]["shift_quota"] = 1
        self.assertEqual(hybrid_candidate(w).status, "INFEASIBLE")

    def test_fifo_order_uses_lot_not_input_order(self):
        w = hybrid_cut(slots=1)
        w["topology"]["handoffs"][0]["lot_id"] = "z"
        w["topology"]["segments"].reverse()
        plan = hybrid_candidate(w)
        self.assertEqual([(h["lot_id"], h["withdrawn_s"]) for h in plan.flow_result["handoffs"]],
                         [("lot-1", 18), ("z", 22)])
        self.assertEqual(plan.flow_result["batches"][0]["segment_id"], "prep")

    def test_dwell_and_deadline(self):
        w = hybrid_cut()
        w["buffers"][0]["min_lag_s"] = 3
        self.assertEqual(hybrid_candidate(w).makespan_s, 25)
        w["orders"][0].update(due_s=24, due_at=stamp(w, 24))
        self.assertEqual(hybrid_candidate(w).status, "INFEASIBLE")

    def test_stale_or_partial_handoff_has_no_plan(self):
        w = hybrid_cut()
        report(w, "completed")
        with self.assertRaises(CoverageError):
            hybrid_candidate(w, 19)
        with self.assertRaises(CoverageError):
            plan_schedule(hybrid_graph(hybrid_cut()), order_ids=["ORDER-A"])
        with self.assertRaises(CoverageError):
            hybrid_candidate(hybrid_cut(), objective="makespan_energy")

    def test_long_suffix_uses_segment_slots_for_every_operation(self):
        w = hybrid_cut()
        last = w["processes"]["operations"][-1]
        w["processes"]["operations"].append(dict(deepcopy(last), operation_id="pack", duration_s=5,
                                                   predecessor_ids=["finish"], required_roles=["pack"]))
        machine = deepcopy(w["resources"][-1])
        machine.update(resource_id="packing", role="pack")
        machine["layout"].update(upstream_ids=[], downstream_ids=[], stage_order=2)
        w["resources"].append(machine)
        for i in range(2):
            w["topology"]["slots"].append(dict(resource_id="packing", slot_id=f"pack-{i}", initial_setup="type"))
        for u in w["units"]:
            u["route"].append("pack")
            u["attributes"]["pack"] = "type"
            vid = "pack/" + u["unit_id"]
            u["operation_instances"].append(dict(u["operation_instances"][-1], operation_id="pack",
                                                 operation_instance_id=vid))
            w["topology"]["segments"][1]["operation_instance_ids"].append(vid)
        plan = hybrid_candidate(w)
        self.assertEqual(plan.makespan_s, 27)
        self.assertEqual(len(plan.operations), 6)
        certificate = verify_plan(plan, hybrid_graph(w))
        self.assertTrue(certificate.verified, certificate.violations)
