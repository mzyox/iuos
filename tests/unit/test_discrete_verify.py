"""Re-sign modified candidates so that rejection must depend on recomputed physical evidence."""

from dataclasses import replace
from datetime import datetime, timedelta
from math import ceil
from unittest import TestCase

from iuos.domain.plan_identity import candidate_id
from iuos.engine.solver import CoverageError
from iuos.engine.verifier import verify_plan
from tests.fakes.discrete_fixture import candidate, cycle_cut, discrete_graph, intake_cut, setup_cut
from tests.helpers.oracle_discrete import cycles, intake, setup
from tests.fakes.coverage_cases import stamp


def reschedule(plan, op, start, end):
    origin = datetime.fromisoformat(plan.shift_started_at)
    return replace(op, start_s=start, end_s=end, duration_s=end-start, start_min=ceil(start/60),
                   end_min=ceil(end/60), duration_min=ceil((end-start)/60),
                   starts_at=(origin+timedelta(seconds=start)).isoformat(),
                   ends_at=(origin+timedelta(seconds=end)).isoformat())


class DiscreteVerification(TestCase):
    def solve(self, view, objective="makespan", second=0):
        plan = candidate(view, second, objective)
        graph = discrete_graph(view)
        self.assertTrue(plan.feasible, plan.status)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        self.assertFalse(plan.dispatch_executable)
        return plan, graph

    def reject(self, graph, plan, invariant=None, **changes):
        bad = replace(plan, **changes)
        cert = verify_plan(replace(bad, plan_id=candidate_id(bad)), graph)
        self.assertFalse(cert.verified)
        if invariant:
            self.assertIn(invariant, [v["invariant"] for v in cert.violations], cert.violations)

    def test_cycle_and_auxiliary_energy_match_full_enumeration(self):
        for goal in ("makespan", "energy", "makespan_energy"):
            for human in (True, False):
                view = cycle_cut(count=2, horizon=60, auxiliary=human)
                plan, graph = self.solve(view, goal)
                optimum = cycles(60, {"slow": (30, 36), "fast": (12, 360)}, {"crew": 36} if human else {}, 2, goal)
                self.assertEqual(plan.objective_score, optimum)
                self.reject(graph, plan, total_cost=plan.total_cost+1)
                self.reject(graph, plan, objective_score=plan.objective_score+1)

    def test_wrong_equipment_duration_and_missing_auxiliary(self):
        plan, graph = self.solve(cycle_cut())
        op, = plan.operations
        altered = reschedule(plan, op, 0, 10)
        self.reject(graph, plan, "resource_cycle_s", operations=(altered,))
        self.reject(graph, plan, "resource_qualified", operations=(replace(op, resource_ids=("fast-form",)),))
        self.reject(graph, plan, operations=(replace(op, quantity=17),))
        self.reject(graph, plan, dispatch_executable=True)

    def test_setup_reconstruction_includes_initial_family_and_whole_outage_gap(self):
        matrix = {("red", "blue"): (7, 3), ("blue", "red"): (11, 5), ("red", "red"): (0, 0), ("blue", "blue"): (0, 0)}
        for outage in ((), ((10, 13),)):
            view = setup_cut(horizon=45)
            if outage:
                view["resources"][0]["unavailable_windows"] = [[stamp(view, a), stamp(view, b)] for a, b in outage]
            plan, graph = self.solve(view)
            self.assertEqual((plan.makespan_s, plan.total_cost), setup(45, "red", ("red","blue"), 10, matrix, outage))
            a, b = sorted(plan.operations, key=lambda op: op.start_s)
            moved = reschedule(plan, b, b.start_s-1, b.end_s-1)
            self.reject(graph, plan, "sequence_setup", operations=(a, moved))
            self.reject(graph, plan, total_cost=0)

    def test_intake_all_arrivals_in_half_open_windows_by_quantity(self):
        for width, limit, quantity in ((4, 1, 1), (5, 2, 1), (8, 3, 2), (8, 1, 2)):
            view = intake_cut(horizon=32, width=width, limit=limit, quantity=quantity)
            best = intake(32, width, limit, [quantity]*2)
            if best is None:
                self.assertFalse(candidate(view).feasible)
                continue
            plan, graph = self.solve(view)
            self.assertEqual(plan.makespan_s, best)
            if quantity*2 > limit:
                upstream = [op for op in plan.operations if op.operation_id == "form"]
                latest = max(upstream, key=lambda op: op.end_s)
                changed = [reschedule(plan, op, 0, 10) if op == latest else op for op in plan.operations]
                self.reject(graph, plan, "buffer_intake_window", operations=changed)

    def test_historical_arrival_remains_in_sliding_window_after_exit_and_is_not_double_counted(self):
        from tests.fakes.discrete_fixture import actual
        view = intake_cut(horizon=35)
        actual(view, start=-16, end=-5)
        actual(view, start=-5, end=-1, operation="finish", rid="machine-finish")
        event = dict(plant_namespace=view["plant_namespace"], event_id="arrival", occurred_at=stamp(view, -5),
                     kind="buffer_enter", order_id=view["orders"][0]["order_id"], operation_id="form",
                     unit_id=view["units"][0]["unit_id"], completed_quantity=1, buffer_id="queue",
                     protocol_version="1.1", schema_version="1.1", source_id="mes", stream_id="events", sequence_no=1)
        view["buffer_events"] = [event]
        plan, graph = self.solve(view)
        self.assertEqual(plan.makespan_s, intake(35, 20, 1, [1], history=((-5, 1),)))
        changed = tuple(reschedule(plan, op, 4, 14) if op.start_s == 5 else op for op in plan.operations)
        self.reject(graph, plan, "buffer_intake_window", operations=changed)
        event["occurred_at"] = stamp(view, -4)
        with self.assertRaises(CoverageError):
            candidate(view)

    def test_piece_capacity_is_checked_separately_from_intake_limit(self):
        view = intake_cut(horizon=40, quantity=2, limit=4)
        zone = view["buffers"][0]
        zone.update(capacity=2, min_lag_s=5)
        zone["lanes"][0]["capacity"] = 2
        plan, graph = self.solve(view)
        adjusted = tuple(reschedule(plan, op, 0, 10) if op.operation_id == "form" else op for op in plan.operations)
        self.reject(graph, plan, "finite_buffer", operations=adjusted)

    def test_approved_group_stays_bound_despite_a_shorter_mes_actual(self):
        from tests.fakes.discrete_fixture import actual
        view = cycle_cut(count=2)
        actual(view, end=7, rid="fast-form", resources=["fast-form", "operator"], duration=12)
        plan, graph = self.solve(view, second=7)
        self.assertEqual(plan.total_cost, 132)
        op, other = plan.operations
        self.reject(graph, plan, "execution_progress", operations=(replace(op, resource_ids=("fast-form",)), other))

    def test_locked_setup_prefix_retains_cost_and_family(self):
        from tests.fakes.discrete_fixture import actual
        view = setup_cut()
        actual(view, 1, start=-8, end=2)
        plan, graph = self.solve(view, second=5)
        self.assertEqual((plan.makespan_s, plan.total_cost), (21, 8))
        self.reject(graph, plan, "objective", total_cost=5)
        self.solve(setup_cut(), objective="reschedule_stable")

    def test_incomplete_constraints_cannot_masquerade_as_supported_discrete_l4(self):
        for view, kind in ((cycle_cut(), "resource_cycle_s"), (setup_cut(), "sequence_setup"),
                           (intake_cut(), "buffer_intake_window")):
            if kind == "resource_cycle_s":
                del view["processes"]["operations"][0]["parameters"][kind]["fast-form"]
            elif kind == "sequence_setup":
                del view["processes"][kind]["form"]["red"]["blue"]
            else:
                del view["buffers"][0]["intake_window_s"]
            with self.subTest(kind=kind), self.assertRaises(CoverageError) as exc:
                candidate(view)
            self.assertIn(kind, exc.exception.unsupported)

    def test_public_api_rejects_downgraded_metadata_or_wrong_projection(self):
        from iuos.engine.verifier import verify_flow_plan
        plan, graph = self.solve(cycle_cut())
        self.assertFalse(verify_plan(replace(plan, plan_id="retained-id"), graph).verified)
        self.assertFalse(verify_flow_plan(plan, {}, graph, {})[0].verified)
        for changes in (dict(constraint_coverage_version="k0.v1"), dict(strategy_id=""),
                        dict(order_ids=()), dict(covered_constraints=()), dict(flow_result={"status": "OPTIMAL"}),
                        dict(dispatch_executable=True), dict(wall_clock_bound=not plan.wall_clock_bound),
                        dict(source_constraints_digest="", normalized_constraints_digest="")):
            with self.subTest(changes=changes):
                self.reject(graph, plan, **changes)

    def test_repeated_or_conflicting_authoritative_arrival_is_refused(self):
        from tests.fakes.discrete_fixture import actual
        view = intake_cut()
        actual(view, start=-16, end=-5)
        actual(view, start=-5, end=-1, operation="finish", rid="machine-finish")
        event = dict(plant_namespace=view["plant_namespace"], event_id="entry", occurred_at=stamp(view, -5),
                     kind="buffer_enter", order_id=view["orders"][0]["order_id"], operation_id="form",
                     unit_id=view["units"][0]["unit_id"], completed_quantity=1, buffer_id="queue",
                     protocol_version="1.1", schema_version="1.1", source_id="mes", stream_id="events", sequence_no=1)
        view["buffer_events"] = [event]
        plan, graph = self.solve(view)
        for events in ([event, dict(event, event_id="dup", sequence_no=2)], [dict(event, kind="buffer_exit")],
                       [dict(event, completed_quantity=2)], [dict(event, operation_id="finish")],
                       [dict(event, unit_id=view["units"][1]["unit_id"])], [dict(event, resource_id="machine-finish")],
                       [dict(event, visit_index=2)], [dict(event, route_version="v99")]):
            with self.subTest(event=events):
                changed = replace(graph, buffer_events=tuple(events))
                self.assertFalse(verify_plan(plan, changed).verified)

    def test_each_piece_of_aggregate_arrival_maps_to_the_same_completion_exactly_once(self):
        from tests.fakes.discrete_fixture import actual
        view = intake_cut(limit=2, quantity=2)
        actual(view, start=-17, end=-5)
        actual(view, start=-5, end=-1, operation="finish", rid="machine-finish")
        oid = view["orders"][0]["order_id"]
        view["buffer_events"] = [dict(
            plant_namespace=view["plant_namespace"], event_id=f"entry-{i}", occurred_at=stamp(view, -5),
            kind="buffer_enter", order_id=oid, operation_id="form", unit_id=unit["unit_id"],
            completed_quantity=1, buffer_id="queue", protocol_version="1.1", schema_version="1.1",
            source_id="mes", stream_id="events", sequence_no=i+1)
            for i, unit in enumerate(view["units"]) if unit["order_id"] == oid]
        plan, graph = self.solve(view)
        self.assertEqual(plan.makespan_s, 25)
        missing = replace(graph, buffer_events=tuple(view["buffer_events"][:1]))
        self.assertFalse(verify_plan(plan, missing).verified)
