"""A physical disposition changes both order demand evidence and dispatch eligibility."""
from dataclasses import replace
from unittest import TestCase

from iuos.engine import CoverageError, plan_schedule, verify_plan
from tests.fakes.coverage_cases import checked_graph, FLOW, JOB, stamp
from tests.contract.test_twin_simulation import allocation
from tests.helpers.isolation_cases import isolation_view
from twin_hub.simulation import RunStore


class IsolationContract(TestCase):
    def test_scrap_shortfall_is_proved_and_a_forged_feasible_flag_cannot_hide_it(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph = checked_graph(isolation_view(model, "scrapped", None, replacement=False))
                plan = plan_schedule(graph)
                self.assertEqual(plan.status, "INFEASIBLE")
                self.assertFalse(plan.feasible)
                reason = plan.infeasibility_explanation
                self.assertEqual(reason["conflict_set"], reason["sufficient_conflict_set"])
                row, = reason["conflict_set"]
                self.assertEqual((row["constraint"], row["order_id"], row["required"], row["normal"]),
                                 ("order_shortfall", "work-0", 1, 0))
                self.assertIn("quarantined", row["scrapped_units"])
                cert = verify_plan(replace(plan, feasible=True, status="OPTIMAL"), graph)
                self.assertFalse(cert.verified)
                self.assertIn("order_shortfall", {v["invariant"] for v in cert.violations})

    def test_entirely_held_demand_defers_safely_and_cannot_be_dispatched(self):
        for model in (JOB, FLOW):
            graph = checked_graph(isolation_view(model, "hold", None, replacement=False))
            plan = plan_schedule(graph)
            self.assertTrue(plan.feasible)
            self.assertEqual(plan.operations, ())
            self.assertFalse(plan.dispatch_executable)
            self.assertTrue(verify_plan(plan, graph).verified)
            self.assertFalse(verify_plan(replace(plan, dispatch_executable=True), graph).verified)
            fake = replace(plan, flow_result={"stages": {}, "status": "OPTIMAL", "makespan_s": 999})
            self.assertFalse(verify_plan(fake, graph).verified)

    def test_twin_reports_shortfall_and_identifies_blocking_held_station(self):
        for model in (JOB, FLOW):
            for status, position, rule in (("scrapped", None, "order_shortfall"),
                                           ("hold", "station", "held_station_capacity")):
                view = isolation_view(model, status, position, parallel_line=False, replacement=status=="hold")
                run = RunStore().create(view, [])
                for track in ("baseline", "candidate"):
                    self.assertIn(rule, {v["rule"] for v in run["tracks"][track]["violations"]})

    def test_tampered_flow_projection_cannot_erase_a_held_slot(self):
        graph = checked_graph(isolation_view(FLOW))
        candidate = plan_schedule(graph)
        flow = graph.planning.flow
        units = tuple(replace(u, status="normal", current_position=None) if u.id=="quarantined" else u for u in flow.units)
        broken = replace(graph, planning=replace(graph.planning, flow=replace(flow, units=units)))
        with self.assertRaises(CoverageError):
            plan_schedule(broken)
        self.assertFalse(verify_plan(candidate, broken).verified)

    def test_confirmed_running_hold_cannot_release_a_station_at_its_old_scheduled_end(self):
        for model in (JOB, FLOW):
            view = isolation_view(model, "hold", None, parallel_line=False)
            view["executions"] = [dict(execution_id="frozen-start", order_id="work-0", unit_id="quarantined",
                                       operation_id="form", state="running", resource_id="machine-form",
                                       actual_starts_at=stamp(view, 0), starts_at=stamp(view, 0),
                                       ends_at=stamp(view, 1), completed_quantity=0)]
            with self.subTest(model=model):
                plan = plan_schedule(checked_graph(view))
                self.assertEqual(plan.status, "INFEASIBLE")
                self.assertIn("quarantined", str(plan.infeasibility_explanation["conflict_set"]))

    def test_twin_retains_both_upstream_actuals_but_finishes_only_one_replacement(self):
        for model in (JOB, FLOW):
            view = isolation_view(model, "scrapped", None, parallel_line=False)
            unit = view["units"][0]
            view["units"].append(dict(unit, unit_id="spare"))
            view["executions"] = [dict(execution_id=f"prior-{i}", order_id="work-0", unit_id=uid,
                                       operation_id="form", state="completed", resource_id="machine-form",
                                       actual_starts_at=stamp(view, i-3), actual_ends_at=stamp(view, i-2),
                                       completed_quantity=1) for i, uid in enumerate(("spare", "work-0"))]
            approved = allocation(view, "work-0", "finish", "machine-finish", 0)
            data = RunStore().create(view, [approved])["tracks"]["candidate"]["operations"]
            self.assertEqual({r["unit_id"] for r in data if r["locked"] and r["end_s"] is not None}, {"spare","work-0"})
            self.assertEqual([r["unit_id"] for r in data if r["operation_id"] == "finish" and r["start_s"] is not None],
                             ["work-0"])
