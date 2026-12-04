"""FIFO order survives a discrete replan across its APS scope boundary."""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest import TestCase

from iuos.domain.canonical import _normalize
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.engine.flow_dispatch import scheduled_flow_operations
from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import validate
from tests.contract.test_twin_simulation_disruptions import disrupted_cell
from tests.fakes.k0_snapshots import schedulable_view, translate


def fifo_view():
    view = schedulable_view("discrete_job_shop")
    view["buffers"][0]["min_lag_s"] = 0
    view["orders"].append({**view["orders"][0], "order_id": "ORDER-B"})
    view["units"].append({**view["units"][0], "order_id": "ORDER-B", "unit_id": "second-unit"})
    return view


def stamp(view, seconds):
    anchor = datetime.fromisoformat(view["plant"]["shift_start"])
    return (anchor + timedelta(seconds=seconds)).isoformat()


def external_booking(view, stage, start):
    return dict(allocation_id="external-" + stage, order_id="ORDER-B", unit_id="second-unit", operation_id=stage,
                resource_ids=["machine-" + stage], starts_at=stamp(view, start), ends_at=stamp(view, start + 60),
                quantity=1)


def retime(operation, view, start):
    end = start + operation.duration_s
    return replace(operation, start_s=start, end_s=end, starts_at=stamp(view, start), ends_at=stamp(view, end),
                   start_min=start // 60, end_min=end // 60)


class FifoCoverageTests(TestCase):
    def checked_plan(self, view, orders=None):
        validate("snapshot", view)
        validate_topology(view)
        graph = translate(view)
        plan = plan_schedule(graph, order_ids=orders, objective="makespan", approval_lead_seconds=0)
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        certificate = verify_plan(plan, graph)
        self.assertTrue(certificate.verified, certificate.violations)
        self.assertIn("buffer_fifo_order", plan.covered_constraints)
        self.assertIn("buffer_fifo_order", certificate.covered_constraints)
        return graph, plan

    def assert_overtake_refused(self, graph, forged):
        cert = verify_plan(forged, graph)
        self.assertFalse(cert.verified)
        self.assertTrue(cert.violations)
        self.assertRegex(str(cert.violations).lower(), r"fifo|resequence")
        self.assertIn("queue", str(cert.violations))

    def test_arrival_order_constrains_both_planned_units_and_external_plans(self):
        view = fifo_view()
        graph, plan = self.checked_plan(view)
        by_stage = {stage: sorted((op.end_s if stage == "form" else op.start_s, op.order_id)
                                  for op in plan.operations if op.operation_id == stage)
                    for stage in ("form", "finish")}
        self.assertEqual([oid for _, oid in by_stage["form"]], [oid for _, oid in by_stage["finish"]])
        # Every duration, resource booking, predecessor and buffer capacity still fits these times.
        times = {("ORDER-A", "form"): 0, ("ORDER-B", "form"): 60,
                 ("ORDER-B", "finish"): 120, ("ORDER-A", "finish"): 180}
        changed = tuple(retime(op, view, times[op.order_id, op.operation_id]) for op in plan.operations)
        forged = replace(plan, operations=changed, makespan_s=240, makespan_min=4, objective_score=240)
        self.assert_overtake_refused(graph, forged)

    def test_out_of_scope_arrival_cannot_be_overtaken_by_scoped_job(self):
        view = fifo_view()
        view["schedules"] = [external_booking(view, "form", 0), external_booking(view, "finish", 300)]
        graph, plan = self.checked_plan(view, ["ORDER-A"])
        self.assertEqual({op.order_id for op in plan.operations}, {"ORDER-A"})
        operations = {op.operation_id: op for op in plan.operations}
        self.assertGreaterEqual(operations["form"].start_s, 60)
        self.assertGreaterEqual(operations["finish"].start_s, 360)
        changed = (retime(operations["form"], view, 60), retime(operations["finish"], view, 120))
        forged = replace(plan, operations=changed, makespan_s=180, makespan_min=3, objective_score=180)
        self.assert_overtake_refused(graph, forged)

    def test_scoped_job_that_arrives_first_can_finish_ahead_of_external_reservation(self):
        view = fifo_view()
        view["schedules"] = [external_booking(view, "form", 120), external_booking(view, "finish", 300)]
        graph, plan = self.checked_plan(view, ["ORDER-A"])
        self.assertEqual([(op.operation_id, op.start_s, op.end_s) for op in plan.operations],
                         [("form", 0, 60), ("finish", 60, 120)])
        upstream, downstream = plan.operations
        forged = replace(plan, operations=(upstream, retime(downstream, view, 360)), makespan_s=420,
                         makespan_min=7, objective_score=420)
        self.assert_overtake_refused(graph, forged)

    def test_single_lane_support_does_not_authorize_swaps_or_multiple_lanes(self):
        for update in ({"resequence_policy": {"allow_resequence": True, "max_swap_window": 1}},
                       {"kind": "multi_lane", "lanes": [{"lane_id": "one", "capacity": 2, "units": []},
                                                        {"lane_id": "two", "capacity": 3, "units": []}]}):
            with self.subTest(update=update):
                view = fifo_view()
                view["buffers"][0].update(update)
                validate("snapshot", view)
                validate_topology(view)
                with self.assertRaises(CoverageError) as error:
                    plan_schedule(translate(view))
                self.assertIn("queue", error.exception.unsupported["buffer_resequence_policy"])


class FlowFifoCoverageTests(TestCase):
    def setUp(self):
        view = disrupted_cell()
        # The opening unit waits for its material until second 3600. Only
        # overtaking would allow the other unit to use the finishing line early.
        for unit in view["units"]:
            if unit["unit_id"] != "opening":
                unit["options"] = []
        validate("snapshot", view)
        validate_topology(view)
        self.graph = translate(view)
        self.plan = plan_schedule(self.graph, objective="makespan", approval_lead_seconds=0)
        self.assertTrue(self.plan.feasible, self.plan.infeasibility_explanation)

    def test_new_arrival_waits_for_the_opening_unit_to_leave(self):
        times = {op.operation_id: op for op in self.plan.operations}
        opening, incoming = times["finish/opening"], times["finish/VIN-02"]
        self.assertGreaterEqual(opening.start_s, 3600)
        self.assertGreaterEqual(incoming.start_s, opening.end_s)
        cert = verify_plan(self.plan, self.graph)
        self.assertTrue(cert.verified, cert.violations)

    def test_verifier_rejects_zero_dwell_crossing_an_occupied_single_slot(self):
        raw = _normalize(self.plan.flow_result)
        raw.update(makespan_s=3660, objective_value=3660, objective_bound=3660)
        upstream, = raw["stages"]["machine-form"]
        upstream.update(start_s=0, end_s=60)
        finishing = raw["stages"]["machine-finish"]
        by_unit = {row["unit"]: row for row in finishing}
        by_unit["VIN-02"].update(start_s=60, end_s=120)
        by_unit["opening"].update(start_s=3600, end_s=3660)
        finishing.sort(key=lambda row: row["start_s"])
        operations = scheduled_flow_operations(self.graph.planning.flow, raw)
        forged = replace(self.plan, operations=operations, flow_result=raw, makespan_s=3660,
                         makespan_min=61, objective_score=3660)
        cert = verify_plan(forged, self.graph)
        self.assertFalse(cert.verified)
        self.assertRegex(str(cert.violations).lower(), r"fifo|overtak")
        self.assertNotIn("candidate_projection", str(cert.violations))
