"""Exercise the scoped v1.1 workstation link with the actual HTTP handler."""
import json
from pathlib import Path
from unittest import TestCase

from iuos.adapters.southbound_client import SouthboundError
from southbound_bridge.prerequisite_link import validation_link
from tests.fakes.prerequisite_site import MES, WMS, Site
from tests.integration.prereq_station import join_cut


def example():
    path = Path(__file__).resolve().parents[2] / "southbound_kit/examples/v1_1/assembly_binding.json"
    return dict(json.loads(path.read_text("utf-8")), plant_namespace="plant")


class ScopedPrerequisites(TestCase):
    def setUp(self):
        self.site = Site()
        self.body = example()
        self.site.revisions = self.body["expected_revisions"].copy()
        self.cut = join_cut()
        self.cut.update(snapshot_id=self.body["snapshot_id"], revisions=self.site.revisions)

    def link(self):
        port = self.site.ports()[MES]
        port.snapshot = lambda: dict(plant_namespace="plant", revisions=self.site.revisions)
        return validation_link("plant", "plant", lambda: self.cut, {MES: port})

    def test_empty_evidence_rejected_then_exact_scope_only(self):
        with self.link() as link:
            port = link.ports[MES]
            self.assertFalse(link.capabilities().can_execute([MES]))
            with self.assertRaises(SouthboundError) as error:
                link.peer._http("commits", self.body)
            self.assertEqual(error.exception.status, 403)
            self.assertFalse(self.site.log)
            event = port.commit(self.body)
            self.assertEqual(port.commit(self.body), event)
            self.assertEqual(len(self.site.log), 1)
            with self.assertRaises(SouthboundError):
                port.commit(dict(self.body, snapshot_id="another"))
            port.readback(event)
            self.assertFalse(link.capabilities().can_execute([MES]))
            inverse = port.compensate(event["idempotency_key"], "reverse")
            port.readback(inverse)
            self.assertTrue(link.capabilities().can_execute([MES]))
            self.assertFalse(link.capabilities().can_execute([WMS, MES]))
            self.assertFalse(link.peer.execution_capabilities().can_execute([MES]))
            self.assertEqual(len(self.site.log), 2)
        with self.link() as new:
            self.assertFalse(new.capabilities().can_execute([MES]))

    def test_wrong_target_plant_cut_and_drift_block_before_write(self):
        with self.link() as link:
            port = link.ports[MES]
            for bad in (dict(target=WMS), dict(plant_namespace="other"), dict(snapshot_id="old")):
                with self.assertRaises((ValueError, PermissionError, SouthboundError)):
                    port.commit(dict(self.body, **bad))
            self.site.revisions["unit:door-A"] = "changed"
            with self.assertRaises(SouthboundError):
                port.commit(self.body)
            self.assertFalse(self.site.log)

    def test_failed_independent_read_does_not_certify(self):
        with self.link() as link:
            port = link.ports[MES]
            event = port.commit(self.body)
            self.site.bad_read.add(MES)
            with self.assertRaises(ValueError):
                port.readback(event)
            self.site.bad_read.clear()
            undo = port.compensate(event["idempotency_key"], "reverse")
            port.readback(undo)
            self.assertFalse(link.capabilities().can_execute([MES]))

    def test_external_ledger_entries_cannot_grant_this_session(self):
        with self.link() as link:
            port = link.ports[MES]
            event = self.site.write(self.body)
            port.readback(event)
            port.readback(self.site.undo(event["idempotency_key"], "reverse"))
            with self.assertRaises(PermissionError):
                link.start_accepted_cut()

    def test_new_session_cannot_undo_an_older_approved_transaction(self):
        with self.link() as first:
            event = first.ports[MES].commit(self.body)
        with self.link() as other:
            with self.assertRaises(SouthboundError):
                other.ports[MES].compensate(event["idempotency_key"], "foreign-undo")
        self.assertEqual(self.site.log, [("commit", MES)])

    def test_recovery_must_match_the_same_live_session(self):
        with self.link() as link:
            port = link.ports[MES]
            event = port.commit(self.body)
            port.readback(event)
            undo = self.site.undo(event["idempotency_key"], "out-of-band")
            port.readback(undo)
            self.assertFalse(link.capabilities().can_execute([MES]))

    def test_health_is_live_per_target_after_the_scheduling_cut_closes(self):
        with self.link() as link:
            link.capture = lambda: self.fail("A committed schedule cannot be recaptured as empty")
            self.assertTrue(link.capabilities().targets[MES].ready)
            link.ports[MES].native.snapshot = lambda: dict(plant_namespace="foreign", revisions={"key": "1"})
            self.assertFalse(link.capabilities().targets[MES].ready)
