"""Two workstation decisions with the discrete solver, verifier, WAL and isolated control port."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.app.prerequisite_station import WorkstationSource
from iuos.engine import ApprovalCoordinator, SagaWalStore, plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW
from tests.fakes.industrial import build_fake_bundle
from tests.fakes.machine_fixture import machine_spec
from tests.fakes.prerequisite_site import Site, WMS, capabilities, ring
from tests.helpers.warehouse_cases import warehouse_view
from tests.unit.test_prereq_projection import stock


class PrerequisitePLC(TestCase):
    def setUp(self):
        w, mapping = stock()
        w.update(protocol_version="1.1", schema_version="1.1", consistency="revision_checked", plant_namespace="plant")
        w["plant"]["plant_namespace"] = "plant"
        w["control"][0]["project_resources"] = ["machine-finish"]
        w["revisions"].update({"schedule:ORD-1": "0", "execution:ORD-1": "0"})
        self.wire, self.site = w, Site()
        self.site.revisions = dict(w["revisions"])
        graph = graph_from_cut(w, 78, 300)
        self.plan = plan_schedule(graph, approval_lead_seconds=0)
        self.cert = verify_plan(self.plan, graph, include_plc_codegen=True)
        self.assertTrue(self.cert.verified and self.cert.structured_text)
        self.adapters = build_fake_bundle(control=graph.control.values())
        wal = SagaWalStore(Path(self.enterContext(TemporaryDirectory())) / "wal.db")
        self.c = ApprovalCoordinator(self.adapters, ring(), wal, "plant")
        self.runtime = SimpleNamespace(coordinator=self.c, wal_store=wal, operation_lock=RLock(),
                                       config=SimpleNamespace(plant_namespace="plant", max_spindle_temp_c=78))
        source = WorkstationSource(lambda: (w, mapping), self.site.ports(), capabilities,
                                   stale_seconds=300, approval_lead_seconds=0)
        self.replan = source.attach(self.runtime)

    def stage(self, cert):
        self.c.register_plan(self.plan)
        self.c.register_cert(cert)
        return self.c.stage_prerequisites(self.plan.plan_id, cert.cert_id, owner="operator",
                                          retain_until_unix=int(time()) + 1800)

    def prepare(self):
        first = self.stage(self.cert)
        self.assertFalse(first.operations or first.structured_text or first.standby_resources)
        result = self.c.decide(first.approval_id, True, "owner")
        self.assertEqual(result.status.value, "committed", result.decision_note)
        self.assertEqual(self.site.log, [("commit", WMS)])
        self.assertFalse(self.adapters.control.programs or self.adapters.schedule.records or self.adapters.execution.records)
        event, = self.site.events.values()
        self.wire.update(snapshot_id="after", revisions=dict(self.site.revisions),
                         inventory_reservations=[dict(revision="i+", reservation_id="sre-1", remaining_quantity=1,
                                                      value=event["value"])])
        self.c._plans.clear()
        self.c._certs.clear()
        return first.approval_id

    def test_replan_regenerates_program_from_fresh_cut_before_second_decision(self):
        aid = self.prepare()
        with patch("iuos.app.prerequisite_station.verify_plan", wraps=verify_plan) as verify:
            second = self.c.stage_linked_dispatch(aid)
        verify.assert_called_once()
        plan, graph = verify.call_args.args
        self.assertTrue(verify.call_args.kwargs["include_plc_codegen"])
        self.assertEqual(graph.snapshot_id, "after")
        self.assertEqual(plan.plan_id, second.plan_id)
        self.assertNotEqual(second.cert_id, self.cert.cert_id)
        self.assertTrue(second.structured_text)
        self.assertFalse(self.adapters.control.programs)
        result = self.c.decide(second.approval_id, True, "owner")
        self.assertEqual(result.status.value, "committed", result.decision_note)
        self.assertEqual(self.adapters.control.programs, {"machine-finish": second.structured_text})
        self.assertEqual([r.adapter for r in result.receipts], ["schedule", "execution", "control"])

    def test_tampered_source_is_rejected_before_preparation(self):
        with self.assertRaises(ValueError):
            self.stage(replace(self.cert, structured_text=self.cert.structured_text + " "))
        self.assertFalse(self.site.log)

    def test_flow_with_reservation_still_refuses_plc(self):
        flow = warehouse_view(FLOW, [(1, ("W",))], [("S", "W", 1, 0, {})])
        flow.update(protocol_version="1.1", schema_version="1.1", consistency="revision_checked", plant_namespace="plant")
        flow["plant"]["plant_namespace"] = "plant"
        flow["materials"]["requirements"][0]["requires_warehouse_lock"] = True
        self.wire.update(flow)
        self.assertTrue(self.replan(None)[0].pending_external_actions)
        with self.assertRaisesRegex(ValueError, "PLC"):
            self.replan(None, include_plc_codegen=True)
        self.assertFalse(self.site.log or self.c.list_tickets())

    def test_rejecting_second_decision_does_not_touch_control_or_release_claim(self):
        second = self.c.stage_linked_dispatch(self.prepare())
        result = self.c.decide(second.approval_id, False, "operator")
        self.assertEqual(result.status.value, "rejected")
        self.assertEqual(self.site.log, [("commit", WMS)])
        self.assertFalse(self.adapters.control.programs or self.adapters.schedule.records or self.adapters.execution.records)

    def test_new_link_requires_confirmed_recovery_of_failed_dispatch(self):
        aid = self.prepare()
        second = self.c.stage_linked_dispatch(aid)
        self.adapters.control.mismatch_readback = True
        self.adapters.execution.fail_compensation = True
        failed = self.c.decide(second.approval_id, True, "operator")
        self.assertEqual(failed.status.value, "recovery_required")
        with self.assertRaises(ValueError):
            self.c.stage_linked_dispatch(aid)
        review = self.c.stage_recovery(failed.tx_id)
        with self.assertRaises(ValueError):
            self.c.stage_linked_dispatch(aid)
        self.adapters.execution.fail_compensation = False
        self.adapters.control.mismatch_readback = False
        restored = self.c.decide(review.approval_id, True, "recovery-operator")
        self.assertEqual(restored.status.value, "rolled_back", restored.decision_note)
        self.assertFalse(self.c.wal_store.scan_inflight())
        self.wire["snapshot_id"] = "after-recovery"
        with patch.dict(self.wire["revisions"], {"execution:ORD-1": "changed"}):
            with self.assertRaisesRegex(ValueError, "Unrelated source revisions"):
                self.c.stage_linked_dispatch(aid)
        fresh = self.c.stage_linked_dispatch(aid)
        self.assertNotEqual(fresh.approval_id, second.approval_id)
        self.assertNotEqual(fresh.cert_id, second.cert_id)
        self.assertEqual(fresh.snapshot_id, self.wire["snapshot_id"])
        with self.assertRaises(ValueError):
            self.c.decide(second.approval_id, True, "operator")
        self.assertEqual(fresh.status.value, "pending")
        self.assertEqual(self.site.log, [("commit", WMS)])

    def test_unversioned_member_is_rejected_before_preparation(self):
        self.wire["control"][0]["project_resources"].append("unobserved")
        with self.assertRaises(ValueError):
            self.stage(self.cert)
        self.assertFalse(self.site.log)

    def test_observed_control_version_must_still_match_at_decision(self):
        second = self.c.stage_linked_dispatch(self.prepare())
        self.wire["control"][0]["program_version"] = "foreign"
        result = self.c.decide(second.approval_id, True, "owner")
        self.assertEqual(result.status.value, "rolled_back", result.decision_note)
        self.assertFalse(self.adapters.control.programs or self.adapters.schedule.records)

    def test_machine_proof_cannot_be_downgraded_after_preparation(self):
        def build(source, resources, expected):
            self.assertEqual((resources, expected), (("machine-finish",), "prior"))
            return dict(compiler="STruC++", version="0.7.0", scan_ms=20, package_sha256="a"*64,
                        st_sha256=sha256(source.encode()).hexdigest(), toolchain_sha256="b"*64, config_sha256="c"*64)
        self.c.machine_profile = profile = ([machine_spec("machine-finish")], build)
        self.plan, self.cert = self.replan(None, include_plc_codegen=True)
        aid = self.prepare()
        self.c.machine_profile = None
        with self.assertRaises(ValueError):
            self.c.stage_linked_dispatch(aid)
        self.c.machine_profile = profile
        second = self.c.stage_linked_dispatch(aid)
        self.assertEqual(self.c._certs[second.cert_id].st_proof_model["build"]["package_sha256"], "a"*64)
        self.assertFalse(self.adapters.control.programs)

    def test_downgrade_or_version_drift_cannot_dispatch(self):
        aid = self.prepare()
        self.c.prerequisites.replan = lambda first: self.replan(None)
        with self.assertRaises(ValueError):
            self.c.stage_linked_dispatch(aid)
        self.c.prerequisites.replan = self.replan
        second = self.c.stage_linked_dispatch(aid)
        self.wire["revisions"]["control:machine-finish"] = "changed"
        self.assertEqual(self.c.decide(second.approval_id, True, "owner").status.value, "rolled_back")
        self.assertFalse(self.adapters.control.programs or self.adapters.schedule.records)

    def test_dispatch_selects_only_the_exact_order_partition(self):
        from iuos.engine._prerequisites import retention_alerts
        aid = self.prepare()
        own, = retention_alerts(self.c)
        unrelated = dict(own, approval_id="other", tx_id="other-tx", orders=["other-order"])
        with patch("iuos.engine._prerequisites.retention_alerts", return_value=(unrelated, own)):
            second = self.c.stage_linked_dispatch(aid)
            self.assertEqual(second.record_reconciliation["prerequisite"], aid)
            result = self.c.decide(second.approval_id, True, "operator")
        self.assertEqual(result.status.value, "committed", result.decision_note)

    def test_overlapping_or_missing_claim_refuses_before_dispatch(self):
        from iuos.engine._prerequisites import retention_alerts
        aid = self.prepare()
        own, = retention_alerts(self.c)
        overlapping = dict(own, orders=[*own["orders"], "other-order"])
        for claims in ((own, overlapping), (overlapping,), (), (own, own)):
            with patch("iuos.engine._prerequisites.retention_alerts", return_value=claims):
                with self.assertRaises(ValueError):
                    self.c.stage_linked_dispatch(aid)
        self.assertFalse(self.adapters.control.programs or self.adapters.schedule.records)
