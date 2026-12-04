"""Exact lot, work order and independent receipt evidence."""
from copy import deepcopy
from importlib import import_module
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from iuos.adapters.erpnext_reservation import ERPNextReservationAdapter


VALUE = dict(order_id="O", unit_id="P", operation_id="marriage", operation_instance_id="marriage/P",
             visit_index=1, route_version="r", quantity=1, demand_id="need-1", material_row_id="line",
             material_id="raw", warehouse_id="WH", lot_id="lot", stock_uom="Nos")
LOT = "inventory:WH/raw/lot"
BEFORE = {"order:O": "v1", LOT: "a"}
AFTER = {"order:O": "v1", LOT: "b"}


class NativeEvidence(TestCase):
    def setUp(self):
        self.gateway = Mock()
        self.port = ERPNextReservationAdapter("plant", self.gateway)
        self.request = dict(plant_namespace="plant", idempotency_key="reserve", snapshot_id="cut",
                            expected_revisions=BEFORE, target="inventory_reservation", payload=VALUE)
        self.reply = dict(plant_namespace="plant", idempotency_key="reserve", action="commit", reverses=None,
                          before_revisions=BEFORE, after_revisions=AFTER, target="inventory_reservation",
                          value=VALUE, reservation_id="SRE-1", created=True)
        self.gateway.commit.return_value = self.gateway.lookup.return_value = self.reply
        fact = dict(value=VALUE, revision="b", remaining_quantity=1, reservation_id="SRE-1")
        self.state = dict(plant_namespace="plant", revisions=AFTER, inventory_reservations=[fact],
                          lots={LOT: dict(on_hand=1, reserved=1, available=0, blocked=0)})
        self.gateway.snapshot.return_value = self.state

    def test_independent_posted_claim(self):
        receipt = self.port.commit(self.request)
        self.assertEqual(self.port.readback(receipt), self.state)
        self.gateway.snapshot.assert_called_once_with("plant")

    def test_wrong_batch_or_partial_or_double_counted(self):
        for change in ({"remaining_quantity": True}, {"remaining_quantity": 0}, {"revision": "x"},
                       {"reservation_id": "wrong"}, {"value": dict(VALUE, lot_id="other")}):
            state = deepcopy(self.state)
            state["inventory_reservations"][0].update(change)
            self.gateway.snapshot.return_value = state
            with self.assertRaises(ValueError):
                self.port.readback(self.reply)
        self.gateway.snapshot.return_value = self.state
        self.state["lots"][LOT]["available"] = 1
        with self.assertRaises(ValueError):
            self.port.readback(self.reply)

    def test_foreign_unchanged_or_forged_receipt(self):
        for change in ({"after_revisions": BEFORE}, {"plant_namespace": "other"}, {"reservation_id": ""},
                       {"value": dict(VALUE, quantity=True)}, {"value": dict(VALUE, unit_id="X")}):
            self.gateway.commit.return_value = dict(self.reply, **change)
            with self.assertRaises(ValueError):
                self.port.commit(self.request)

    def test_exact_quantity_and_single_child(self):
        path = str(Path(__file__).resolve().parents[2] / "deploy/frappe_app")
        with patch.object(sys, "path", [path, *sys.path]):
            rules = import_module("iuos_mes.reservation_rules")
        for q in (True, 0.9, 1.0001, float("nan"), float("inf"), -1, 2 ** 54):
            with self.assertRaises(ValueError):
                rules.whole(q)
        child = dict(batch_no="lot", qty=1, warehouse="WH")
        doc = dict(docstatus=1, voucher_type="Work Order", voucher_no="WO", voucher_detail_no="line",
                   item_code="raw", stock_uom="Nos", warehouse="WH", reservation_based_on="Serial and Batch",
                   sb_entries=[child], reserved_qty=1, has_batch_no=1, status="Reserved", voucher_qty=1)
        rules.exact(doc, "WO", VALUE)
        for change in (dict(sb_entries=[child, child]), dict(sb_entries=[dict(child, batch_no="other")]),
                       dict(consumed_qty=0.1), dict(transferred_qty=1), dict(docstatus=2), dict(reserved_qty=0.9),
                       dict(sb_entries=[dict(child, delivered_qty=1)]), dict(sb_entries=[dict(child, qty=0.5)]),
                       dict(sb_entries=[dict(child, warehouse="other")]), dict(status="Partially Reserved"),
                       dict(warehouse="other"), dict(stock_uom="box"), dict(has_serial_no=1), dict(sb_entries=[]),
                       dict(item_code="other"), dict(voucher_qty=2), dict(from_voucher_type="Production Plan"),
                       dict(voucher_no="other"), dict(voucher_detail_no="wrong"), dict(reservation_based_on="Qty")):
            with self.assertRaises(ValueError):
                rules.exact(dict(doc, **change), "WO", VALUE)

