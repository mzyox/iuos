"""Controlled ownership, native evidence and compensation across MES binding transactions."""

from copy import deepcopy
from importlib import import_module
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch

from tests.fakes.assembly_site import catalog, request, site, Row
from iuos.adapters.erpnext_binding import ERPNextBindingAdapter


class BindingAuthority(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.frappe = site()
        self.addCleanup(self.frappe.db.connection.close)
        self.enterContext(patch.object(sys, "path", [str(root / "deploy/frappe_app"), *sys.path]))
        self.enterContext(patch.dict(sys.modules, {"frappe": self.frappe}))
        self.service = import_module("iuos_mes.assembly_authority")
        self.store = import_module("iuos_mes.assembly_store")
        self.enterContext(patch.object(self.store, "lock_scope"))
        self.enterContext(patch.object(self.store, "committed_rows", side_effect=lambda q, v: self.frappe.db.sql(q, v, True)))
        self.port = ERPNextBindingAdapter("plant", self.service)

    def seed(self, policy="soft"):
        self.frappe.roles.append("System Manager")
        self.service.provision("plant", *catalog(policy))
        self.frappe.roles.remove("System Manager")
        return self.port.snapshot()

    def test_soft_change_and_conditional_undo_are_idempotent_and_two_sided(self):
        original = self.seed()
        req = request(original)
        reply = self.port.commit(req)
        self.assertEqual(self.port.lookup("commit-1"), reply)
        self.assertEqual(self.port.commit(req), reply)
        current = self.port.readback(reply)
        self.assertEqual(current["children"]["old"]["parent_unit_id"], None)
        self.assertEqual(current["children"]["new"]["parent_unit_id"], "P")
        self.assertEqual(current["assembly_bindings"][0]["value"], req["payload"])
        undo = self.port.compensate("commit-1", "undo-1")
        self.assertEqual(self.port.compensate("commit-1", "undo-1"), undo)
        restored = self.port.readback(undo)
        self.assertEqual(restored["children"]["old"]["parent_unit_id"], "P")
        self.assertIsNone(restored["children"]["new"]["parent_unit_id"])
        self.assertNotEqual(original["revisions"]["unit:old"], restored["revisions"]["unit:old"])
        with self.assertRaises(ValueError):
            self.port.commit(request(original, "stale"))

    def test_one_child_has_one_owner_even_after_contention(self):
        original = self.seed("unbound")
        self.port.commit(request(original, old=None, slot="right"))
        with self.assertRaises(ValueError):
            self.port.commit(request(original, key="racing", old=None))
        with self.assertRaises(ValueError):
            self.port.commit(request(self.port.snapshot(), key="duplicate", old=None))
        self.assertIsNone(self.port.lookup("racing"))

    def test_hard_and_incompatible_binding_are_never_relaxed(self):
        state = self.seed("hard")
        with self.assertRaises(ValueError):
            self.port.commit(request(state))
        with self.assertRaises(ValueError):
            self.port.commit(request(state, old=None, new="wrong", slot="right"))
        self.assertEqual(state, self.port.snapshot())

    def test_event_reuse_different_payload_and_recovery_conflicts(self):
        state = self.seed()
        self.port.commit(request(state))
        with self.assertRaises(ValueError):
            self.port.commit(request(state, new="other"))
        self.port.commit(request(self.port.snapshot(), "change", old="new", new="other"))
        with self.assertRaises(ValueError):
            self.port.compensate("commit-1", "undo")
        self.assertIsNone(self.port.lookup("undo"))

    def test_unknown_or_wrong_revision_and_scope_rejected(self):
        state = self.seed()
        for key in request(state)["expected_revisions"]:
            value = request(state)
            value["expected_revisions"][key] = "stale"
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.port.commit(value)
        for k, v in (("quantity", True), ("quantity", 2), ("visit_index", 2), ("route_version", "bad"),
                     ("compatible_family", "wheel"), ("operation_instance_id", "other"), ("unit_id", "new")):
            value = request(state)
            value["payload"][k] = v
            with self.subTest(k=k), self.assertRaises(ValueError):
                self.service.commit(value)

    def test_roles_document_permissions_and_ordinary_edits(self):
        state = self.seed()
        self.frappe.roles = ["Manufacturing User"]
        with self.assertRaises(PermissionError):
            self.port.commit(request(state))
        self.frappe.roles = ["Manufacturing Manager"]
        self.frappe.allowed = False
        with self.assertRaises(PermissionError):
            self.port.commit(request(state))
        with self.assertRaises(PermissionError):
            self.port.snapshot()
        with self.assertRaises(PermissionError):
            self.store.forbid(Row())

    def test_failure_between_update_and_receipt_rolls_back_every_object(self):
        state = self.seed()
        with patch.object(self.store, "record", side_effect=RuntimeError("site failure")), self.assertRaises(RuntimeError):
            self.port.commit(request(state))
        self.assertEqual(self.port.snapshot(), state)
        self.assertIsNone(self.port.lookup("commit-1"))

    def test_actual_lock_includes_segment_and_prevents_undo(self):
        initial = self.seed()
        self.port.commit(request(initial))
        self.port.commit(request(self.port.snapshot(), "right", old=None, new="other", slot="right"))
        doc = Row(plant_namespace="plant", order_id="O", unit_id="P", operation_id="join",
                  operation_instance_id="visit", route_version="r1", visit_index=1, segment_id="different",
                  state="running", actual_starts_at="2026-12-03T00:00:00Z", actual_ends_at=None, sales_order="SO-1")
        doc.doctype = "IUOS Dispatch Execution"
        with self.assertRaises(ValueError):
            self.service.mark_actual(doc)
        doc["segment_id"] = "seg-1"
        for k, value in (("unit_id", "foreign"), ("sales_order", "other"), ("visit_index", 2)):
            with self.subTest(k=k), patch.dict(doc, {k: value}), self.assertRaises(ValueError):
                self.service.mark_actual(doc)
        self.service.mark_actual(doc)
        self.frappe.db.sql("INSERT INTO `tabIUOS Dispatch Execution` VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            ("D", *doc.values()))
        observed = self.port.snapshot()
        self.assertTrue(all(row["actual_locked"] for row in observed["assembly_bindings"]))
        with self.assertRaises(ValueError):
            self.port.compensate("commit-1", "undo")

    def test_changed_native_order_protects_compensation(self):
        state = self.seed()
        reply = self.port.commit(request(state))
        self.frappe.order["modified"] = "t1"
        with self.assertRaises(ValueError):
            self.port.readback(reply)
        with self.assertRaises(ValueError):
            self.port.compensate("commit-1", "undo")

    def test_cyclic_catalog_cannot_be_provisioned(self):
        self.frappe.roles = ["System Manager"]
        slots, children = catalog()
        children[0]["unit_id"] = slots[0]["unit_id"]
        with self.assertRaises(ValueError):
            self.service.provision("plant", slots, children)

    def test_lock_only_the_affected_objects_in_stable_order(self):
        state = self.seed()
        self.frappe.db.locks.clear()
        self.port.commit(request(state))
        expected = [(self.store.digest(["plant", k]),) for k in ("assembly:visit/left", "unit:new", "unit:old")]
        self.assertEqual([args for args in self.frappe.db.locks if len(args) == 1], expected)
        self.assertNotIn(("plant", "commit-1"), self.frappe.db.locks)

    def test_single_catalog_and_no_undeclared_segment_or_unrelated_station_lock(self):
        self.frappe.roles.append("System Manager")
        with patch.object(self.frappe, "get_meta", return_value=Row(has_field=lambda key: False)):
            with self.assertRaises(ValueError):
                self.service.provision("plant", *catalog())
        self.service.provision("plant", *catalog())
        with self.assertRaises(ValueError):
            self.service.provision("plant", *catalog())
        self.frappe.db.locks.clear()
        self.frappe.roles = ["System Manager"]
        self.service.mark_actual(Row(plant_namespace="plant", state="running", unit_id="unrelated",
                                     operation_id="external", operation_instance_id="external"))
        self.assertEqual(self.frappe.db.locks, [])

    def test_readback_refuses_tampered_mirrors_and_unchanged_revisions(self):
        receipt = self.port.commit(request(self.seed()))
        current = self.port.snapshot()
        for k, bad in (("order_id", "x"), ("route_version", "x"), ("visit_index", 9)):
            changed = deepcopy(current)
            changed["assemblies"][0][k] = bad
            with patch.object(self.port, "snapshot", return_value=changed), self.assertRaises(ValueError):
                self.port.readback(receipt)
        current["children"]["old"]["slot_key"] = "bad"
        with patch.object(self.port, "snapshot", return_value=current), self.assertRaises(ValueError):
            self.port.readback(receipt)
        receipt["after_revisions"]["unit:new"] = receipt["before_revisions"]["unit:new"]
        with patch.object(self.service, "lookup", return_value=receipt), self.assertRaises(ValueError):
            self.port.lookup("commit-1")

    def test_same_parent_and_operation_with_ambiguous_reported_visit_blocks_binding(self):
        initial = self.seed()
        self.frappe.db.sql("INSERT INTO `tabIUOS Dispatch Execution` VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("A", "plant", "O", "P", "join", "old-alias", "r1", 1, "seg-1",
                            "running", "2026-12-03T00:00:00Z", None, "SO-1"))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.port.commit(request(initial))
