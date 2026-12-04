"""Scope-safe slot pruning, advisory clocks and joint repair of decomposed proposals."""
from unittest import TestCase
from unittest.mock import patch

from tests.fakes.hybrid_fixture import hybrid_candidate, hybrid_cut, hybrid_graph, stamp
from iuos.app.what_if_api import verified_replay
from iuos.engine.solver import plan_schedule
from iuos.engine._hybrid_search import HybridSearch
from iuos.engine.verifier import verify_plan
from tests.fakes.batch_fixture import batch_cut, batch_graph, report
from twin_hub.simulation.equivalence import cut_binding


class HybridScale(TestCase):
    def assert_replayed(self, wire, plan):
        cert = verify_plan(plan, hybrid_graph(wire))
        self.assertTrue(cert.verified, cert.violations)
        replay = verified_replay(wire, plan, cert, cut_binding(wire))
        self.assertTrue(replay["passed"], replay)

    def test_hints_are_optional_and_never_reduce_the_feasible_set(self):
        wire = hybrid_cut(groups=2, interval=8)
        warm = hybrid_candidate(wire)
        cold = hybrid_candidate(wire, use_warm_start=False, hybrid_mode="exact")
        self.assertEqual((warm.status, cold.status), ("OPTIMAL", "OPTIMAL"))
        self.assertEqual(warm.makespan_s, cold.makespan_s)
        self.assertGreater(warm.search_telemetry["hybrid"]["hint_count"], 0)
        self.assertEqual(cold.search_telemetry["hybrid"]["hint_count"], 0)
        self.assert_replayed(wire, warm)

    def test_prune_blocked_slot_only_in_proved_visit_window(self):
        w = hybrid_cut(slots=3)
        w["orders"][0].update(due_s=22, due_at=stamp(w, 22))
        w["topology"]["slots"][0]["unavailable_windows"] = [[stamp(w, 18), stamp(w, 22)]]
        p = hybrid_candidate(w)
        self.assertEqual(p.status, "OPTIMAL")
        stats = p.search_telemetry["hybrid"]
        self.assertEqual((stats["pruned_assignments"], stats["assignment_literals"]), (1, 5))
        self.assert_replayed(w, p)

    def test_no_slots_left_proves_infeasible_in_exact_mode_only(self):
        w = hybrid_cut()
        for slot in w["topology"]["slots"]:
            slot["unavailable_windows"] = [[stamp(w, 0), stamp(w, 80)]]
        self.assertEqual(hybrid_candidate(w).status, "INFEASIBLE")
        p = hybrid_candidate(w, hybrid_mode="decomposed")
        self.assertEqual(p.status, "UNKNOWN")
        self.assertFalse(p.feasible or p.infeasibility_explanation)
        self.assertFalse(p.search_telemetry["hybrid"]["has_global_bound"])

    def test_joint_repair_and_no_global_optimum_claim(self):
        for groups, size, cut in ((1, 2, 0), (3, 5, 7)):
            w = hybrid_cut(groups=groups, size=size, capacity=size, available=24, interval=18, horizon=120)
            if cut:
                report(w, "running")
            p = hybrid_candidate(w, cut, hybrid_mode="decomposed")
            self.assertEqual(p.status, "FEASIBLE")
            self.assertFalse(p.dispatch_executable)
            stats = p.search_telemetry["hybrid"]
            self.assertEqual((stats["mode"], stats["has_global_bound"], stats["best_bound"], stats["gap_pct"]),
                             ("decomposed", False, None, None))
            self.assertGreaterEqual(p.search_telemetry["cp_solve_calls"], 2)
            self.assertGreaterEqual(stats["iterations"], 1)
            self.assert_replayed(w, p)

    def test_no_incumbent_under_tiny_budget_is_unknown(self):
        w = hybrid_cut()
        p = hybrid_candidate(w, hybrid_mode="decomposed", max_solve_seconds=1e-9)
        self.assertEqual(p.status, "UNKNOWN")
        self.assertFalse(p.operations or p.infeasibility_explanation)
        self.assertIsNone(p.search_telemetry["hybrid"]["best_bound"])

    def test_feasible_phase_proposal_conflicts_with_downstream_wait_then_repairs(self):
        wire = hybrid_cut(slots=1)
        wire["processes"]["operations"][1]["parameters"]["max_wait_s"] = 8

        def earliest_upstream(search):
            phase = search.schedule.phases["batch-1"]
            search.phase_fix.extend(zip(phase.values(), (0, 3, 3, 13, 13, 15), strict=True))

        with patch.object(HybridSearch, "_phases", earliest_upstream):
            p = hybrid_candidate(wire, hybrid_mode="decomposed")
        self.assertEqual(p.status, "FEASIBLE")
        self.assertEqual(p.flow_result["batches"][0]["end_s"], 14)
        attempts = p.search_telemetry["hybrid"]["attempts"]
        self.assertEqual(attempts[0]["local_status"], "INFEASIBLE")
        self.assertEqual(attempts[1]["phase"], "retime")
        self.assert_replayed(wire, p)

    def test_no_decomposition_downgrade(self):
        with self.assertRaises(ValueError):
            plan_schedule(batch_graph(batch_cut()), hybrid_mode="decomposed")
        with self.assertRaises(ValueError):
            hybrid_candidate(hybrid_cut(), hybrid_mode="auto")
