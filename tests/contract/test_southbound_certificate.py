"""Evidence boundaries in the exported black-box conformance runner."""

from copy import deepcopy
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

from southbound_kit.mock_receiver.runner import run_conformance
from southbound_kit.mock_receiver.server import running_receiver
from southbound_kit.mock_receiver.transaction import durable_state
from southbound_kit.mock_receiver.wire import PLANE_B, request
from tests.fakes.southbound import adapter, example


class CertificateEvidence(TestCase):
    def test_production_declaration_stops_probe_before_writes(self):
        with adapter(mode="production") as peer, running_receiver() as receiver:
            receiver.witness = peer.witness
            with patch.object(peer, "route", wraps=peer.route) as observed:
                report = run_conformance(peer.url, receiver)
            self.assertFalse(report["conformance_passed"])
            self.assertIn("PRODUCTION_WRITE_FORBIDDEN", str(report["gates"]))
            self.assertTrue({"push-once", "commits", "compensations"}.isdisjoint(
                call.args[0] for call in observed.call_args_list))
            self.assertEqual(peer.write_count, 0)

    def test_an_unexercised_domain_declaration_fails_even_with_six_green_gates(self):
        with adapter() as peer, running_receiver() as receiver:
            peer.push["register"]["declared_capabilities"]["erp_order"]["version_conflict"] = True
            report = run_conformance(peer.url, receiver, witness=peer.witness)
            self.assertEqual([g["status"] for g in report["gates"]], ["PASS"] * 6)
            self.assertEqual(report["capability_matrix"]["erp_order"]["version_conflict"], "NOT_TESTED")
            self.assertFalse(report["conformance_passed"])
            self.assertNotIn("certificate_sha256", report)

    def test_strict_mode_reports_extension_in_adapter_response(self):
        with adapter() as peer, running_receiver() as receiver:
            peer.state["vendor_note"] = "local extension"
            result = run_conformance(peer.url, receiver, strict_unknown_fields=True)
            self.assertIn("$.vendor_note", result["gates"][0]["evidence"])
            self.assertEqual(peer.write_count, 0)

    def test_inferred_activity_is_insufficient_for_declared_scada_reads(self):
        with adapter() as peer, running_receiver() as receiver:
            peer.state["telemetry"][0]["evidence_kind"] = "inferred"
            result = run_conformance(peer.url, receiver, witness=peer.witness)
            self.assertEqual(result["capability_matrix"]["scada_telemetry"]["read"], "FAIL")
            self.assertFalse(result["conformance_passed"])
            self.assertEqual(peer.write_count, 0)

    def test_absent_pending_transaction_evidence_prevents_validation_write(self):
        with adapter() as peer, running_receiver() as receiver:
            del peer.state["pending_transactions"]
            report = run_conformance(peer.url, receiver, witness=peer.witness)
            self.assertFalse(report["conformance_passed"])
            self.assertIn("pending_transactions", str(report["gates"]))
            self.assertEqual(peer.write_count, 0)

    def test_review_refusal_leaves_external_change_visible_and_wal_recoverable(self):
        with adapter() as peer, running_receiver() as receiver:
            @contextmanager
            def witness(kind, context):
                with peer.witness(kind, context) as evidence:
                    if kind == "external_edit":
                        evidence["approve"] = lambda _: False
                    yield evidence

            result = run_conformance(peer.url, receiver, witness=witness)
            self.assertFalse(result["conformance_passed"])
            self.assertEqual(result["gates"][5]["status"], "FAIL")
            recovery = result["write_and_recovery_evidence"]["outstanding_recovery"]
            self.assertEqual(len(recovery["receipt_ids"]), 1)
            status, view = request(peer.url + PLANE_B + "snapshot?bypass_cache=true")
            self.assertEqual(status, 200)
            self.assertEqual(view["schedules"][0]["quantity"], 2)

    def test_observer_failure_after_commit_still_compensates(self):
        with adapter() as peer, running_receiver() as receiver:
            publish = receiver.state.emit

            def interrupted(kind, **fields):
                if kind == "gate" and fields["gate"] == 5 and fields["status"] == "PASS":
                    raise RuntimeError("observation interrupted")
                publish(kind, **fields)

            with patch.object(receiver.state, "emit", interrupted), self.assertRaisesRegex(RuntimeError, "interrupted"):
                run_conformance(peer.url, receiver, witness=peer.witness)
            self.assertEqual(peer.write_count, 1)
            self.assertEqual(peer.state, peer.original)

    def test_missing_witness_cannot_certify_declared_writes(self):
        with adapter() as peer, running_receiver() as receiver:
            result = run_conformance(peer.url, receiver)
            self.assertFalse(result.get("conformance_passed", True))
            self.assertEqual(result["capability_matrix"]["aps_schedule"]["write"], "NOT_TESTED")
            self.assertNotIn("certificate_sha256", result)
            self.assertEqual(peer.write_count, 0)

    def test_business_equivalence_preserves_active_documents_and_stock(self):
        view = example("automotive")
        changed = deepcopy(view)
        changed["revisions"] = {key: "new" for key in view["revisions"]}
        changed["units"][0]["position_revision"] += 2
        self.assertEqual(durable_state(changed), durable_state(view))
        changed["materials"]["supplies"][0]["reserved"] = 7
        self.assertNotEqual(durable_state(changed), durable_state(view))
