"""Acceptance checks for weighted arrival limits, synchronous clocks, and ordered setup."""

from unittest import TestCase

from iuos.engine.solver import CoverageError
from tests.fakes.coverage_cases import stamp
from tests.fakes.discrete_fixture import actual, candidate, cycle_cut, intake_cut, setup_cut


def outage(view, index, start, end):
    view["resources"][index]["unavailable_windows"] = [[stamp(view, start), stamp(view, end)]]


class DiscreteCP(TestCase):
    def test_fastest_equipment_sets_auxiliary_clock_and_energy(self):
        view = cycle_cut()
        plan = candidate(view)
        self.assertTrue(plan.feasible)
        self.assertFalse(plan.dispatch_executable)
        op, = plan.operations
        self.assertEqual(set(op.resource_ids), {"fast-form", "operator"})
        self.assertEqual((op.start_s, op.end_s, op.duration_s), (0, 12, 12))
        self.assertEqual((plan.total_cost, plan.objective_score), (132, 12))

    def test_energy_objective_can_prefer_slower_primary(self):
        plan = candidate(cycle_cut(), objective="energy")
        op, = plan.operations
        self.assertEqual(set(op.resource_ids), {"machine-form", "operator"})
        self.assertEqual((op.duration_s, plan.total_cost, plan.objective_score), (30, 60, 60))

    def test_shared_auxiliary_is_reserved_until_selected_duration_ends(self):
        view = cycle_cut(count=2)
        outage(view, 2, 10, 16)
        plan = candidate(view)
        self.assertEqual([(o.start_s, o.end_s) for o in plan.operations], [(16, 28), (28, 40)])

    def test_actual_cycle_and_auxiliary_come_from_mes_and_approved_booking(self):
        view = cycle_cut(count=2)
        actual(view, rid="fast-form", resources=["fast-form", "operator"], end=7, duration=12)
        plan = candidate(view, second=7)
        self.assertEqual([(o.start_s, o.end_s) for o in plan.operations], [(0, 7), (7, 19)])
        self.assertEqual(plan.total_cost, 132)

    def test_running_cycle_cannot_shorten_the_approved_duration(self):
        view = cycle_cut(count=2)
        actual(view, rid="fast-form", resources=["fast-form", "operator"], duration=12)
        plan = candidate(view, second=5)
        self.assertEqual([(o.start_s, o.end_s) for o in plan.operations], [(0, 12), (12, 24)])
        self.assertEqual(plan.makespan_s, 19)

    def test_intake_windows_are_half_open_and_simultaneous_arrivals_add(self):
        for width, limit, finish in ((20, 1, 40), (20, 2, 20), (21, 1, 41)):
            with self.subTest(width=width, limit=limit):
                plan = candidate(intake_cut(width=width, limit=limit))
                self.assertEqual(plan.makespan_s, finish)

    def test_aggregated_batches_count_pieces_not_rows_for_intake_and_occupancy(self):
        view = intake_cut(limit=3, quantity=2)
        self.assertEqual(candidate(view).makespan_s, 40)
        view["buffers"][0]["intake_limit"] = 1
        self.assertEqual(candidate(view).status, "INFEASIBLE")
        view = intake_cut(limit=4, quantity=2)
        zone = view["buffers"][0]
        zone.update(capacity=2, min_lag_s=5)
        zone["lanes"][0]["capacity"] = 2
        self.assertEqual(candidate(view).makespan_s, 30)

    def test_pre_shift_arrival_limits_future_arrival_even_after_exit(self):
        view = intake_cut()
        actual(view, start=-16, end=-5)
        actual(view, start=-5, end=-1, operation="finish", rid="machine-finish")
        plan = candidate(view)
        self.assertTrue(plan.feasible)
        self.assertEqual(max(o.end_s for o in plan.operations if o.operation_id == "form"), 15)

    def test_intake_measures_arrivals_instead_of_downstream_processing(self):
        view = intake_cut(horizon=50)
        outage(view, 1, 0, 40)
        plan = candidate(view)
        self.assertTrue(plan.feasible)
        self.assertEqual([r.start_s for r in plan.operations if r.operation_id == "finish"], [40, 40])

    def test_setup_initial_family_and_cost(self):
        plan = candidate(setup_cut())
        self.assertEqual((plan.total_cost, plan.makespan_s), (3, 27))
        self.assertEqual([(r.start_s, r.end_s) for r in plan.operations], [(0, 10), (17, 27)])

    def test_setup_must_fit_after_downtime_and_cut(self):
        view = setup_cut()
        actual(view, end=8)
        outage(view, 0, 11, 13)
        plan = candidate(view, second=10)
        self.assertEqual([(r.start_s, r.end_s) for r in plan.operations], [(0, 8), (20, 30)])
        self.assertEqual((plan.total_cost, plan.makespan_s), (3, 20))

    def test_locked_prefix_sets_next_family_and_price_without_retroactive_setup(self):
        view = setup_cut()
        actual(view, 1, start=-8, end=2)
        plan = candidate(view, second=5)
        self.assertEqual([(r.start_s, r.end_s) for r in plan.operations], [(-8, 2), (16, 26)])
        self.assertEqual(plan.total_cost, 8)

    def test_partial_scope_rejected(self):
        view = intake_cut()
        with self.assertRaises(CoverageError):
            candidate(view, order_ids=[view["orders"][0]["order_id"]])

    def test_locked_visit_requires_a_primary_and_every_auxiliary_role(self):
        view = cycle_cut()
        actual(view, rid="fast-form", duration=12)
        with self.assertRaises(CoverageError):
            candidate(view, second=1)

    def test_mes_must_name_the_primary_in_a_multi_role_booking(self):
        view = cycle_cut()
        actual(view, rid="operator", resources=["fast-form", "operator"], duration=12)
        with self.assertRaises(CoverageError):
            candidate(view, second=1)

    def test_approved_cycle_can_differ_from_realized_processing(self):
        view = cycle_cut(auxiliary=False)
        actual(view, rid="fast-form", start=-11, end=1, duration=25)
        plan = candidate(view, second=5)
        self.assertTrue(plan.feasible)
        self.assertEqual((plan.makespan_s, plan.total_cost), (0, 0))

    def test_fastest_clock_respects_a_short_horizon_and_a_longer_default(self):
        view = cycle_cut(horizon=12)
        view["processes"]["operations"][0]["duration_s"] = 45
        plan = candidate(view)
        self.assertEqual(plan.makespan_s, 12)
        self.assertFalse(plan.rejected_candidates)

    def test_calendar_on_the_primary_blocks_a_locked_fact(self):
        view = cycle_cut(auxiliary=False)
        actual(view, rid="fast-form", start=0, end=10, duration=12)
        outage(view, 1, 7, 15)
        self.assertEqual(candidate(view, second=10).status, "INFEASIBLE")

    def test_no_retroactive_setup_on_cross_shift_completed_prefix(self):
        view = setup_cut()
        actual(view, index=1, start=-12, end=-4)
        plan = candidate(view)
        self.assertEqual([(r.start_s, r.end_s) for r in plan.operations], [(-12, -4), (11, 21)])
        self.assertEqual(plan.total_cost, 8)

    def test_k0_contract_still_refuses_all_three_discrete_extensions(self):
        for factory in (setup_cut, cycle_cut, intake_cut):
            with self.subTest(factory=factory):
                view = factory()
                view.update(protocol_version="1.0", schema_version="1.0")
                from iuos.adapters.southbound_graph import graph_from_cut
                from iuos.engine.solver import plan_schedule
                with self.assertRaises(CoverageError):
                    plan_schedule(graph_from_cut(view, 78, 10))

    def test_unmatched_and_split_aps_bookings_are_explicitly_rejected(self):
        for mismatch in ("orphan", "split", "wrong_role", "partial_quantity"):
            with self.subTest(mismatch=mismatch):
                view = cycle_cut()
                actual(view, rid="fast-form", duration=12, resources=["fast-form", "operator"])
                view["executions"].clear()
                row = view["schedules"][0]
                if mismatch == "orphan":
                    row["operation_instance_id"] = "unrelated-visit"
                elif mismatch == "wrong_role":
                    row["resource_ids"] = ["fast-form", "machine-form"]
                elif mismatch == "partial_quantity":
                    row["quantity"] = 2
                else:
                    view["schedules"].append(dict(row, allocation_id="duplicate-booking"))
                with self.assertRaises(CoverageError):
                    candidate(view)

    def test_actual_cannot_bind_a_different_order_unit(self):
        view = setup_cut()
        row = actual(view, end=7)
        row["unit_id"] = view["units"][1]["unit_id"]
        with self.assertRaises(CoverageError):
            candidate(view, second=7)
