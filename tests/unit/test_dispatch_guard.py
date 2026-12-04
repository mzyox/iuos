"""Prove that a prerequisite cannot race or be bypassed by a second dispatch path."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from time import time
from unittest import TestCase
from unittest.mock import patch

from iuos.domain import ApprovalStatus as A
from iuos.engine.saga import execute_saga
from tests.fakes.prerequisite_site import WMS, certificate, solved
from tests.unit import test_prerequisites as fixtures


class DispatchGuardTests(TestCase):
    build = fixtures.PrerequisitesTest.build
    prepare = fixtures.PrerequisitesTest.prepare
    stage = fixtures.PrerequisitesTest.stage

    def ordinary(self, order="O"):
        operation = replace(self.plan.operations[0], resource_ids=("different-cell",), order_id=order)
        plan = replace(self.plan, plan_id="ordinary-" + order, operations=(operation,), dispatch_executable=True,
                       pending_external_actions=(), assembly_rebindings=(), material_lot_allocations=())
        self.c.register_plan(plan)
        proof = self.c.register_cert(certificate(plan))
        return self.c.stage_dispatch(plan.plan_id, proof.cert_id)

    def test_pending_blocks_overlap_but_not_independent_order_or_expired_claim(self):
        first = self.build()
        with self.assertRaisesRegex(ValueError, "prerequisite"):
            self.ordinary()
        with self.assertRaisesRegex(ValueError, "prerequisite"):
            self.stage()
        other = self.ordinary("independent")
        self.assertEqual(other.status, A.PENDING)
        self.c._tickets[first.approval_id] = replace(first, expires_at_unix=int(time())-1)
        self.assertEqual(self.ordinary().status, A.PENDING)

    def test_older_ordinary_approval_stopped_while_first_decision_runs(self):
        prior = self.build()
        self.c.decide(prior.approval_id, False, "operator")
        old = self.ordinary()
        first = self.stage()
        entered, release = Event(), Event()
        commit = self.service.ports[WMS].commit

        def pause(request):
            entered.set()
            self.assertTrue(release.wait(5))
            return commit(request)

        with patch.object(self.service.ports[WMS], "commit", side_effect=pause), ThreadPoolExecutor(1) as pool:
            decision = pool.submit(self.c.decide, first.approval_id, True, "operator")
            try:
                self.assertTrue(entered.wait(5))
                result = self.c.decide(old.approval_id, True, "operator")
                self.assertEqual(result.status, A.ROLLED_BACK)
                self.assertIn("prerequisite", result.decision_note)
                leases = self.c.ring0.acquire_leases.call_args_list
                self.assertTrue(all("order:O" in args.args[1] for args in leases))
                self.assertIn("different-cell", leases[-1].args[1])
            finally:
                release.set()
            self.assertEqual(decision.result().status, A.COMMITTED)

    def test_cannot_open_a_during_older_dispatch_on_a_different_cell(self):
        first = self.build()
        self.c.decide(first.approval_id, False, "operator")
        old = self.ordinary()
        entered, release = Event(), Event()

        def checking(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            raise ValueError("stop before writes")

        self.c._check_dispatch.side_effect = checking
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.c.decide, old.approval_id, True, "operator")
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(ValueError, "dispatch"):
                    self.stage()
            finally:
                release.set()
            self.assertEqual(worker.result().status, A.ROLLED_BACK)
        self.assertEqual(self.stage().status, A.PENDING)

    def test_verified_certificate_alone_never_admits_pending_or_confirmed_claims(self):
        self.build()
        fresh, _ = solved(self.plan, self.site)
        for row in (self.plan, replace(self.plan, dispatch_executable=True),
                    replace(self.plan, dispatch_executable=True, pending_external_actions=()),
                    replace(self.plan, pending_external_actions=(), assembly_rebindings=()), fresh):
            with self.assertRaisesRegex(ValueError, "dispatch|prerequisite"):
                execute_saga("saga-unsafe", "unsafe", row, certificate(row), self.live, None, self.wal)
        with self.assertRaises(KeyError):
            self.wal.get_transaction("saga-unsafe")
        self.assertFalse(self.site.log)

    def test_linked_aps_write_does_not_authorize_mes_after_claim_drift(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from threading import RLock
        from types import SimpleNamespace

        from iuos.engine.approval import ApprovalCoordinator
        from iuos.engine.saga import SagaWalStore
        from tests.fakes.prerequisite_site import MES, ring
        from tests.integration.test_prereq_station import receiver

        for drift in (False, True):
            with self.subTest(drift=drift), TemporaryDirectory() as folder:
                site, fixture = receiver((MES, WMS))
                wal = SagaWalStore(Path(folder) / "wal.db")
                c = ApprovalCoordinator(fixture.adapters, ring(), wal, "plant")
                config = SimpleNamespace(plant_namespace="plant", max_spindle_temp_c=78)
                runtime = SimpleNamespace(config=config, operation_lock=RLock(), coordinator=c, wal_store=wal)
                plan, proof = fixture.source.attach(runtime)(None)
                c.register_plan(plan)
                c.register_cert(proof)
                first = c.stage_prerequisites(plan.plan_id, proof.cert_id, owner="foreman",
                                              retain_until_unix=int(time())+3600)
                result = c.decide(first.approval_id, True, "owner")
                self.assertEqual(result.status, A.COMMITTED, result.decision_note)
                second = c.stage_linked_dispatch(first.approval_id)
                schedule = fixture.adapters.schedule
                write = schedule.write_allocations

                def change_after_aps(*args, **kwargs):
                    reply = write(*args, **kwargs)
                    if drift:
                        site.revisions["unit:battery-01"] = "foreign"
                    return reply

                with patch.object(schedule, "write_allocations", side_effect=change_after_aps):
                    result = c.decide(second.approval_id, True, "owner")
                self.assertEqual(result.status, A.ROLLED_BACK if drift else A.COMMITTED, result.decision_note)
                self.assertEqual(bool(schedule.records), not drift)
                self.assertEqual(bool(fixture.adapters.execution.records), not drift)
