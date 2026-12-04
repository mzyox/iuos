"""Regression cases for closed production batches and their shared release."""
import unittest

from tests.fakes.batch_fixture import batch_cut, batch_graph, candidate, membership, report, stamp
from iuos.domain.plan_identity import candidate_id
from iuos.engine.solver import CoverageError, plan_schedule


def outage(view, rid, a, b):
    return [dict(resource_id=rid, starts_at=stamp(view, a), ends_at=stamp(view, b), reason="repair")]


class BatchCP(unittest.TestCase):
    def test_single_parent_shared_process(self):
        plan = candidate(batch_cut())
        self.assertEqual((plan.status, plan.objective_score, plan.makespan_s), ("OPTIMAL", 15, 15))
        self.assertEqual(plan.plan_id, candidate_id(plan))
        self.assertFalse(plan.dispatch_executable)
        self.assertIn("production_batch", plan.covered_constraints)
        row, = plan.flow_result["batches"]
        self.assertEqual(row["release_s"], 15)
        self.assertEqual(set(row["member_instance_ids"]), {o.operation_instance_id for o in plan.operations})
        self.assertEqual({(o.batch_id, o.segment_id, o.start_s, o.end_s, o.quantity) for o in plan.operations},
                         {("batch-1", "line", 3, 13, 1)})

    def test_two_parents_share_handler(self):
        plan = candidate(batch_cut(2))
        self.assertEqual(plan.makespan_s, 18)
        self.assertEqual(sorted(r["load_start_s"] for r in plan.flow_result["batches"]), [0, 3])

    def test_processing_and_wait_hold_machine(self):
        v = batch_cut(2)
        row = v["topology"]["batches"][1]
        row["resource_id"] = "machine-form"
        row["cycle"]["membership_sha256"] = membership(row)
        report(v, "running", waiting=True)
        v["topology"]["batches"][0]["cycle"]["unload_windows_s"] = [[20, 25]]
        plan = candidate(v, 14)
        self.assertEqual([r["load_start_s"] for r in plan.flow_result["batches"]], [0, 22])

    def test_reporting_prefix(self):
        for state, cut, span in (("formed", 2, 15), ("loading", 2, 13), ("running", 7, 8),
                                 ("unloading", 14, 1), ("completed", 16, 0)):
            with self.subTest(state=state):
                view = batch_cut()
                actual = report(view, state)["actual"]
                plan = candidate(view, cut)
                self.assertEqual(plan.makespan_s, span)
                row, = plan.flow_result["batches"]
                self.assertTrue(actual.items() <= row.items())

    def test_cross_shift(self):
        v = batch_cut()
        report(v, "running", start=-5)
        plan = candidate(v)
        self.assertEqual(plan.makespan_s, 10)
        self.assertEqual(plan.operations[0].start_s, -2)

    def test_delayed_unloading_max_wait_from_process_end(self):
        v = batch_cut(size=1, suffix=True)
        report(v, "running", waiting=True)
        v["topology"]["batches"][0]["cycle"]["unload_windows_s"] = [[20, 22]]
        last = v["processes"]["operations"][-1]
        last["parameters"]["max_wait_s"] = 8
        self.assertEqual(candidate(v, 18).status, "INFEASIBLE")
        last["parameters"]["max_wait_s"] = 9
        plan = candidate(v, 18)
        self.assertEqual(plan.makespan_s, 8)
        self.assertEqual((plan.operations[-1].batch_id, plan.operations[-1].start_s), ("", 22))

    def test_successor_lag(self):
        v = batch_cut(size=1, suffix=True)
        v["processes"]["operations"][-1]["min_lag_s"] = 7
        self.assertEqual(candidate(v).operations[-1].start_s, 20)

    def test_full_phase_calendar_and_deadline(self):
        v = batch_cut()
        self.assertEqual(candidate(v, ad_hoc_unavailable_windows=outage(v, "handler", 13, 19)).makespan_s, 21)
        self.assertEqual(candidate(v, ad_hoc_unavailable_windows=outage(v, "machine-form", 13, 19)).makespan_s, 34)
        v["topology"]["batches"][0]["cycle"]["load_windows_s"] = [[0, 2], [6, 9]]
        self.assertEqual(candidate(v).makespan_s, 21)
        v["orders"][0].update(due_s=20, due_at=stamp(v, 20))
        self.assertEqual(candidate(v).status, "INFEASIBLE")

    def test_piece_quota(self):
        v = batch_cut()
        v["resources"][0]["shift_quota"] = 1
        self.assertEqual(candidate(v).status, "INFEASIBLE")
        v["resources"][0]["shift_quota"] = 2
        self.assertTrue(candidate(v).feasible)

    def test_snapshot_clock(self):
        view = batch_cut()
        view["captured_at"] = view["as_of"] = stamp(view, 7)
        graph = batch_graph(view)
        self.assertEqual(plan_schedule(graph).flow_result["batches"][0]["load_start_s"], 7)
        with self.assertRaises(ValueError):
            plan_schedule(graph, as_of=stamp(view, 1))

    def test_invalid_or_stale_evidence(self):
        for state, cut in (("loading", 3), ("running", 13), ("unloading", 15), ("completed", 14)):
            v = batch_cut()
            report(v, state)
            with self.subTest(state=state), self.assertRaises(ValueError):
                candidate(v, cut)
        view = batch_cut()
        report(view, "running")
        with self.assertRaises(ValueError):
            plan_schedule(batch_graph(view), as_of=stamp(view, 9))

    def test_calendar_horizon_and_minutes_from_planning_cut(self):
        view = batch_cut(horizon=100)
        self.assertEqual(candidate(view, 50, horizon_min=1).makespan_s, 15)
        self.assertEqual(candidate(view, 50, horizon_s=64).status, "INFEASIBLE")
        self.assertEqual(candidate(view, 50, horizon_s=65).status, "OPTIMAL")

    def test_quota_boundary_and_historical_clock_preservation(self):
        v = batch_cut()
        v["resources"][0]["shift_quota"] = 1
        report(v, "running", start=-13, waiting=True)
        self.assertEqual(candidate(v).makespan_s, 2)
        report(v, "running", start=-12)
        self.assertEqual(candidate(v).status, "INFEASIBLE")

    def test_hard_deadline_includes_unloading(self):
        view = batch_cut()
        view["orders"][0].update(due_s=14, due_at=stamp(view, 14))
        plan = candidate(view, diagnose_thresholds=True)
        self.assertEqual(plan.status, "INFEASIBLE")
        self.assertEqual(plan.critical_thresholds[0]["order_id"], "ORDER-A")

    def test_reject_ambiguous_clock_and_qualification(self):
        for change in (dict(duration_s=9), dict(min_lag_s=1), dict(required_roles=["finish"])):
            v = batch_cut(suffix=True)
            v["processes"]["operations"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidate(v)

    def test_no_partial_scope_or_unimplemented_objectives(self):
        for options in (dict(order_ids=["ORDER-A"]), dict(objective="makespan_energy"),
                        dict(allow_tardiness=True), dict(freeze_horizon_s=1)):
            with self.subTest(options=options), self.assertRaises(CoverageError):
                candidate(batch_cut(), **options)

    def test_no_short_failed_or_stale_membership(self):
        for change in (dict(min_load=3, max_load=3), dict(state="failed"), dict(membership_sha256="0"*64)):
            v = batch_cut()
            v["topology"]["batches"][0]["cycle"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidate(v)
