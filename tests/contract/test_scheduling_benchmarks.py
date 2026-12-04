"""Compare scheduling outcomes and independent certificates across the benchmark matrix."""

from collections import Counter
from dataclasses import replace
from datetime import datetime
from time import perf_counter
from unittest import TestCase

from iuos.domain import InterStageBuffer
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.engine.st_codegen import prove_st_interlocks, split_plc_programs
from tests.contract.scheduling_benchmark_inputs import BOOK, graph_for, options_for


class SchedulingBenchmarks(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite_start = perf_counter()
        requested = set(BOOK["cases"])
        implemented = {m.removeprefix("test_") for m in dir(cls) if m.startswith("test_")}
        if implemented != requested:
            raise AssertionError(f"Benchmark catalog mismatch: {implemented ^ requested}")

    @classmethod
    def tearDownClass(cls):
        elapsed = perf_counter() - cls.suite_start
        if elapsed > BOOK["suite_limit_s"]:
            raise AssertionError(f"Benchmark suite took {elapsed:.3f}s")

    def setUp(self):
        self.started = perf_counter()
        self.case = BOOK["cases"][self._testMethodName.removeprefix("test_")]

    def tearDown(self):
        self.assertLessEqual(perf_counter() - self.started, self.case["limit_s"])

    def solve(self, graph, **overrides):
        options = {**options_for(graph, self.case), **overrides}
        return plan_schedule(graph, max_solve_seconds=self.case["limit_s"],
                             approval_lead_seconds=0, **options)

    def certified(self, graph, *, plc=False):
        plan = self.solve(graph)
        self.assertEqual((plan.status, plan.feasible), ("OPTIMAL", True), plan.infeasibility_explanation)
        cert = verify_plan(plan, graph, include_plc_codegen=plc)
        self.assertEqual((cert.smt_status, cert.verified), ("UNSAT", True), cert.violations)
        self.assertEqual(cert.covered_constraints, plan.covered_constraints)
        self.assertEqual(cert.strategy_id, self.case["strategy"])
        self.assertLessEqual(set(self.case["covers"]), set(cert.covered_constraints))
        for metric, value in self.case["metrics"].items():
            self.assertEqual(getattr(plan, metric), value, metric)
        return plan, cert

    def check_locks(self, graph, plan):
        by_key = {(o.order_id, o.operation_id): o for o in plan.operations}
        locked = {(r.order_id, r.operation_id): r for r in graph.executions.values() if r.assignment_locked()}
        self.assertEqual({r.state for r in locked.values()}, {"completed", "running"})
        for key, row in locked.items():
            op = by_key[key]
            actual = datetime.fromisoformat(row.actual_starts_at)
            duration = datetime.fromisoformat(row.ends_at) - datetime.fromisoformat(row.starts_at)
            end = datetime.fromisoformat(row.actual_ends_at) if row.state == "completed" else actual + duration
            self.assertEqual((datetime.fromisoformat(op.starts_at), datetime.fromisoformat(op.ends_at),
                              op.resource_ids), (actual, end, (row.resource_id,)))
        for key in by_key.keys() - locked.keys():
            self.assertGreaterEqual(by_key[key].start_s, self.case["as_of_s"])

    def test_discrete_converging_dag_soak_buffer(self):
        graph = graph_for(self.case)
        plan, cert = self.certified(graph)
        holds = []
        for order in graph.orders:
            ops = {o.operation_id: o for o in plan.operations if o.order_id == order}
            self.assertGreaterEqual(ops["pour"].start_s, max(ops["sort"].end_s, ops["flash"].end_s))
            self.assertEqual(ops["pour"].resource_ids, ("pot-low",))
            holds.append((ops["pour"].end_s, ops["test"].start_s))
        self.assertTrue(all(end - start >= 15 for start, end in holds))
        first, second = sorted(holds)
        self.assertLessEqual(first[1], second[0])
        self.assertEqual((cert.materials["resin"]["total_consumed"], cert.materials["resin"]["closing_balance"]), (2, 0))

    def test_discrete_rolling_three_state_ledger(self):
        graph = graph_for(self.case)
        plan, cert = self.certified(graph)
        self.assertEqual({r.state for r in graph.executions.values()}, {"completed", "running", "scheduled"})
        self.check_locks(graph, plan)
        stock = cert.materials["kit"]
        self.assertEqual([stock[k] for k in ("opening_balance", "historical_issued", "expected_arrivals",
                                             "available_for_pending", "pending_demand", "closing_balance")],
                         [2, 2, 1, 0, 1, 0])
        issued = [e for e in stock["events"] if e["kind"] == "consumption"]
        self.assertEqual(Counter((e["id"], e["execution_state"], e["quantity"]) for e in issued),
                         Counter([("wip/test", "completed", 1), ("fresh/fill", "running", 1),
                                  ("fresh/test", "scheduled", 1)]))

    def test_discrete_outage_detour_and_plc_standby(self):
        cool = graph_for({**self.case, "temperature_c": {}})
        normal = self.solve(cool)
        self.assertEqual((normal.status, normal.objective_score, normal.operations[0].resource_ids),
                         ("OPTIMAL", 10, ("primary",)))
        self.assertEqual(verify_plan(normal, cool, include_plc_codegen=True).smt_status, "UNSAT")
        graph = graph_for(self.case)
        plan, cert = self.certified(graph, plc=True)
        operation, = plan.operations
        self.assertEqual((operation.resource_ids, operation.start_s), (("spare",), 9))
        self.assertIn("primary", plan.disabled_resources)
        self.assertEqual(cert.standby_resources, ("primary",))
        self.assertTrue(cert.st_interlocks_proved)
        self.assertEqual(set(cert.st_proof_model["inputs"]), {"MachineReady", "SafetyInterlockOk", "EmergencyStopN"})
        self.assertIn("StartCycle = FALSE", cert.st_proof_model["standby_invariant"])
        programs = dict(split_plc_programs(cert.structured_text, sorted(graph.control)))
        self.assertEqual(prove_st_interlocks(programs["primary"], require_stopped=True), (True, None))
        self.assertIn("StartCycle := TRUE", programs["spare"])

    def test_discrete_infeasible_conflict_and_thresholds(self):
        graph = graph_for(self.case)
        hard = self.solve(graph, diagnose_thresholds=True)
        self.assertEqual((hard.status, hard.feasible), ("INFEASIBLE", False))
        self.assertFalse(hard.operations)
        core = hard.infeasibility_explanation["sufficient_conflict_set"]
        causes = {(c["constraint"], c["object_id"]) for c in core}
        self.assertIn(("hard_deadline", "due"), causes)
        self.assertIn(("time_phased_material", "inbound"), causes)
        shortage, = hard.material_shortages
        self.assertEqual((shortage["item"], shortage["required_qty"], shortage["available_qty"],
                          shortage["shortage_qty"], shortage["next_supply"]["available_s"]),
                         ("resin", 1, 0, 1, 35))
        threshold, = hard.critical_thresholds
        edge = self.case["threshold_s"]
        self.assertEqual((threshold["status"], threshold["order_id"], threshold["earliest_feasible_due_s"]),
                         ("exact", "due", edge))
        for deadline in (edge - 1, edge, edge + 1):
            probe = replace(graph, orders={"due": replace(graph.orders["due"], due_s=deadline)})
            if deadline >= edge:
                self.certified(probe)
            else:
                self.assertEqual(self.solve(probe).status, "INFEASIBLE")

    def test_discrete_weighted_soft_tardiness(self):
        graph = graph_for(self.case)
        plan, cert = self.certified(graph)
        self.assertEqual(dict(plan.tardiness_s), {"priority": 0, "standard": 10})
        self.assertIn("tardiness", cert.checked_invariants)
        orders = {key: replace(graph.orders[key], tardiness_weight=graph.orders[other].tardiness_weight)
                  for key, other in (("priority", "standard"), ("standard", "priority"))}
        reversed_weights, _ = self.certified(replace(graph, orders=orders))
        self.assertEqual(dict(reversed_weights.tardiness_s), {"priority": 10, "standard": 0})

    def test_flow_high_mix_sequence_window_buffer(self):
        graph = graph_for(self.case)
        plan, cert = self.certified(graph)
        paint = plan.flow_result["stages"]["P"]
        colours = {unit.id: unit.attributes["P"] for unit in graph.planning.flow.units}
        runs = [colours[row["unit"]] for row in paint]
        self.assertEqual(runs[0], runs[1])
        self.assertNotEqual(runs[1], runs[2])
        self.assertEqual(runs[2], runs[3])
        heavy = {unit.id for unit in graph.planning.flow.units if "pack" in unit.options}
        final = [row["unit"] for row in plan.flow_result["stages"]["A"]]
        self.assertTrue(all(len(set(pair) & heavy) <= 1 for pair in zip(final, final[1:])))
        stock = cert.materials["pack"]
        self.assertEqual((stock["total_arrivals"], stock["total_consumed"], stock["closing_balance"]), (1, 2, 0))

    def test_flow_rolling_locked_actuals_and_tardiness(self):
        graph = graph_for(self.case)
        plan, _ = self.certified(graph)
        self.check_locks(graph, plan)
        self.assertEqual(plan.tardiness_s, self.case["tardiness_s"])
        start, end = self.case["outage"][1:]
        for op in plan.operations:
            if "A" in op.resource_ids:
                self.assertTrue(op.end_s <= start or op.start_s >= end)

    def test_coverage_fail_closed_matrix(self):
        for row in self.case["matrix"]:
            with self.subTest(**row):
                graph = graph_for(BOOK["cases"][row["source"]])
                kind, subject = row["kind"], row["object_id"]
                if row["input"] == "parameter":
                    process = graph.processes["route"]
                    spec, = process.operations
                    graph = replace(graph, processes={"route": replace(process, operations=(
                        replace(spec, parameters={kind: 1}),))})
                elif row["input"] == "mixed":
                    buf = InterStageBuffer("foreign-buffer", "foreign-feed", "foreign-exit", 1)
                    graph = replace(graph, planning=replace(graph.planning, inter_stage_buffers=(buf,)))
                else:
                    graph = replace(graph, constraints=({"kind": kind, "object_id": subject},))
                with self.assertRaises(CoverageError) as failure:
                    plan_schedule(graph, strategy=row["strategy"])
                self.assertEqual(failure.exception.unsupported, {kind: [subject]})
