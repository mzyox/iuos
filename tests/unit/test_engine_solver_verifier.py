"""Cross-domain snapshot, CP-SAT scheduling, and Z3 proof tests."""

from dataclasses import replace
from datetime import datetime
from hashlib import sha256
import unittest
from unittest.mock import patch

from iuos.domain import ExecutionRecord, IrDialect, OperationalState, Resource6RNode, ResourceDimension, ScheduleAllocation
from iuos.engine import (
    diagnose_graph, generate_structured_text, prove_st_interlocks, solve_schedule, sync_semantic_graph, verify_plan,
)
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class GraphTests(unittest.TestCase):
    def test_telemetry_overrides_aps_state_and_each_sync_reads_fresh(self):
        adapters = build_fake_bundle()
        original = adapters.telemetry.samples["M1"]
        for state in (OperationalState.STOPPED, OperationalState.DEGRADED, OperationalState.MAINTENANCE,
                      OperationalState.IDLE):
            with self.subTest(state=state):
                temperature = 84 if state == OperationalState.IDLE else 60
                adapters.telemetry.samples["M1"] = replace(original, state=state, measurements={"spindle_temp_c": temperature})
                graph = sync_semantic_graph("plant", adapters, order_ids=("ORD-A",), resource_ids=("M1",))
                self.assertEqual(set(graph.orders), {"ORD-A"})
                self.assertEqual(set(graph.resources), {"M1"})
                self.assertEqual(graph.resources["M1"].state, OperationalState.STOPPED)
                self.assertEqual(graph.resources["M1"].metrics["spindle_temp_c"], temperature)
                self.assertEqual(graph.resources["M1"].metrics["power_kw"], 3)
                self.assertEqual(set(e.dialect for e in graph.entities.values()),
                                 {IrDialect.PLAN, IrDialect.PROCESS, IrDialect.CONTROL})
                self.assertEqual(dict(graph.version_tokens), {"schedule:ORD-A": "0", "execution:ORD-A": "0", "control:M1": "v2",
                                                             "order:ORD-A": adapters.order.read_versions(["ORD-A"])["ORD-A"]})
        adapters.telemetry.samples["M1"] = original
        self.assertTrue(sync_semantic_graph("plant", adapters).resources["M1"].is_available())

    def test_diagnosis_reports_overheat_version_drift_and_capability_gaps(self):
        allocation = ScheduleAllocation("alloc-a", "ORD-A", "cut", ("M1",), "08:00", "08:20", 0, 20)
        execution = ExecutionRecord("exec-a", "ORD-A", "cut", "scheduled", resource_id="M1", process_version="v1")
        adapters = build_fake_bundle(allocations=(allocation,), executions=(execution,))
        adapters.control.snapshots["M1"] = replace(adapters.control.snapshots["M1"], program_version="v0")
        original = adapters.telemetry.samples["M1"]
        adapters.telemetry.samples["M1"] = replace(original, measurements={"spindle_temp_c": 85})
        findings = diagnose_graph(sync_semantic_graph("plant", adapters))
        fault, = findings["allocation_faults"]
        self.assertEqual((fault["order_id"], fault["resource_id"], fault["overheated"]), ("ORD-A", "M1", True))
        self.assertEqual({(row["source"], row["observed_version"]) for row in findings["process_version_drift"]},
                         {("execution", "v1"), ("control", "v0")})
        self.assertEqual({(row["order_id"], row["operation_id"]) for row in findings["capability_gaps"]},
                         {("ORD-A", "cut"), ("ORD-B", "cut")})


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        self.adapters = build_fake_bundle()
        self.graph = sync_semantic_graph("plant", self.adapters)

    def test_single_order_precedence_and_capability_pruning(self):
        resource = self.adapters.schedule.resources["M2"]
        self.adapters.schedule.resources["M4"] = replace(resource, resource_id="M4", state=OperationalState.LOCKED)
        graph = sync_semantic_graph("plant", self.adapters)
        plan = solve_schedule(graph, ["ORD-A"], shift_start="23:50")
        self.assertTrue(plan.feasible)
        first, second = plan.operations
        self.assertEqual((first.order_id, first.resource_ids, second.resource_ids), ("ORD-A", ("M1",), ("M3",)))
        self.assertLessEqual(first.end_min, second.start_min)
        self.assertEqual(plan.makespan_min, 30)
        self.assertEqual(plan.disabled_resources, ("M4",))
        self.assertIn("missing capabilities", plan.rejected_candidates["ORD-A/cut/M2"])
        self.assertIn("unavailable", plan.rejected_candidates["ORD-A/cut/M4"])
        self.assertGreater(datetime.fromisoformat(first.ends_at).date(), datetime.fromisoformat(first.starts_at).date())

    def test_multi_order_and_z3_unsat(self):
        plan = solve_schedule(self.graph, ["ORD-B", "ORD-A"])
        self.assertTrue(plan.feasible)
        self.assertEqual(len(plan.operations), 4)
        first, next_cut = [op for op in plan.operations if op.operation_id == "cut"]
        self.assertLessEqual(first.end_min, next_cut.start_min)
        for order_id in self.graph.orders:
            cut, inspect = [op for op in plan.operations if op.order_id == order_id]
            self.assertLessEqual(cut.end_min, inspect.start_min)
        cert = verify_plan(plan, self.graph)
        self.assertTrue(cert.verified)
        self.assertEqual(cert.smt_status, "UNSAT")
        repeated = verify_plan(plan, self.graph)
        self.assertEqual((cert.plan_digest, cert.change_digest), (repeated.plan_digest, repeated.change_digest))

    def test_energy_cost_prefers_lower_power_qualified_resource(self):
        resources = dict(self.graph.resources)
        resources["M2"] = replace(resources["M2"], capabilities={"precision"}, metrics={"power_kw": 1})
        plan = solve_schedule(replace(self.graph, resources=resources), ["ORD-A"])
        self.assertEqual(plan.operations[0].resource_ids, ("M2",))

    def test_operation_with_two_roles_reserves_both_resources(self):
        process = self.graph.processes["PROC-A"]
        cut, inspect = process.operations
        cut = replace(cut, required_roles=("cutting", "operator"))
        operator = Resource6RNode("H1", ResourceDimension.HUMAN, "operator", {"precision"})
        graph = replace(self.graph, resources={**self.graph.resources, "H1": operator},
                        processes={process.process_id: replace(process, operations=(cut, inspect))})
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertEqual(plan.operations[0].resource_ids, ("H1", "M1"))
        self.assertTrue(verify_plan(plan, graph).verified)

    def test_infeasible_or_empty_plans_are_never_unsat(self):
        for plan in (solve_schedule(self.graph, horizon_min=5), solve_schedule(self.graph, [])):
            with self.subTest(plan=plan.plan_id):
                self.assertFalse(plan.feasible)
                self.assertEqual(plan.operations, ())
                cert = verify_plan(plan, self.graph)
                self.assertFalse(cert.verified)
                self.assertEqual(cert.smt_status, "INFEASIBLE")

    def assert_violation(self, plan, graph, invariant):
        cert = verify_plan(plan, graph)
        self.assertFalse(cert.verified)
        self.assertEqual(cert.smt_status, "SAT")
        self.assertIn(invariant, [item["invariant"] for item in cert.counterexample["violations"]])

    def test_z3_rejects_two_operations_overlapping_on_the_same_machine(self):
        plan = solve_schedule(self.graph)
        first_order = {op.operation_id: op for op in plan.operations if op.order_id == "ORD-A"}
        overlapping = tuple(first_order.values()) + tuple(replace(op, order_id="ORD-B") for op in first_order.values())
        self.assert_violation(replace(plan, operations=overlapping), self.graph, "non_overlap")

    def test_z3_rejects_overheated_machine_without_relying_on_aps_state(self):
        plan = solve_schedule(self.graph, ["ORD-A"])
        resources = dict(self.graph.resources)
        resources["M1"] = replace(resources["M1"], metrics={"spindle_temp_c": 79})
        self.assert_violation(plan, replace(self.graph, resources=resources), "resource_available")

    def test_z3_rejects_missing_capabilities(self):
        plan = solve_schedule(self.graph, ["ORD-A"])
        cut, inspect = plan.operations
        self.assert_violation(replace(plan, operations=(replace(cut, resource_ids=("M2",)), inspect)),
                              self.graph, "resource_qualified")

    def test_z3_rejects_missed_deadline(self):
        plan = solve_schedule(self.graph, ["ORD-A"])
        order = replace(self.graph.orders["ORD-A"], due_minutes=25)
        self.assert_violation(plan, replace(self.graph, orders={order.order_id: order}), "deadline")

    def test_st_parameters_and_interlocks_are_proved(self):
        plan = solve_schedule(self.graph, ["ORD-A"])
        source, digest = generate_structured_text(plan, self.graph, "M1")
        self.assertIn("Op1_FeedRate : LREAL := 55.0;", source)
        self.assertIn("Op1_BatchSize : LINT := 1;", source)
        self.assertEqual(digest, sha256(source.encode("utf-8")).hexdigest())
        self.assertEqual(prove_st_interlocks(source), (True, None))
        cert = verify_plan(plan, self.graph, include_plc_codegen=True)
        self.assertTrue(cert.verified)
        self.assertTrue(cert.st_interlocks_proved)
        self.assertIn(source, cert.structured_text)

    def test_st_tampering_returns_concrete_counterexample(self):
        plan = solve_schedule(self.graph, ["ORD-A"])
        source, _ = generate_structured_text(plan, self.graph, "M1")
        tampered = source.replace(" AND SafetyInterlockOk", "")
        safe, witness = prove_st_interlocks(tampered)
        self.assertFalse(safe)
        self.assertTrue(witness["StartCycle"])
        self.assertFalse(witness["SafetyInterlockOk"])
        self.assertFalse(prove_st_interlocks(source.replace("StartCycle := FALSE;", "StartCycle := TRUE;"))[0])
        self.assertFalse(prove_st_interlocks(source.replace("END_PROGRAM", "StartCycle := TRUE;\nEND_PROGRAM"))[0])
        grouped = source.replace("MachineReady AND SafetyInterlockOk AND EmergencyStopN",
                                 "NOT (NOT MachineReady OR NOT SafetyInterlockOk OR NOT EmergencyStopN)")
        self.assertEqual(prove_st_interlocks(grouped), (True, None))
        undeclared = source.replace("AND EmergencyStopN THEN", "AND EmergencyStopN AND SpareInput THEN")
        self.assertFalse(prove_st_interlocks(undeclared)[0])
        with patch("iuos.engine.verifier.generate_structured_text", return_value=(tampered, "")):
            cert = verify_plan(plan, self.graph, include_plc_codegen=True)
        self.assertFalse(cert.verified)
        self.assertEqual(cert.smt_status, "ST_UNSAFE")
        self.assertFalse(cert.counterexample["SafetyInterlockOk"])
