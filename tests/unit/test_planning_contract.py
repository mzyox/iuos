"""Second industry pilot, independent certificates, coverage and approval previews."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.domain import (
    ExecutionRecord, InterStageBuffer, MaterialDemand, MaterialSupply, OperationalState,
    OperationSpec, PlanningSpec, ProcessSpec, Resource6RNode, ResourceDimension,
    SemanticGraph, TelemetrySample, TimePhasedMaterials, WorkOrder,
)
from iuos.engine import ApprovalCoordinator, CoverageError, SagaWalStore, plan_schedule, verify_plan
from iuos.ring0 import RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle

ROOT = Path(__file__).resolve().parents[2]


def pilot():
    data = json.loads((ROOT / "deploy/scenarios/electronics_pilot.json").read_text(encoding="utf-8"))
    orders = {key: WorkOrder(key, "PCB", 1, "route", "", due_s=data["due_s"]) for key in data["orders"]}
    tasks = tuple(OperationSpec(**op, required_capabilities={op["operation_id"]}) for op in data["operations"])
    lines = {key: Resource6RNode(key, ResourceDimension.EQUIPMENT, "machine", {skill})
             for key, skill in data["resources"].items()}
    telemetry = tuple(TelemetrySample(key, data["shift_started_at"], OperationalState.IDLE) for key in lines)
    inventory = TimePhasedMaterials(tuple(MaterialDemand(key, **data["material"]) for key in orders),
                                    tuple(MaterialSupply(**row) for row in data["supplies"]))
    spec = PlanningSpec(data["shift_started_at"], data["plant_timezone"], data["horizon_s"],
                        (InterStageBuffer(**data["buffer"]),), inventory)
    return SemanticGraph(data["plant_namespace"], lines, orders=orders, telemetry=telemetry, planning=spec,
                         processes={"route": ProcessSpec("route", "v1", tasks)})


def simple(due=60):
    graph = pilot()
    task = OperationSpec("cure", "A", duration_s=75, required_capabilities={"cure"})
    order = WorkOrder("J", "part", 1, "route", "", due_s=due, tardiness_weight=2)
    return replace(graph, orders={"J": order}, processes={"route": ProcessSpec("route", "v1", (task,))},
                   version_tokens={"execution:J": "1", "schedule:J": "1"},
                   planning=replace(graph.planning, inter_stage_buffers=(), time_phased_materials=TimePhasedMaterials()))


def at(graph, seconds):
    return (datetime.fromisoformat(graph.planning.shift_started_at) + timedelta(seconds=seconds)).isoformat()


class PlanningContract(TestCase):
    def checked(self, graph, **kw):
        plan = plan_schedule(graph, objective="makespan", approval_lead_seconds=0, max_solve_seconds=3, **kw)
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        self.assertLess(plan.solver_seconds, 3)
        cert = verify_plan(plan, graph)
        self.assertEqual((cert.verified, cert.smt_status), (True, "UNSAT"), cert.violations)
        self.assertEqual(plan.covered_constraints, cert.covered_constraints)
        self.assertEqual(cert.strategy_id, "discrete_job_shop")
        return plan

    def test_parallel_capability_cooldown_buffer_delivery_and_rolling(self):
        graph = pilot()
        plan = self.checked(graph)
        self.assertTrue({"min_lag", "finite_buffer", "time_phased_material"} <= set(plan.covered_constraints))
        self.assertEqual(plan.makespan_s, 3930)
        rack = []
        for order in graph.orders:
            tasks = {op.operation_id: op for op in plan.operations if op.order_id == order}
            self.assertIn(tasks["coat"].resource_ids[0], ("C1", "C2"))
            rack.append((tasks["coat"].end_s, tasks["cure"].start_s))
        rack.sort()
        self.assertTrue(all(end - start >= 1200 for start, end in rack))
        self.assertTrue(all(a[1] <= b[0] for a, b in zip(rack, rack[1:])))
        self.assertGreaterEqual(rack[1][1], 2600)
        cutoff = rack[0][1] + 1
        records = {}
        for i, op in enumerate(plan.operations):
            done = op.end_s <= cutoff
            began = op.start_s <= cutoff
            state = "completed" if done else "running" if began else "scheduled"
            records[str(i)] = ExecutionRecord(str(i), op.order_id, op.operation_id, state, int(done),
                                              op.resource_ids[0], "v1", op.starts_at, op.ends_at,
                                              actual_starts_at=op.starts_at if began else "",
                                              actual_ends_at=op.ends_at if done else "")
        self.assertEqual({r.state for r in records.values()}, {"completed", "running", "scheduled"})
        stock = graph.planning.time_phased_materials
        a, b = stock.supplies
        stock = replace(stock, supplies=(a, replace(b, available_s=2800)))
        live = replace(graph, executions=records, planning=replace(graph.planning, time_phased_materials=stock))
        revised = self.checked(live, as_of=at(graph, cutoff))
        self.assertEqual(max(op.end_s for op in revised.operations), 4130)
        original = {(op.order_id, op.operation_id): op for op in plan.operations}
        for op in revised.operations:
            old = original[op.order_id, op.operation_id]
            if old.start_s <= cutoff:
                self.assertEqual((op.start_s, op.end_s, op.resource_ids), (old.start_s, old.end_s, old.resource_ids))
            else:
                self.assertGreaterEqual(op.start_s, cutoff)

    def test_unsupported_constraints_stop_before_model_creation(self):
        graph = pilot()
        with patch("iuos.engine.solver.cp_model.CpModel", side_effect=AssertionError("unexpected modeling")):
            with self.assertRaises(CoverageError) as failure:
                plan_schedule(graph, strategy="flow_sequence")
            self.assertIn("operation_dag", failure.exception.unsupported)
            unknown = replace(graph, constraints=({"kind": "max_wait_s", "object_id": "rack"},))
            with self.assertRaises(CoverageError) as failure:
                plan_schedule(unknown)
            self.assertEqual(failure.exception.unsupported, {"max_wait_s": ["rack"]})

    def test_conflict_and_exact_threshold_from_cp_probes(self):
        plan = plan_schedule(simple(), diagnose_thresholds=True)
        self.assertEqual(plan.status, "INFEASIBLE")
        core = plan.infeasibility_explanation["sufficient_conflict_set"]
        self.assertIn(("hard_deadline", "J"), [(x["constraint"], x["object_id"]) for x in core])
        result, = plan.critical_thresholds
        self.assertEqual(result["earliest_feasible_due_s"], 75)
        self.assertGreater(result["probes"], 1)
        self.assertEqual(plan_schedule(simple(74)).status, "INFEASIBLE")
        self.assertTrue(plan_schedule(simple(75)).feasible)

    def test_soft_due_and_outage_bound_to_ring0_review(self):
        graph = simple()
        outage = dict(resource_id="O1", starts_at=at(graph, 0), ends_at=at(graph, 13), reason="calibration")
        plan = self.checked(graph, ad_hoc_unavailable_windows=[outage], allow_tardiness=True)
        self.assertEqual((plan.operations[0].start_s, plan.tardiness_s, plan.total_tardiness_s), (13, {"J": 28}, 56))
        self.assertFalse(verify_plan(replace(plan, tardiness_s={"J": 27}), graph).verified)
        longer = {**outage, "ends_at": at(graph, 14)}
        self.assertFalse(verify_plan(replace(plan, ad_hoc_unavailable_windows=[longer]), graph).verified)
        ring = self.enterContext(RustRing0Bridge())
        temp = self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp"))
        coord = ApprovalCoordinator(build_fake_bundle(), ring, SagaWalStore(Path(temp) / "wal.sqlite3"),
                                    graph.plant_namespace, sync_graph=lambda *_: graph)
        coord.register_plan(plan)
        cert = coord.register_cert(verify_plan(plan, graph))
        ticket = coord.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertEqual(ticket.ad_hoc_unavailable_windows, (outage,))
        self.assertEqual((ticket.allow_tardiness, ticket.tardiness_s, ticket.total_tardiness_s), (True, {"J": 28}, 56))
        self.assertTrue(ring.verify_audit_chain())
