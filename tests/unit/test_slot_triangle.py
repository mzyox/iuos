"""Cross-check tiny physical slot schedules against exhaustive enumeration and replay."""
from itertools import product
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan
from southbound_kit.mock_receiver.validation import validate_wire
from tests.fakes.coverage_cases import stamp
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
from tests.fakes.slot_fixture import slot_cut
from tests.helpers.slot_oracle import Block, Machine, Placement, Slot, Visit, feasible, solve


def case(horizon, quota, setup, stop, cap):
    cut = slot_cut(quota=quota)
    cut["plant"]["horizon_s"] = horizon
    cut["orders"][0].update(due_s=horizon, due_at=stamp(cut, horizon))
    cut["processes"]["operations"][0]["duration_s"] = 2
    slots = cut["topology"]["slots"]
    if setup:
        slots[0]["initial_setup"] = "cold"
        cut["processes"]["sequence_setup"]["form"]["cold"] = {"type": dict(duration_s=1, cost=2)}
    if stop:
        slots[0]["unavailable_windows"] = [[stamp(cut, 0), stamp(cut, stop)]]
    if cap:
        cut["processes"]["sliding_window_caps"] = [dict(option="opt", window=2, limit=1)]
        for unit in cut["units"]:
            unit["options"] = ["opt"]
    visits = tuple(Visit(u["operation_instances"][0]["operation_instance_id"], u["unit_id"], "type", 2,
                         options=tuple(u["options"])) for u in cut["units"])
    problem = Machine("machine-form", horizon, (Slot("A", "cold" if setup else "type"), Slot("B", "type")),
                      visits, quota=quota, changes={("cold", "type"): (1, 2)},
                      blocks=(Block("local", "A", 0, stop),) if stop else (),
                      caps=(("opt", 2, 1),) if cap else ())
    return cut, problem


def replay(cut, plan):
    rows = [dict(operation_id=op.operation_id, operation_instance_id=op.operation_instance_id,
                 visit_index=op.visit_index, route_version=op.route_version, order_id=op.order_id, unit_id=op.unit_id,
                 resource_ids=list(op.resource_ids), start_s=op.start_s, end_s=op.end_s, release_s=op.end_s,
                 slot_id=op.slot_id, segment_id=op.segment_id, locked=False) for op in plan.operations]
    by_id = {r["operation_instance_id"]: r for group in plan.flow_result["stages"].values() for r in group}
    for row in rows:
        setup = by_id[row["operation_instance_id"]]["setup_s"]
        if setup:
            row["setup_start_s"] = row["start_s"] - setup
    return verify_no_disturbance(cut, dict(binding=cut_binding(cut), selected_order_ids=list(plan.order_ids),
                                          material_lot_allocations=[], buffer_events=[], operations=rows))


class SlotTriangle(TestCase):
    def test_bounded_grid(self):
        totals = [0, 0]
        for params in product((2, 3, 4), (1, 2), (False, True), (0, 1), (False, True)):
            with self.subTest(params=params):
                cut, problem = case(*params)
                validate_wire("1.1", "snapshot", cut)
                graph = graph_from_cut(cut, 78, 10)
                expected = solve(problem)
                plan = plan_schedule(graph, objective="changeover")
                self.assertEqual(plan.feasible, expected is not None)
                totals[int(plan.feasible)] += 1
                if expected is None:
                    self.assertEqual(plan.status, "INFEASIBLE")
                    continue
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
                self.assertEqual((plan.total_cost, plan.makespan_s), expected.objective)
                assigned = {op.operation_instance_id: Placement(op.resource_ids[0], op.slot_id, op.start_s, op.end_s)
                            for op in plan.operations}
                self.assertTrue(feasible(problem, assigned))
                report = replay(cut, plan)
                self.assertTrue(report["passed"], report)
        self.assertEqual(sum(totals), 48)
        self.assertTrue(all(totals))
