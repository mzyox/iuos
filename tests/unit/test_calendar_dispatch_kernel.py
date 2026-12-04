"""Verify signed unit operations, shift-second projections and calendar approval hooks."""

from dataclasses import replace
from datetime import datetime
from json import loads
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from iuos.adapters.shift_graph import shift_graph
from iuos.domain import CandidatePlan, ExecutionRecord, ProcessSpec
from tests.fakes.industrial import build_fake_bundle
from iuos.domain.plant_time import allocation_minutes
from iuos.engine.flow_dispatch import scheduled_flow_operations
from iuos.engine.approval import ApprovalCoordinator
from iuos.engine.saga import _change_records
from iuos.engine.solver import solve_flow_schedule
from iuos.engine.verifier import verify_flow_plan


class CalendarDispatchTests(TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        cls.scene = loads(source.read_text(encoding="utf-8"))
        cls.scene["vehicles"] = cls.scene["vehicles"][:8]
        cls.scene["orders"] = [{**order, "quantity": sum(v["order"] == order["id"] for v in cls.scene["vehicles"])}
                               for order in cls.scene["orders"][:2]]
        cls.raw = solve_flow_schedule(cls.scene, objective="makespan")
        ops = scheduled_flow_operations(cls.scene, cls.raw)
        cls.graph = shift_graph(cls.scene, build_fake_bundle())
        cls.plan = CandidatePlan("test", cls.graph.plant_namespace, ops, cls.graph.version_tokens, "makespan",
                                 makespan_min=(cls.raw["makespan_s"] + 59) // 60,
                                 wall_clock_bound=False, shift_start=cls.scene["shift_start"],
                                 plant_timezone=cls.scene["timezone"])

    def test_valid_shift_and_durable_unit_identity(self):
        cert, report = verify_flow_plan(self.plan, self.scene, self.graph, self.raw)
        self.assertTrue(report["ok"])
        self.assertEqual(cert.smt_status, "UNSAT", cert.counterexample)
        self.assertTrue(cert.verified)
        op = self.plan.operations[0]
        self.assertEqual(op.quantity, 1)
        self.assertTrue(op.operation_id.endswith("/" + op.unit_id))
        self.assertEqual(op.duration_s, (datetime.fromisoformat(op.ends_at) - datetime.fromisoformat(op.starts_at)).seconds)

    def test_tampered_signed_candidate_cannot_borrow_another_plan_report(self):
        op = self.plan.operations[0]
        for altered in (replace(op, quantity=2), replace(op, duration_s=op.duration_s+1),
                        replace(op, starts_at=op.ends_at), replace(op, resource_ids=("other",))):
            candidate = replace(self.plan, operations=(altered, *self.plan.operations[1:]))
            cert, report = verify_flow_plan(candidate, self.scene, self.graph, self.raw)
            self.assertFalse(cert.verified)
            self.assertEqual(cert.smt_status, "SAT")
            self.assertFalse(report["ok"])
        with self.assertRaisesRegex(ValueError, "PLC"):
            verify_flow_plan(self.plan, self.scene, self.graph, self.raw, include_plc_codegen=True)

    def test_signed_approval_summary_and_raw_goal_must_match(self):
        for candidate in [replace(self.plan, makespan_min=0), replace(self.plan, objective="changeover")]:
            cert, _ = verify_flow_plan(candidate, self.scene, self.graph, self.raw)
            self.assertFalse(cert.verified)

    def test_z3_reports_line_overlap_and_deadline_in_elapsed_seconds(self):
        first, second, *others = self.plan.operations
        self.assertEqual(first.resource_ids, second.resource_ids)
        collision = replace(second, starts_at=first.starts_at, ends_at=first.ends_at)
        plan = replace(self.plan, operations=(first, collision, *others))
        cert, _ = verify_flow_plan(plan, self.scene, self.graph, self.raw)
        failures = {item["invariant"] for item in cert.counterexample["violations"]}
        self.assertIn("non_overlap", failures)
        scene = {**self.scene, "orders": [{**row, "due_s": 1} for row in self.scene["orders"]]}
        cert, _ = verify_flow_plan(self.plan, scene, self.graph, self.raw)
        self.assertIn("deadline", {item["invariant"] for item in cert.counterexample["violations"]})

    def test_actual_execution_locks_equipment_and_window_and_preserves_as_built_version(self):
        op = min(self.plan.operations, key=lambda row: row.starts_at)
        plan = replace(self.plan, as_of=op.starts_at)
        raw = {**self.raw, "as_of": op.starts_at}
        old = ExecutionRecord("active", op.order_id, op.operation_id, "running", resource_id=op.resource_ids[0],
                              process_version="as-built", starts_at=op.starts_at, ends_at=op.ends_at, unit_id=op.unit_id,
                              actual_starts_at=op.starts_at)
        process = ProcessSpec("shift", "latest", ())
        graph = replace(self.graph, processes={"shift": process}, executions={old.execution_id: old})
        cert, _ = verify_flow_plan(plan, self.scene, graph, raw)
        self.assertTrue(cert.verified, cert.counterexample)
        _, records = _change_records(plan, graph, track_execution_window=True)
        self.assertIn(old, records)
        forged, _ = verify_flow_plan(plan, self.scene, graph, self.raw)
        self.assertFalse(forged.verified)
        for state, count in (("running", 0), ("completed", 1), ("scheduled", 1)):
            for change in ({"resource_id": "different"}, {"starts_at": op.ends_at}, {"ends_at": ""}):
                actual = replace(old, state=state, completed_quantity=count, **change)
                altered_graph = replace(graph, executions={old.execution_id: actual})
                cert, _ = verify_flow_plan(plan, self.scene, altered_graph, raw)
                self.assertFalse(cert.verified, (state, count, change))
                self.assertIn("execution_progress", {item["invariant"] for item in cert.counterexample["violations"]})

    def test_allocation_minutes_floor_duration_across_minute_boundary(self):
        start = datetime.fromisoformat("2020-11-01T01:59:40-04:00")
        end = datetime.fromisoformat("2020-11-01T01:02:05-05:00")
        self.assertEqual(allocation_minutes(start, end, "00:00", "America/New_York"), (119, 121))

    def test_calendar_ticket_shows_plant_time_and_blocks_drift_before_token_consumption(self):
        versions = {f"{role}:{row['id']}": "v1" for role in ("schedule", "execution") for row in self.scene["orders"]}
        graph = replace(self.graph, version_tokens=versions)
        plan = replace(self.plan, version_tokens=versions)
        source = dict(self.scene)
        def verify(candidate, live_graph, plc):
            return verify_flow_plan(candidate, source, live_graph, self.raw, include_plc_codegen=plc)[0]
        ring = Mock()
        sync = Mock(return_value=graph)
        coordinator = ApprovalCoordinator(Mock(), ring, Mock(), graph.plant_namespace, sync_graph=sync, verify_live=verify)
        coordinator.register_plan(plan)
        cert = coordinator.register_cert(verify(plan, graph, False))
        with patch("iuos.engine.approval.time", return_value=1_900_000_000):
            ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, ttl_seconds=23)
            self.assertEqual(ticket.plant_timezone, self.scene["timezone"])
            self.assertEqual(ticket.expires_at_unix, 1_900_000_023)
            source["name"] = "new version"
            result = coordinator.decide(ticket.approval_id, True, "operator")
        self.assertEqual(result.status.value, "rolled_back")
        self.assertEqual(sync.call_count, 2)
        ring.verify_and_consume_token.assert_not_called()
        coordinator.adapters.schedule.write_allocations.assert_not_called()
