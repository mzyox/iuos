"""Physical buffer entry times constrain withdrawals of stock already on the remaining route."""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.engine import plan_schedule, verify_plan
from iuos.engine._flow_rules import verify_flow_rules
from tests.contract.test_twin_simulation_disruptions import disrupted_cell
from tests.fakes.k0_snapshots import translate


def frozen_cell(entry_s, *, completed_s=None, op_lag=0):
    cut = disrupted_cell()
    cut.update(schedules=[], materials={"requirements": [], "supplies": []})
    zone = cut["buffers"][0]
    origin = datetime.fromisoformat(cut["plant"]["shift_start"])
    stamp = lambda s: (origin + timedelta(seconds=s)).isoformat()
    zone["min_lag_s"] = 120
    zone["lanes"][0]["units"][0]["entered_at"] = stamp(entry_s) if entry_s is not None else None
    if entry_s is None:
        zone["position_basis"] = "logical_projection"
    cut["processes"]["operations"][-1]["min_lag_s"] = op_lag
    if completed_s is not None:
        cut["executions"] = [dict(execution_id="prior-completion", unit_id="opening", operation_id="form",
                                  order_id=cut["orders"][0]["order_id"], resource_id="machine-form",
                                  state="completed", completed_quantity=1, actual_starts_at=stamp(completed_s - 60),
                                  actual_ends_at=stamp(completed_s))]
    return cut


def opening_start(plan):
    return next(op.start_s for op in plan.operations if op.unit_id == "opening")


class OpeningLag(TestCase):
    def test_frozen_entry_and_elapsed_pre_shift_time_bound_opening_withdrawal(self):
        for entry_s, ready in ((0, 120), (-50, 70), (-200, 0), (None, 120)):
            with self.subTest(entry_s=entry_s):
                graph = translate(frozen_cell(entry_s))
                plan = plan_schedule(graph)
                self.assertTrue(verify_plan(plan, graph).verified)
                self.assertEqual(opening_start(plan), ready)

    def test_earlier_candidate_is_refuted_by_buffer_rules_and_z3(self):
        early = plan_schedule(translate(frozen_cell(-200)))
        cut = frozen_cell(0)
        graph = translate(cut)
        self.assertFalse(verify_flow_rules(graph.planning.flow, early.flow_result)["ok"])
        candidate = replace(early, source_constraints_digest=graph.source_constraints_digest,
                            normalized_constraints_digest=graph.normalized_constraints_digest)
        cert = verify_plan(candidate, graph)
        self.assertFalse(cert.verified)
        self.assertIn("opening_buffer_lag", str(cert.violations))
        flow = graph.planning.flow
        zone = replace(flow.inter_stage_buffers["queue"], opening_entries_s={"opening": -200})
        damaged = replace(graph, planning=replace(graph.planning, flow=replace(flow, inter_stage_buffers={"queue": zone})))
        with self.assertRaises(FidelityError) as error:
            verify_input_fidelity(cut, damaged)
        self.assertIn("opening_entries_s", str(error.exception.missing_constraints))

    def test_upstream_actual_preserves_elapsed_operation_lag_on_a_truncated_route(self):
        for entered, completed, op_lag, earliest in ((-130, -150, 240, 90), (-130, -300, 240, 0)):
            with self.subTest(upstream_end_s=completed):
                graph = translate(frozen_cell(entered, completed_s=completed, op_lag=op_lag))
                plan = plan_schedule(graph)
                self.assertTrue(plan.feasible, plan.infeasibility_explanation)
                self.assertEqual(opening_start(plan), earliest)
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
