"""A scoped order selection must contain both visits of a routed physical handoff."""

from dataclasses import replace
from unittest import TestCase

from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import JOB, checked_graph
from tests.helpers.marriage_cases import marriage_view


class CrossOrderMarriageTests(TestCase):
    def test_both_work_orders_participate_in_a_bound_handoff(self):
        view = marriage_view(JOB, lag=2)
        parent = view["orders"][0]["order_id"]
        child_order = "component-order"
        view["orders"].append(dict(view["orders"][0], order_id=child_order))
        view["units"][0]["order_id"] = child_order
        graph = checked_graph(view)
        plan = plan_schedule(graph, objective="makespan", approval_lead_seconds=0)
        self.assertTrue(verify_plan(plan, graph).verified)
        steps = {op.unit_id: op for op in plan.operations}
        self.assertGreaterEqual(steps["VIN"].start_s, steps["battery-01"].end_s + 2)
        for included, missing in ((parent, child_order), (child_order, parent)):
            with self.subTest(included=included):
                with self.assertRaisesRegex(ValueError, missing):
                    plan_schedule(graph, order_ids=[included])
                kept = tuple(op for op in plan.operations if op.order_id == included)
                forged = replace(plan, order_ids=(included,), operations=kept)
                cert = verify_plan(forged, graph)
                self.assertFalse(cert.verified)
                self.assertIn(missing, str(cert.violations))
