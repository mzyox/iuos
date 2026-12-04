"""Field and identity checks shared by both ERPNext station event targets."""

from datetime import datetime
from importlib import import_module
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from tests.unit.test_execution_interlocks import _row, _throw


class StationEventTests(TestCase):
    def setUp(self):
        self.frappe = Mock(ValidationError=ValueError, PermissionError=PermissionError, throw=_throw)
        self.frappe.whitelist.side_effect = lambda **kw: lambda fn: fn
        self.frappe.get_roles.return_value = ["Manufacturing User"]
        self.frappe.has_permission.return_value = True
        utils = SimpleNamespace(get_datetime=lambda x: datetime.fromisoformat(str(x)),
                                now_datetime=datetime.now, get_system_timezone=lambda: "UTC")
        self.enterContext(patch.dict(sys.modules, {"frappe": self.frappe, "frappe.utils": utils}))
        self.endpoint = import_module("deploy.frappe_app.iuos_mes.station_event")
        self.body = dict(event_id="scanner-25", record_type="Job Card", name="card", workstation="station",
                         order_id="order", operation_id="step", action="start", occurred_at="2020-01-01T08:00:00Z",
                         quantity=1)
        self.doc = _row(name="card", workstation="station", work_order="order", operation="step",
                        for_quantity=1, modified="v1")
        self.frappe.get_doc.return_value = self.doc

    def test_required_fields_and_closed_target_types(self):
        for missing in self.body:
            with self.subTest(field=missing), self.assertRaises(ValueError):
                self.endpoint.record(**{k: v for k, v in self.body.items() if k != missing})
        for updates in ({"record_type": "Sales Order"}, {"action": "stop"}, {"occurred_at": "2020-01-01T08:00:00"},
                        {"quantity": True}, {"quantity": 0}, {"quantity": 1.5}, {"event_id": "x" * 141}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                self.endpoint.record(**{**self.body, **updates})
        self.frappe.db.sql.assert_not_called()

    def test_station_order_operation_and_start_quantity_must_match_job_card(self):
        with patch.object(self.endpoint, "_claim", return_value=None), \
                patch.object(self.endpoint.job_card, "transition") as report:
            for updates in ({"workstation": "other"}, {"order_id": "other"},
                            {"operation_id": "other"}, {"quantity": 2}):
                with self.subTest(updates=updates), self.assertRaises(ValueError):
                    self.endpoint.record(**{**self.body, **updates})
            report.assert_not_called()

    def test_replay_requires_operator_permission(self):
        self.frappe.get_roles.return_value = ["Website User"]
        with patch.object(self.endpoint, "_claim") as receipt, self.assertRaises(PermissionError):
            self.endpoint.record(**self.body)
        receipt.assert_not_called()
