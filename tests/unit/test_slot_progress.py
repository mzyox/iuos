"""Regression checks for slot-bound actuals, quarantine, and shift crossings."""

from copy import deepcopy
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.engine.solver import CoverageError, plan_schedule
from southbound_kit.mock_receiver.validation import validate_wire
from tests.fakes.coverage_cases import stamp
from tests.fakes.slot_fixture import slot_cut


def progress_cut(horizon=90, quota=2):
    view = slot_cut(quota=quota)
    view["plant"]["horizon_s"] = horizon
    view["orders"][0].update(due_s=horizon, due_at=stamp(view, horizon))
    return view


def report(view, index=0, slot="B", start=0, end=None):
    unit = view["units"][index]
    row = dict(unit["operation_instances"][0], execution_id="report-" + str(index),
               order_id=unit["order_id"], resource_id="machine-form", segment_id="line",
               starts_at=stamp(view, start), ends_at=stamp(view, start + 60),
               actual_starts_at=stamp(view, start), state="running", completed_quantity=0)
    if slot:
        row.update(slot_id=slot)
    if end is not None:
        row.update(state="completed", actual_ends_at=stamp(view, end), completed_quantity=1)
    view["executions"].append(row)


def hold(view, index, slot):
    pos = dict(kind="station", ref_id="machine-form", lane_id=None, position_index=None)
    if slot:
        pos["slot_id"] = slot
    view["units"][index].update(status="hold", current_position=pos)


def schedule(view, second=0):
    view["captured_at"] = view["as_of"] = stamp(view, second)
    validate_wire("1.1", "snapshot", view)
    graph = graph_from_cut(view, 78, 10)
    return plan_schedule(graph, as_of=stamp(view, second), objective="makespan")


class SlotProgressTests(TestCase):
    def test_running_assignment_never_swaps_and_other_slot_is_available(self):
        view = progress_cut()
        report(view)
        plan = schedule(view, 10)
        self.assertTrue(plan.feasible)
        locked, other = sorted(plan.operations, key=lambda op: op.start_s)
        self.assertEqual((locked.slot_id, locked.start_s, locked.end_s), ("B", 0, 60))
        self.assertEqual((other.slot_id, other.start_s, other.end_s), ("A", 10, 70))

    def test_cross_shift_running_assignment_keeps_actual_start(self):
        view = progress_cut(60)
        report(view, start=-20)
        plan = schedule(view)
        self.assertTrue(plan.feasible)
        self.assertEqual({(op.slot_id, op.start_s, op.end_s) for op in plan.operations},
                         {("B", -20, 40), ("A", 0, 60)})

    def test_completed_lock_can_release_same_slot_at_actual_end(self):
        view = progress_cut()
        report(view, end=24)
        view["topology"]["slots"][0]["unavailable_windows"] = [[stamp(view, 0), stamp(view, 90)]]
        plan = schedule(view, 24)
        self.assertTrue(plan.feasible)
        self.assertEqual([(o.slot_id, o.start_s, o.end_s) for o in plan.operations],
                         [("B", 0, 24), ("B", 24, 84)])

    def test_overlapping_actuals_on_same_slot_conflict(self):
        view = progress_cut()
        report(view)
        report(view, 1)
        self.assertEqual(schedule(view).status, "INFEASIBLE")

    def test_hold_and_running_actual_count_once(self):
        view = progress_cut()
        hold(view, 0, "A")
        report(view, slot="A")
        plan = schedule(view, 10)
        self.assertTrue(plan.feasible)
        self.assertEqual([(o.slot_id, o.start_s) for o in plan.operations], [("B", 10)])
        view["resources"][0]["shift_quota"] = 1
        self.assertEqual(schedule(view, 10).status, "INFEASIBLE")

    def test_exact_hold_blocks_only_its_own_slot_and_release_restores_it(self):
        view = progress_cut(60)
        hold(view, 0, "A")
        self.assertEqual([o.slot_id for o in schedule(view).operations], ["B"])
        view["units"][0].update(status="normal", current_position=None)
        self.assertEqual({o.slot_id for o in schedule(view).operations}, {"A", "B"})

    def test_two_holds_block_both_slots(self):
        view = progress_cut(120, 3)
        extra = deepcopy(view["units"][0])
        extra["unit_id"] = "extra"
        extra["operation_instances"][0].update(unit_id="extra", operation_instance_id="form/extra")
        view["units"].append(extra)
        view["topology"]["segments"][0]["operation_instance_ids"].append("form/extra")
        view["orders"][0]["quantity"] = 3
        hold(view, 0, "A")
        hold(view, 1, "B")
        self.assertEqual(schedule(view).status, "INFEASIBLE")

    def test_missing_or_contradictory_slot_evidence_is_rejected(self):
        for kind in ("hold", "running", "conflict"):
            with self.subTest(kind=kind), self.assertRaises(CoverageError):
                view = progress_cut()
                if kind != "running":
                    hold(view, 0, "A" if kind == "conflict" else None)
                if kind != "hold":
                    report(view, slot="B" if kind == "conflict" else None)
                schedule(view)

    def test_completed_isolated_prefix_changes_only_its_slot(self):
        view = progress_cut(120)
        view["units"][0].update(status="hold", attributes={"form": "red"})
        view["resources"][0]["capabilities"].append("red")
        table = view["processes"]["sequence_setup"]["form"]
        table["type"]["red"] = dict(duration_s=0, cost=1)
        table["red"] = dict(type=dict(duration_s=8, cost=5), red=dict(duration_s=0, cost=0))
        report(view, end=10)
        view["topology"]["slots"][0]["unavailable_windows"] = [[stamp(view, 0), stamp(view, 120)]]
        plan = schedule(view, 20)
        row, = plan.flow_result["stages"]["machine-form"]
        self.assertEqual((row["slot_id"], row["setup_from"], row["setup_s"], row["start_s"]), ("B", "red", 8, 28))
        self.assertEqual(plan.total_cost, 5)
        del view["topology"]["slots"][0]["unavailable_windows"]
        plan = schedule(view, 20)
        self.assertEqual([(o.slot_id, o.start_s) for o in plan.operations], [("A", 20)])
        self.assertEqual(plan.total_cost, 0)

    def test_historical_run_limits_are_local_but_option_cap_is_global(self):
        view = progress_cut()
        view["units"][0]["status"] = "hold"
        report(view, slot="A", end=15)
        view["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=1, maximum=1)}
        self.assertEqual([o.slot_id for o in schedule(view, 15).operations], ["B"])
        for unit in view["units"]:
            unit["options"] = ["luxury"]
        view["processes"]["sliding_window_caps"] = [dict(window=2, limit=1, option="luxury")]
        self.assertEqual(schedule(view, 15).status, "INFEASIBLE")

    def test_isolated_completed_overlap_cannot_disappear_with_its_row(self):
        view = progress_cut()
        view["units"][0]["status"] = "hold"
        report(view, end=15)
        report(view, index=1, start=10, end=20)
        self.assertEqual(schedule(view, 20).status, "INFEASIBLE")

    def test_held_completed_actual_cannot_overlap_its_slot_outage(self):
        view = progress_cut()
        view["units"][0]["status"] = "hold"
        report(view, end=15)
        view["topology"]["slots"][1]["unavailable_windows"] = [[stamp(view, 5), stamp(view, 8)]]
        self.assertEqual(schedule(view, 15).status, "INFEASIBLE")

    def test_fully_deferred_duplicate_physical_position_is_infeasible(self):
        view = progress_cut()
        hold(view, 0, "A")
        hold(view, 1, "A")
        self.assertEqual(schedule(view).status, "INFEASIBLE")

    def test_running_held_without_promised_end_still_blocks_only_one_slot(self):
        view = progress_cut()
        view["units"][0]["status"] = "hold"
        report(view, slot="A")
        del view["executions"][0]["ends_at"]
        self.assertEqual([o.slot_id for o in schedule(view, 10).operations], ["B"])
