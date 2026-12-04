"""Run the ERPNext document hooks against native-shaped shift rows."""

from datetime import date, time
from importlib import import_module
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


def _row(**fields):
    obj = SimpleNamespace(**fields)
    obj.get = vars(obj).get
    return obj


def _throw(message, exc):
    raise exc(message)


class ShiftInterlocks(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        scene = json.loads((root / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
        self.units = [_row(unit_id=v["id"], order_id=v["order"], sales_order=v["order"], qty=1,
                           opening_state=v["initial"], vehicle_options="\n".join(v["options"]))
                      for v in scene["vehicles"]]
        self.supplies = [_row(item_code=r["item"], available_time=r["available_at"], quantity=r["quantity"])
                         for r in scene["materials"]["supplies"]]
        requirements = [_row(item_code=r["item"], option_code=r["option"], quantity=r["quantity"],
                             stage_code=r["stage"], consume_point=r["consume_at"])
                        for r in scene["materials"]["requirements"]]
        self.rules = _row(modified="current", custom_iuos_shift_timezone=scene["timezone"], custom_iuos_shift_date="2020-01-01",
                          custom_iuos_shift_start=scene["shift_start"], material_requirements=requirements,
                          wp_transport_s=scene["transport_s"]["WP"], pa_transport_s=scene["transport_s"]["PA"])
        self.others = []
        self.frappe = Mock(ValidationError=ValueError, PermissionError=PermissionError, throw=_throw)
        self.frappe.get_roles.return_value = ["Manufacturing User"]
        self.frappe.has_permission.return_value = True
        self.frappe.db.sql.side_effect = self.sql
        self.frappe.get_doc.return_value = self.rules
        utils = SimpleNamespace(get_time=time.fromisoformat, getdate=date.fromisoformat)
        self.enterContext(patch.dict(sys.modules, {"frappe": self.frappe, "frappe.utils": utils}))
        self.guard = import_module("deploy.frappe_app.iuos_mes.dispatch")
        self.locks = import_module("deploy.frappe_app.iuos_mes.report_locks")
        self.committed = self.enterContext(patch.object(self.locks, "committed_rows", return_value=[]))
        self.acquired = []

    def sql(self, query, params, **kwargs):
        self.assertNotIn("FOR UPDATE", query)
        if "INSERT INTO `iuos_report_lock`" in query:
            self.acquired.append(params)
            return []
        if "`tabIUOS Dispatch Execution`" in query:
            return self.others
        self.assertIn("LOCK IN SHARE MODE", query)
        if "`tabIUOS Automotive Planning Rules`" in query:
            return [(self.rules.modified,)]
        if "`tabSales Order`" in query:
            return self.units
        if "`tabIUOS Automotive Material Supply`" in query:
            return self.supplies
        self.fail(query)

    def record(self, op, resource, state="scheduled", start="", end=""):
        unit = next(u for u in self.units if u.unit_id == op.split("/")[1])
        return _row(name=op, plant_namespace="test", order_id=unit.order_id, sales_order=unit.sales_order,
                    operation_id=op, unit_id=unit.unit_id, resource_id=resource, state=state,
                    actual_starts_at=self.stamp(start) if start else "", actual_ends_at=self.stamp(end) if end else "",
                    completed_quantity=int(state == "completed"))

    def stamp(self, clock):
        return self.rules.custom_iuos_shift_date + "T" + clock + "+08:00"

    def save(self, previous, **changes):
        doc = _row(**{**vars(previous), **changes})
        doc.get_doc_before_save = lambda: previous
        self.guard.validate(doc, "before_validate")
        return doc

    def start(self, previous, clock):
        return self.save(previous, state="running", actual_starts_at=self.stamp(clock))

    def test_predecessor_completion_plus_transfer_delay_required(self):
        after = self.record("P/V05", "P")
        with self.assertRaisesRegex(self.guard.DispatchConflict, "Predecessor"):
            self.start(after, "08:03:30")
        self.others = [self.record("W/V05", "W1", "completed", "08:00:00", "08:02:00")]
        with self.assertRaisesRegex(self.guard.DispatchConflict, "transfer"):
            self.start(after, "08:03:29")
        self.assertEqual(self.start(after, "08:03:30").state, "running")

    def test_acquire_only_consumed_materials_once_in_sorted_order(self):
        self.rules.material_requirements.extend([
            _row(option_code="battery", item_code="B", stage_code="A", consume_point="start", quantity=1),
            _row(option_code="sunroof", item_code="D", stage_code="A", consume_point="start", quantity=1),
        ])
        self.supplies.append(_row(item_code="B", available_time="08:00:00", quantity=1))
        self.start(self.record("A/V03", "A"), "08:00:00")
        self.assertEqual(self.acquired, [("test", "equipment", "A"), ("test", "material", "B"),
                                         ("test", "material", "PACK-STD")])

    def test_committed_winner_is_visible_after_wait_even_with_older_request_snapshot(self):
        self.committed.return_value = [self.record("W/V05", "W1", "running", "08:00:00")]
        with self.assertRaisesRegex(self.guard.DispatchConflict, "W1"):
            self.start(self.record("W/V06", "W1"), "08:01:00")
        self.assertEqual(self.acquired, [("test", "equipment", "W1")])

    def test_stock_spent_by_completed_work_is_unavailable_until_receipt(self):
        self.supplies[0].quantity = 1
        self.others = [self.record("A/V03", "A", "completed", "08:00:00", "08:02:30"),
                       self.record("P/V02", "P", "completed", "08:00:00", "08:02:15")]
        target = self.record("A/V02", "A")
        with self.assertRaisesRegex(self.guard.DispatchConflict, "PACK-STD"):
            self.start(target, "08:09:59")
        self.assertEqual(self.start(target, "08:10:00").state, "running")

    def test_ordinary_completion_rejects_non_integer_and_out_of_range_quantities(self):
        running = self.record("A/V02", "A", "running", "08:10:00")
        for value in (0, -1, 2, 1.5, True, False, "1.5", None):
            with self.subTest(value=value), self.assertRaises(self.guard.DispatchConflict):
                self.save(running, state="completed", actual_ends_at=self.stamp("08:13:00"), completed_quantity=value)
        completed = self.save(running, state="completed", actual_ends_at=self.stamp("08:13:00"), completed_quantity=1)
        self.assertEqual(completed.state, "completed")

    def test_external_running_state_reserves_single_position_on_sequence_line(self):
        self.others = [self.record("W/V05", "W1", "running")]
        next_unit = self.record("W/V06", "W1")
        with self.assertRaisesRegex(self.guard.DispatchConflict, "W1"):
            self.start(next_unit, "08:06:00")
        self.others = []
        self.assertEqual(self.start(next_unit, "08:06:00").state, "running")

    def test_backdated_start_and_completion_cannot_overlap_persisted_actuals(self):
        self.others = [self.record("W/V05", "W1", "completed", "08:01:00", "08:03:00")]
        target = self.record("W/V06", "W1")
        with self.assertRaisesRegex(self.guard.DispatchConflict, "W1"):
            self.start(target, "08:02:00")
        running = self.record("W/V06", "W1", "running", "08:00:00")
        with self.assertRaisesRegex(self.guard.DispatchConflict, "W1"):
            self.save(running, state="completed", actual_ends_at=self.stamp("08:03:00"), completed_quantity=1)
        self.assertEqual(self.start(target, "08:03:00").state, "running")
