"""K3.1 CP schedules must retain physical slot and visit identities across assembly routes."""

from unittest import TestCase

from iuos.engine.solver import CoverageError, plan_schedule
from tests.fakes.coverage_cases import stamp
from tests.fakes.slot_assembly_fixture import assembly_cut, assembly_graph, reentry_cut


def candidate(view, second=0):
    view["captured_at"] = view["as_of"] = stamp(view, second)
    return plan_schedule(assembly_graph(view), as_of=view["as_of"], objective="makespan")


def locked_visit(view, index, slot, start, end=None, visit=0):
    unit = view["units"][index]
    row = dict(unit["operation_instances"][visit], execution_id=f"fact-{index}-{visit}",
               order_id=unit["order_id"], resource_id="machine-form", segment_id="line", slot_id=slot,
               starts_at=stamp(view, start), ends_at=stamp(view, start + 60), actual_starts_at=stamp(view, start),
               state="running", completed_quantity=0)
    if end is not None:
        row.update(state="completed", actual_ends_at=stamp(view, end), completed_quantity=1)
    view["executions"].append(row)


class AssemblySlots(TestCase):
    def test_parallel_physical_visits_preserve_all_identities(self):
        for cut in (assembly_cut, reentry_cut):
            with self.subTest(cut=cut):
                view = cut()
                plan = candidate(view)
                self.assertEqual(plan.status, "OPTIMAL")
                self.assertFalse(plan.dispatch_executable)
                self.assertEqual({(op.slot_id, op.start_s, op.end_s) for op in plan.operations},
                                 {(s, t, t + 60) for s in ("A", "B") for t in (0, 60)})
                self.assertEqual({op.segment_id for op in plan.operations}, {"line"})
                self.assertEqual({(op.operation_instance_id, op.visit_index, op.route_version, op.unit_id)
                                  for op in plan.operations},
                                 {(r["operation_instance_id"], r["visit_index"], r["route_version"], r["unit_id"])
                                  for u in view["units"] for r in u["operation_instances"]})
                for op in plan.operations:
                    if cut == assembly_cut:
                        self.assertEqual(op.start_s, 0 if op.unit_id.startswith("component-") else 60)
                    else:
                        self.assertEqual(op.start_s, 60 * (op.visit_index - 1))

    def test_parent_quota_and_outage(self):
        for cut in (assembly_cut, reentry_cut):
            with self.subTest(cut=cut):
                self.assertEqual(candidate(cut(quota=3)).status, "INFEASIBLE")
                view = cut()
                view["topology"]["slots"][0]["unavailable_windows"] = [[stamp(view, 30), stamp(view, 31)]]
                self.assertEqual(candidate(view).status, "INFEASIBLE")

    def test_rolling_first_visit_stays_on_b_and_other_slot_remains_available(self):
        view = reentry_cut(140)
        locked_visit(view, 0, "B", 0)
        plan = candidate(view, 10)
        self.assertTrue(plan.feasible)
        rows = sorted((op.start_s, op.end_s, op.slot_id, op.visit_index) for op in plan.operations)
        self.assertEqual(rows[:2], [(0, 60, "B", 1), (10, 70, "A", 1)])
        self.assertEqual(plan.makespan_s, 130)

    def test_option_cap_counts_each_reentry_to_final_but_not_components(self):
        for cut, feasible in ((reentry_cut, False), (assembly_cut, True)):
            with self.subTest(cut=cut):
                view = cut()
                for unit in view["units"]:
                    unit["options"] = ["luxury"]
                view["processes"]["sliding_window_caps"] = [dict(option="luxury", window=3, limit=2)]
                self.assertEqual(candidate(view).feasible, feasible)

    def test_per_slot_setup_and_outage_include_setup_window(self):
        view = reentry_cut(130)
        view["topology"]["slots"][0].update(initial_setup="cold",
                                           unavailable_windows=[[stamp(view, 0), stamp(view, 2)]])
        view["processes"]["sequence_setup"]["form"]["cold"] = {"type": dict(duration_s=8, cost=7)}
        plan = candidate(view)
        self.assertEqual((plan.total_cost, plan.makespan_s), (7, 130))
        rows = plan.flow_result["stages"]["machine-form"]
        self.assertEqual([(r["slot_id"], r["start_s"]) for r in rows if r["setup_cost"]], [("A", 10)])

    def test_ambiguous_marriage_at_repeated_stage_is_rejected(self):
        view = assembly_cut()
        parent = view["units"][0]
        visit = dict(parent["operation_instances"][0], operation_instance_id="second-wedding", visit_index=2)
        parent["route"].append("form")
        parent["operation_instances"].append(visit)
        view["topology"]["segments"][0]["operation_instance_ids"].append("second-wedding")
        with self.assertRaises(CoverageError):
            candidate(view)
        view["assemblies"][0]["operation_id"] = "second-wedding"
        parent["route"][-1] = "second-wedding"
        base = view["processes"]["operations"][0]
        view["processes"]["operations"].append(dict(base, operation_instance_id="second-wedding", visit_index=2))
        view["plant"]["horizon_s"] = 180
        view["orders"][0].update(due_s=180, due_at=stamp(view, 180))
        view["resources"][0]["shift_quota"] = 5
        plan = candidate(view)
        self.assertTrue(plan.feasible)
        visits = {r.operation_instance_id: r for r in plan.operations}
        self.assertGreaterEqual(visits["second-wedding"].start_s, visits["form/component-0"].end_s)

    def test_held_running_consumes_only_its_exact_slot_and_one_quota_unit(self):
        view = reentry_cut(horizon=135, quota=3)
        unit = view["units"][0]
        unit.update(status="hold", current_position=dict(kind="station", ref_id="machine-form", slot_id="B",
                                                         lane_id=None, position_index=None))
        locked_visit(view, 0, "B", -15)
        plan = candidate(view, 15)
        self.assertTrue(plan.feasible)
        self.assertEqual([(r.start_s, r.end_s, r.slot_id) for r in plan.operations],
                         [(-15, 45, "B"), (15, 75, "A"), (75, 135, "A")])
        view["resources"][0]["shift_quota"] = 2
        self.assertFalse(candidate(view, 15).feasible)

    def test_repeated_actual_uses_reported_end_and_setup_release(self):
        view = reentry_cut(180)
        locked_visit(view, 0, "B", -10, 10)
        locked_visit(view, 0, "A", 12, 40, visit=1)
        plan = candidate(view, 40)
        self.assertTrue(plan.feasible)
        self.assertEqual([(r.slot_id, r.visit_index, r.start_s, r.end_s) for r in plan.operations
                          if r.unit_id == view["units"][0]["unit_id"]], [("B", 1, -10, 10), ("A", 2, 12, 40)])
        view["topology"]["slots"][0]["unavailable_windows"] = [[stamp(view, 15), stamp(view, 22)]]
        self.assertFalse(candidate(view, 40).feasible)

    def test_minimum_run_cannot_be_pooled_across_two_slots(self):
        view = assembly_cut()
        view["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=3, maximum=4)}
        self.assertFalse(candidate(view).feasible)

    def test_completed_prefix_cannot_extend_beyond_slot_maximum(self):
        view = reentry_cut(145)
        locked_visit(view, 0, "B", 0, 10)
        locked_visit(view, 0, "B", 10, 20, visit=1)
        view["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=1, maximum=2)}
        plan = candidate(view, 20)
        self.assertTrue(plan.feasible)
        self.assertEqual([o.slot_id for o in plan.operations], ["B", "B", "A", "A"])

    def test_completed_before_or_at_shift_boundary_is_unsupported(self):
        for end in (-1, 0):
            with self.subTest(end=end):
                view = reentry_cut(180)
                locked_visit(view, 0, "B", -65, end)
                with self.assertRaises(CoverageError) as issue:
                    candidate(view)
                self.assertIn("resource_slots", issue.exception.unsupported)
