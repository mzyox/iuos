"""Cross-check physical isolation with an exhaustive oracle, independent SMT and both planners."""

from dataclasses import replace
from unittest import TestCase

from iuos.engine import CoverageError, plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph
from tests.fakes.coverage_mutations import project, schedule_rows
from tests.helpers.exhaustive_oracle import Slot, feasible, solve
from tests.helpers.isolation_cases import isolation_view, problem_for, z3_makespan


class UnitIsolationTests(TestCase):
    def triangle(self, model, expected, **kwargs):
        view = isolation_view(model, **kwargs)
        problem = problem_for(view)
        optimum = solve(problem)
        self.assertEqual(optimum.makespan if optimum else None, expected)
        self.assertEqual(z3_makespan(view), expected)
        graph = checked_graph(view)
        plan = plan_schedule(graph, objective="makespan", approval_lead_seconds=0)
        self.assertEqual(plan.status, "OPTIMAL" if optimum else "INFEASIBLE", plan.infeasibility_explanation)
        if optimum:
            self.assertEqual(plan.makespan_s, expected)
            cert = verify_plan(plan, graph)
            self.assertTrue(cert.verified, cert.violations)
            self.assertEqual(cert.smt_status, "UNSAT")
            _, rows = schedule_rows(graph, plan)
            slots = {r["owner"] + "/" + r["stage"]: Slot(r["line"], r["wire"]["start_s"], r["wire"]["end_s"])
                     for r in rows}
            self.assertTrue(feasible(problem, slots), slots)
            self.assertFalse(any(op.unit_id == "quarantined" for op in plan.operations))
        return graph, plan

    def test_station_hold_reroutes_or_blocks_ordinary_work(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, plan = self.triangle(model, 2)
                raw, rows = schedule_rows(graph, plan)
                form, = (r for r in rows if r["stage"] == "form")
                self.assertEqual(form["line"], "parallel-form")
                form["line"] = "machine-form"
                forged = project(graph, plan, raw, rows)
                self.assertFalse(verify_plan(forged, graph).verified)
                _, failed = self.triangle(model, None, parallel_line=False)
                self.assertIn("quarantined", str(failed.infeasibility_explanation["conflict_set"]))

    def test_held_buffer_slot_paces_upstream_and_prevents_zero_time_passage_when_full(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                args = dict(position="buffer", count=2, lag=2, parallel_line=False)
                restricted, _ = self.triangle(model, 6, capacity=2, **args)
                _, faster = self.triangle(model, 5, capacity=3, **args)
                forged = replace(faster, snapshot_id=restricted.snapshot_id, version_tokens=restricted.version_tokens,
                                 source_constraints_digest=restricted.source_constraints_digest,
                                 normalized_constraints_digest=restricted.normalized_constraints_digest)
                cert = verify_plan(forged, restricted)
                self.assertFalse(cert.verified)
                self.assertRegex(str(cert.violations).lower(), r"buffer|occupancy")
                self.triangle(model, None, capacity=1, position="buffer", lag=0, parallel_line=False)

    def test_assignments_to_an_isolated_unit_fail_independent_verification(self):
        for model in (JOB, FLOW):
            for status in ("hold", "scrapped"):
                with self.subTest(model=model, status=status):
                    graph, plan = self.triangle(model, 2, status=status, position=None)
                    raw, rows = schedule_rows(graph, plan)
                    for row in rows:
                        if raw is not None:
                            row["wire"]["unit"] = "quarantined"
                        else:
                            row["spec"] = replace(row["spec"], unit_id="quarantined")
                    cert = verify_plan(project(graph, plan, raw, rows), graph)
                    self.assertFalse(cert.verified)
                    self.assertRegex(str(cert.violations).lower(), r"quarantined|unit_hold_scrapped")

    def test_scrap_requires_a_replacement_and_under_delivery_cannot_be_certified(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                options = dict(status="scrapped", position=None, parallel_line=False)
                graph, plan = self.triangle(model, 2, **options)
                short, failed = self.triangle(model, None, replacement=False, **options)
                self.assertRegex(str(failed.infeasibility_explanation["conflict_set"]), r"order_shortfall|unit_scrapped")
                forged = replace(plan, snapshot_id=short.snapshot_id, version_tokens=short.version_tokens,
                                 source_constraints_digest=short.source_constraints_digest,
                                 normalized_constraints_digest=short.normalized_constraints_digest)
                cert = verify_plan(forged, short)
                self.assertFalse(cert.verified)
                self.assertRegex(str(cert.violations), r"order_shortfall|unit_scrapped")

    def test_rework_and_repair_explicitly_refused_by_planner_and_verifier(self):
        for model in (JOB, FLOW):
            _, candidate = self.triangle(model, 2)
            for status in ("rework", "repair"):
                with self.subTest(model=model, status=status):
                    v = isolation_view(model, status=status, position=None)
                    graph = checked_graph(v)
                    with self.assertRaises(CoverageError) as exc:
                        plan_schedule(graph)
                    self.assertIn("quarantined", exc.exception.unsupported["unit_rework_repair"])
                    cert = verify_plan(candidate, graph)
                    self.assertFalse(cert.verified)
                    self.assertIn("unit_rework_repair", cert.unsupported_constraints)

    def test_two_replacement_units_each_supply_one_deliverable_to_the_same_order(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = isolation_view(model, status="scrapped", position=None, count=2, parallel_line=False)
                first, second = view["orders"]
                first["quantity"] = 2
                view["orders"].remove(second)
                for u in view["units"]:
                    u["order_id"] = first["order_id"]
                for prefix in ("order", "schedule", "execution"):
                    del view["revisions"][prefix + ":" + second["order_id"]]
                problem = problem_for(view)
                self.assertEqual((solve(problem).makespan, z3_makespan(view)), (3, 3))
                graph = checked_graph(view)
                plan = plan_schedule(graph, objective="makespan", approval_lead_seconds=0)
                self.assertTrue(verify_plan(plan, graph).verified)
                deliveries = [op.unit_id for op in plan.operations if op.operation_id.split("/")[0] == "finish"]
                self.assertCountEqual(deliveries, ["work-0", "work-1"])
                first["quantity"] = 1
                self.assertEqual((solve(problem_for(view)).makespan, z3_makespan(view)), (2, 2))
                surplus = checked_graph(view)
                selected = plan_schedule(surplus, objective="makespan", approval_lead_seconds=0)
                self.assertEqual(selected.makespan_s, 2)
                self.assertTrue(verify_plan(selected, surplus).verified)
                self.assertEqual(len({o.unit_id for o in selected.operations}), 1)
                first["quantity"] = 2
                view["units"].remove(next(u for u in view["units"] if u["unit_id"] == "work-1"))
                self.assertIsNone(solve(problem_for(view)))
                self.assertIsNone(z3_makespan(view))
                self.assertEqual(plan_schedule(checked_graph(view)).status, "INFEASIBLE")
