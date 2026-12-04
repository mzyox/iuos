"""Two approvals with hardware-independent Ring-0 doubles and a real SQLite Saga WAL."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from iuos.domain import ApprovalStatus, canonical_json
from iuos.engine.approval import ApprovalCoordinator
from iuos.engine.saga import SagaWalStore
from iuos.engine._prereq_actions import prepare_actions
from iuos.engine._prerequisites import Prerequisites, guard_dispatch, linked_resources, retention_alerts
from tests.fakes.prerequisite_site import MES, WMS, Site, capture, capabilities, plans, ring, solved


class PrerequisitesTest(TestCase):
    def build(self, kinds=(WMS, MES)):
        self.site = Site()
        self.plan, self.cert = plans(self.site, kinds)
        self.wire, self.assembly, self.inventory = capture(self.site, self.plan)
        directory = self.enterContext(TemporaryDirectory())
        self.wal = SagaWalStore(Path(directory) / "wal.db")
        self.live = SimpleNamespace(plant_namespace="plant", consistency="revision_checked",
                                    version_tokens=dict(self.site.revisions), snapshot_id="cut-a")
        self.c = ApprovalCoordinator(None, ring(), self.wal, "plant", sync_graph=lambda *_: self.live,
                                     verify_live=lambda *_: self.cert)
        self.c._check_dispatch = Mock(return_value=self.live)
        self.c.register_plan(self.plan)
        self.c.register_cert(self.cert)
        self.service = Prerequisites(self.prepare, lambda _: solved(self.plan, self.site), self.site.ports(),
                                     capabilities=capabilities)
        self.c.prerequisites = self.service
        return self.stage()

    def prepare(self, plan, cert):
        return prepare_actions(plan, self.wire, inventory=self.inventory, assembly=self.assembly, capabilities=capabilities())

    def stage(self):
        return self.service.stage(self.c, self.plan.plan_id, self.cert.cert_id, "prepare", 60,
                                  owner="planner", retain_until_unix=int(time())+600)

    def approve(self, ticket):
        return self.service.approve(self.c, ticket, "owner", "ok", None)

    def test_two_ticket_order_redaction_and_hard_link(self):
        first = self.build()
        self.assertFalse(self.site.log)
        committed = self.approve(first)
        self.assertEqual(committed.status, ApprovalStatus.COMMITTED)
        self.assertEqual(self.site.log, [("commit", WMS), ("commit", MES)])
        self.assertNotIn("site-private", canonical_json(committed))
        second = self.service.stage_dispatch(self.c, first.approval_id, "dispatch", 60)
        plan, cert = solved(self.plan, self.site)
        self.assertNotEqual(second.change_digest, cert.change_digest)
        self.assertIn("assembly:visit/left", linked_resources(self.c, second))
        self.service.check_link(self.c, second, plan, cert)
        with self.assertRaises(ValueError):
            guard_dispatch(self.c, replace(plan, plan_id="copy"))
        self.site.revisions["unit:new"] = "foreign"
        with self.assertRaises(ValueError):
            self.service.check_link(self.c, second, plan, cert)

    def test_each_target_alone_and_no_source_changes(self):
        for target in (WMS, MES):
            with self.subTest(target=target):
                self.assertEqual(self.approve(self.build((target,))).status, ApprovalStatus.COMMITTED)
                self.assertEqual(self.site.log, [("commit", target)])

    def test_lost_reply_queried_or_quarantined(self):
        first = self.build()
        self.site.lost.add(("commit", WMS))
        self.assertEqual(self.approve(first).status, ApprovalStatus.COMMITTED)
        first = self.build()
        self.site.lost.add(("commit", WMS))
        self.service.ports[WMS].lookup = lambda _: None
        ticket = self.approve(first)
        self.assertEqual(ticket.status, ApprovalStatus.RECOVERY_REQUIRED)
        self.assertEqual(len(self.wal.scan_inflight()[0]["unknown_steps"]), 1)
        self.assertEqual(self.site.log, [("commit", WMS)])

    def test_mismatch_rolls_back_in_reverse_and_handles_lost_undo(self):
        request = self.build()
        self.site.denied.add(MES)
        self.site.lost.add(("compensate", WMS))
        ticket = self.approve(request)
        self.assertEqual(ticket.status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.site.log, [("commit", WMS), ("commit", MES), ("compensate", WMS)])
        self.assertNotIn("diagnostics", canonical_json(ticket))

    def test_expired_or_unchanged_replan_cannot_dispatch(self):
        committed = self.approve(self.build())
        self.service.replan = lambda _: (self.plan, self.cert)
        with self.assertRaises(ValueError):
            self.service.stage_dispatch(self.c, committed.approval_id, "no", 60)
        self.assertEqual(len(self.c.list_tickets()), 1)

    def test_before_image_and_mapping_must_remain_bound(self):
        ticket = self.build()
        self.inventory[("O", "visit", "D", "S")]["material_row_id"] = "changed"
        self.assertEqual(self.approve(ticket).status, ApprovalStatus.ROLLED_BACK)
        self.assertFalse(self.site.log)
        self.inventory.clear()
        with self.assertRaises(ValueError):
            self.stage()

    def test_no_quantity_coercion_unknown_parent_or_future_delivery(self):
        self.build()
        self.wire["materials"]["supplies"][0]["available_s"] = 120
        with self.assertRaises(ValueError):
            self.stage()
        self.wire["materials"]["supplies"][0]["available_s"] = 0
        self.assembly["children"]["new"]["parent_unit_id"] = "elsewhere"
        with self.assertRaises(ValueError):
            self.stage()

    def test_separate_approval_can_reconcile_lost_commit_without_repeating_it(self):
        ticket = self.build((WMS,))
        self.site.lost.add(("commit", WMS))
        self.service.ports[WMS].lookup = lambda _: None
        failed = self.c.decide(ticket.approval_id, True, "operator")
        transaction = self.wal.get_transaction(failed.tx_id)
        with self.assertRaises(ValueError):
            self.service.review_recovery(self.c, transaction)
        self.service.ports[WMS].lookup = self.site.events.get
        public = self.service.review_recovery(self.c, transaction)
        self.assertNotIn("site-private", canonical_json(public))
        recovery = self.c.stage_recovery(failed.tx_id)
        restored = self.c.decide(recovery.approval_id, True, "operator")
        self.assertEqual(restored.status.value, "rolled_back")
        guard_dispatch(self.c, self.plan)
        self.assertFalse(self.wal.scan_inflight())
        self.assertEqual(self.site.log, [("commit", WMS), ("compensate", WMS)])

    def test_unavailable_undo_is_reconciled_but_never_repeated(self):
        ticket = self.build()
        self.site.denied.add(MES)
        self.site.lost.add(("compensate", WMS))
        self.service.ports[WMS].lookup = lambda key: next((e for k, e in self.site.events.items()
                                                          if k == key and e["action"] == "commit"), None)
        failed = self.c.decide(ticket.approval_id, True, "operator")
        self.assertEqual(failed.status, ApprovalStatus.RECOVERY_REQUIRED)
        self.service.ports[WMS].lookup = self.site.events.get
        tx = self.wal.get_transaction(failed.tx_id)
        self.assertEqual(self.service.recover(self.c, tx, "approved-recovery").status.value, "rolled_back")
        self.assertEqual(self.site.log.count(("compensate", WMS)), 1)

    def test_real_coordinator_intercepts_normal_dispatch_and_links_from_history(self):
        first = self.build((MES,))
        result = self.c.decide(first.approval_id, True, "operator")
        self.assertEqual(result.status, ApprovalStatus.COMMITTED)
        linked = self.c.stage_linked_dispatch(first.approval_id)
        with self.assertRaises(ValueError):
            self.c.stage_dispatch(linked.plan_id, linked.cert_id)
        self.assertEqual(self.c.decide(linked.approval_id, False, "operator").status, ApprovalStatus.REJECTED)
        alert, = retention_alerts(self.c, now=int(time())+1200)
        self.assertTrue(alert["deadline_elapsed"])
        self.assertEqual(alert["owner"], "planner")
        with self.assertRaises(ValueError):
            self.c.stage_dispatch(linked.plan_id, linked.cert_id)
        self.assertEqual(self.site.log, [("commit", MES)])

    def test_unrelated_version_change_and_silent_source_replacement_refused(self):
        approved = self.approve(self.build((WMS,)))
        self.site.revisions["execution:O"] = "new"
        with self.assertRaises(ValueError):
            self.c.stage_linked_dispatch(approved.approval_id)
        self.assertTrue(retention_alerts(self.c))

    def test_live_capability_no_longer_available_cannot_open_dispatch(self):
        approved = self.approve(self.build())
        self.service.capabilities = lambda: replace(capabilities(), targets={})
        with self.assertRaises(ValueError):
            self.c.stage_linked_dispatch(approved.approval_id)
