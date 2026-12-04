"""Timing changes can be recorded under a plan ID while preserving certificate and approval binding."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.domain.plan_identity import candidate_id, plan_digest
from iuos.engine import ApprovalCoordinator, SagaWalStore, plan_schedule, sync_semantic_graph, verify_plan
from iuos.engine._freeze_window import replay_context
from iuos.ring0 import RustRing0Bridge
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut, stamp
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.helpers.plan_digest_cases import check_deterministic_digests


class PlanDigestTests(TestCase):
    def test_legacy_objective_identity_across_independently_timed_solves(self):
        check_deterministic_digests(self)

    def test_only_schedule_claims_survive_the_search_metadata_projection(self):
        plan = plan_schedule(checked_graph(cut(FLOW, 1)), approval_lead_seconds=0)
        row = dict(stage_name="efficiency", status="FEASIBLE", objective_value=100)

        def timed(bound, millis, workers):
            gap = 100 - bound
            stages = (dict(row, best_bound=bound, gap_pct=gap, wall_time_ms=millis, worker_count=workers),)
            quality = dict(optimality_gap_pct=gap, workers=workers)
            raw = dict(plan.flow_result, solver_seconds=millis / 1000, num_search_workers=workers,
                       objective_bound=bound, solver_quality=quality, lexicographic_stages=stages)
            return replace(plan, solver_seconds=millis / 1000, flow_result=raw,
                           solver_quality=quality, lexicographic_stages=stages)

        a, b = timed(75, 120, 1), timed(90, 1870, 8)
        for address in (candidate_id, plan_digest):
            self.assertEqual(address(a), address(b))
            changed = replace(a, lexicographic_stages=({**a.lexicographic_stages[0], "objective_value": 101},))
            self.assertNotEqual(address(a), address(changed))
            self.assertNotEqual(address(a), address(replace(a, stability_metrics={"start_time_shift_l1_s": 1})))
            business_key = replace(a, flow_result=dict(a.flow_result, tardiness_s={"wall_time_ms": 5}))
            self.assertNotEqual(address(a), address(business_key))

    def test_freeze_replays_the_bound_planning_cut_after_a_later_poll(self):
        view = cut(JOB, 1)
        graph = checked_graph(view)
        graph = replace(graph, synced_at=stamp(view, 0), planning=replace(graph.planning, wall_clock_bound=True))
        baseline = plan_schedule(graph, approval_lead_seconds=0)
        frozen = plan_schedule(graph, approval_lead_seconds=0, baseline_plan=baseline, freeze_horizon_s=1)
        later = replace(graph, synced_at=stamp(view, 90))
        relabeled = replace(frozen, created_at=stamp(view, 180))
        self.assertEqual(candidate_id(relabeled), frozen.plan_id)
        ctx = replay_context(relabeled, later, baseline)
        self.assertEqual(ctx.earliest, 0)
        self.assertEqual(len(ctx.anchors), 1)
        self.assertNotEqual(candidate_id(replace(frozen, planning_cut_at=later.synced_at)), frozen.plan_id)

    def test_ticket_and_saga_accept_new_timing_for_the_same_certified_changes(self):
        self.enterContext(snapshots_at_shift_start())
        ports = build_fake_bundle()
        ring = self.enterContext(RustRing0Bridge())
        temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parents[2] / ".tmp")))
        coordinator = ApprovalCoordinator(ports, ring, SagaWalStore(temp / "test.sqlite3"), "plant")
        graph = sync_semantic_graph("plant", ports)
        plan = coordinator.register_plan(plan_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
        self.assertTrue(cert.verified, cert.violations)
        timed = replace(plan, solver_seconds=1.87, created_at="2001-01-01T00:00:00+00:00")
        coordinator.register_plan(timed)
        with self.assertRaisesRegex(ValueError, "already registered"):
            coordinator.register_plan(replace(timed, makespan_s=timed.makespan_s + 1))
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertEqual(ticket.change_digest, cert.change_digest)
        self.assertEqual(coordinator.decide(ticket.approval_id, True, "operator").status, "committed")
