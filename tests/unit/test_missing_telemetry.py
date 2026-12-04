from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from iuos.adapters import FuxaScadaAdapter
from iuos.domain import ApprovalStatus, OperationalState, Resource6RNode, ResourceDimension
from iuos.engine import ApprovalCoordinator, SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.ring0 import RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.unit.test_adapters import MemoryHttp, ORIGIN


class MissingTelemetryTests(unittest.TestCase):
    def test_required_tag_without_a_value_is_an_incomplete_sample(self):
        now = datetime.now(UTC).isoformat()
        project = {"devices": {"cell": {"tags": {"s": {"name": "M1 state"}, "t": {"name": "M1 temp"}}}}}
        values = [{"id": "s", "value": 1, "timestamp": now}, {"id": "t", "value": None, "timestamp": now}]
        telemetry = FuxaScadaAdapter(ORIGIN, transport=MemoryHttp({
            ("GET", "/api/project"): project, ("GET", "/api/getTagValue"): values,
        }))
        graph = sync_semantic_graph("plant", replace(build_fake_bundle(), telemetry=telemetry))
        self.assertFalse(graph.resources["M1"].is_available())

    def test_equipment_requires_a_reading_but_human_resources_do_not(self):
        adapters = build_fake_bundle(telemetry=[])
        operator = Resource6RNode("H1", ResourceDimension.HUMAN, "operator")
        adapters.schedule.resources["H1"] = operator
        graph = sync_semantic_graph("plant", adapters)
        self.assertEqual(graph.resources["M1"].state, OperationalState.DEGRADED)
        self.assertTrue(graph.resources["H1"].is_available())

    def test_loss_of_equipment_reading_invalidates_an_existing_plan(self):
        graph = replace(sync_semantic_graph("plant", build_fake_bundle()), synced_at="2026-12-01T08:00:00+00:00")
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertTrue(verify_plan(plan, graph).verified)
        missing = replace(graph, telemetry=tuple(s for s in graph.telemetry if s.resource_id != "M1"))
        self.assertFalse(solve_schedule(missing, ["ORD-A"]).feasible)
        certificate = verify_plan(plan, missing)
        self.assertFalse(certificate.verified)
        self.assertEqual(certificate.counterexample["invariant"], "resource_available")

    def test_approval_does_not_write_after_equipment_disappears_from_scada(self):
        adapters = build_fake_bundle()
        with TemporaryDirectory() as temp, RustRing0Bridge() as ring, snapshots_at_shift_start():
            coordinator = ApprovalCoordinator(adapters, ring, SagaWalStore(Path(temp) / "saga.sqlite3"), "plant")
            graph = sync_semantic_graph("plant", adapters)
            plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
            cert = coordinator.register_cert(verify_plan(plan, graph))
            ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
            del adapters.telemetry.samples["M1"]
            outcome = coordinator.decide(ticket.approval_id, True, "operator")
            self.assertEqual(outcome.status, ApprovalStatus.ROLLED_BACK)
            self.assertIn("resource_available", outcome.decision_note)
            self.assertFalse(any(event.endswith(".write") for event in adapters.schedule.events))
