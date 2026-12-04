"""Native Job Card document validation from REST/Desk and posting actions."""

from datetime import datetime
from importlib import import_module
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from tests.unit.test_execution_interlocks import _row, _throw


class NativeJobCardInterlocks(TestCase):
    def setUp(self):
        self.frappe = Mock(ValidationError=ValueError, PermissionError=PermissionError, throw=_throw)
        self.frappe.whitelist.side_effect = lambda **kw: lambda fn: fn
        self.frappe.get_roles.return_value = ["Manufacturing User"]
        self.frappe.has_permission.return_value = True
        self.frappe.db.sql.return_value = []
        utils = SimpleNamespace(get_datetime=lambda x: datetime.fromisoformat(str(x)),
                                get_system_timezone=lambda: "UTC", now_datetime=lambda: datetime(2027, 1, 1))
        self.enterContext(patch.dict(sys.modules, {"frappe": self.frappe, "frappe.utils": utils}))
        self.guard = import_module("deploy.frappe_app.iuos_mes.job_card")
        self.stock = import_module("deploy.frappe_app.iuos_mes.job_material")
        self.read = self.enterContext(patch.object(self.guard, "committed_rows", return_value=[]))
        step = _row(name="step", operation="cut", sequence_id=1, idx=1)
        self.order = _row(custom_iuos_plant_namespace="p", name="wo", docstatus=1, status="In Process",
                          operations=[step], required_items=[])
        self.frappe.get_doc.return_value = self.order
        base = dict(name="job", operation_id="step", operation="cut", work_order="wo", for_quantity=1,
                    workstation="m", scheduled_time_logs=[], custom_iuos_process_version="v1", docstatus=0,
                    total_completed_qty=0, actual_start_date=None, actual_end_date=None)
        self.before = _row(**base, time_logs=[])
        self.log = _row(from_time="2026-01-01 08:00:00", to_time=None, completed_qty=0, employee=None)
        self.doc = _row(**base, time_logs=[self.log], get_doc_before_save=lambda: self.before,
                        get_production_capacity=lambda: 1)

    def test_station_and_material_locks_precede_frappe_child_range_locks(self):
        events = []
        class Original:
            def check_if_latest(self):
                events.append("card")

        class Card(self.guard.ManagedJobCard, Original):
            def is_new(self):
                return False

        card = Card()
        card.__dict__.update(vars(self.doc))
        with patch.object(self.guard, "lock_scope", side_effect=lambda *_: events.append("station")), \
                patch.object(self.guard, "lock_materials", side_effect=lambda *_: events.append("materials")):
            card.check_if_latest()
        self.assertEqual(events, ["station", "materials", "card"])

    def test_managed_reporting_requires_permission_and_pristine_approved_assignment(self):
        self.guard.validate(self.doc)
        with self.assertRaises(PermissionError):
            self.guard.on_trash(self.doc)
        self.frappe.get_roles.return_value = ["Sales User"]
        with self.assertRaises(PermissionError):
            self.guard.validate(self.doc)
        self.order.custom_iuos_plant_namespace = ""
        self.guard.validate(self.doc)
        self.order.custom_iuos_plant_namespace = "p"
        self.frappe.get_roles.return_value = ["Manufacturing User"]
        self.doc.workstation = "other"
        with self.assertRaisesRegex(ValueError, "preserve"):
            self.guard.validate(self.doc)

    def test_capacity_considers_current_and_committed_reports_and_predecessor_end(self):
        self.read.return_value = [_row(name="busy")]
        with self.assertRaisesRegex(ValueError, "occupied"):
            self.guard.validate(self.doc)
        self.read.return_value = []
        self.frappe.db.sql.return_value = [_row(name="same-request")]
        with self.assertRaisesRegex(ValueError, "occupied"):
            self.guard.validate(self.doc)
        self.frappe.db.sql.return_value = []
        self.order.operations.insert(0, _row(name="prev", operation="prepare", sequence_id=0, idx=0))
        previous = _row(docstatus=1, total_completed_qty=1, for_quantity=1, ended=datetime(2026, 1, 1, 8, 0, 1))
        self.read.side_effect = [[], [previous], [], [previous]]
        with self.assertRaisesRegex(ValueError, "predecessor"):
            self.guard.validate(self.doc)
        previous.ended = datetime(2026, 1, 1, 8)
        self.guard.validate(self.doc)

    def test_completion_requires_exact_quantity_increasing_time_and_submit(self):
        self.before.time_logs = [_row(from_time=self.log.from_time, to_time=None, employee=None)]
        self.doc.docstatus = 1
        self.log.to_time = self.log.from_time
        with self.assertRaisesRegex(ValueError, "increasing"):
            self.guard.validate(self.doc)
        self.log.to_time = "2026-01-01 08:00:29"
        self.log.completed_qty = 2
        with self.assertRaisesRegex(ValueError, "quantity"):
            self.guard.validate(self.doc)
        self.log.completed_qty = 1
        self.guard.validate(self.doc)
        self.assertEqual(self.doc.actual_end_date, self.log.to_time)
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.guard.immutable(self.doc)
        self.doc.time_logs = []
        with self.assertRaisesRegex(ValueError, "fabricate"):
            self.guard.validate(self.doc)

    def test_desk_actions_save_the_parent_once_and_submit_native_completion(self):
        self.doc.is_paused = 0
        self.doc.time_logs = []
        self.doc.append = Mock()
        self.doc.save = Mock()
        self.doc.submit = Mock()
        self.guard.ManagedJobCard.start_timer(self.doc, start_time=self.log.from_time, employees="operator")
        self.doc.append.assert_called_once_with("time_logs", {"from_time": datetime(2026, 1, 1, 8),
                                                              "employee": "operator"})
        self.doc.save.assert_called_once()
        self.doc.time_logs = [self.log]
        self.guard.ManagedJobCard.complete_job_card(self.doc, end_time="2026-01-01 08:01:15", qty=1)
        self.assertEqual((self.log.completed_qty, self.log.to_time), (1, datetime(2026, 1, 1, 8, 1, 15)))
        self.doc.submit.assert_called_once()

    def test_material_issues_reservations_transfers_and_consumption_are_not_counted_twice(self):
        current = _row(name="wo", operation="cut", plant="p", required_qty=1, transferred_qty=0, consumed_qty=0,
                       returned_qty=0, stock_reserved_qty=0, skip_transfer=0, subcontracted_qty=0,
                       issued=False, produced=False, wip_warehouse="wip", source="warehouse")
        other = _row(**{**vars(current), "name": "other", "issued": True})
        source = dict(actual_qty=3, reserved_qty_for_production=3, reserved_stock=1)
        staged = dict(actual_qty=0)
        self.enterContext(patch.object(self.stock, "_allocations", return_value=[current, other]))
        bins = {("warehouse", "raw"): source, ("wip", "raw"): staged}
        ready = lambda: self.stock._ready(self.doc, "raw", "warehouse", "p", "wip", bins)
        ready()
        source["actual_qty"] = 2
        with self.assertRaisesRegex(ValueError, "Insufficient"):
            ready()
        other.transferred_qty = 1
        source["reserved_qty_for_production"] = 2
        with self.assertRaisesRegex(ValueError, "Missing transferred"):
            ready()
        staged["actual_qty"] = 1
        ready()
        staged["actual_qty"] = 0
        other.consumed_qty = 1
        ready()
        other.returned_qty = 1
        with self.assertRaisesRegex(ValueError, "Insufficient"):
            ready()

    def test_cross_source_starts_share_only_the_transferred_stock(self):
        self.order.wip_warehouse = "shared"
        self.order.required_items = [_row(item_code="raw", source_warehouse="B", operation_row_id=1,
                                          operation="cut", transferred_qty=1, consumed_qty=0)]
        common = dict(operation="cut", plant="p", required_qty=1, transferred_qty=1, consumed_qty=0,
                      returned_qty=0, stock_reserved_qty=0, skip_transfer=0, subcontracted_qty=0,
                      produced=False, wip_warehouse="shared")
        current = _row(**common, name="wo", allocation="b1", source="B", issued=False)
        other = _row(**common, name="prior", allocation="a1", source="A", issued=True)
        levels = {"A": 0, "B": 10, "shared": 1}

        def committed(query, params):
            return [current, other] if "shared" in params else [current]

        self.enterContext(patch.object(self.stock, "committed_rows", side_effect=committed))
        self.enterContext(patch.object(self.stock, "_bin", side_effect=lambda i, w: dict(actual_qty=levels[w])))
        with self.assertRaisesRegex(ValueError, "Missing transferred"):
            self.guard.validate(self.doc)
        levels["shared"] = 2
        self.guard.validate(self.doc)
        levels["shared"] = 1
        other.consumed_qty = 1
        self.guard.validate(self.doc)
        other.transferred_qty = other.consumed_qty = 0
        levels["B"] = 0
        self.guard.validate(self.doc)
        levels["shared"] = 0
        levels["B"] = 10
        with self.assertRaisesRegex(ValueError, "Missing transferred"):
            self.guard.validate(self.doc)

    def test_lock_shared_wip_once_in_consistent_warehouse_order(self):
        self.order.wip_warehouse = "B"
        self.order.required_items = [
            _row(item_code="raw", source_warehouse=source, operation_row_id=1, operation="cut",
                 transferred_qty=1, consumed_qty=0) for source in ("C", "A")]
        with patch.object(self.stock, "lock_scope") as lock:
            self.stock.lock_materials(self.doc, self.order)
        self.assertEqual([c.args for c in lock.call_args_list],
                         [(key, "job_item", "raw") for key in ("A", "B", "C")])
        seen = []
        with patch.object(self.stock, "_bin", side_effect=lambda i, w: seen.append(w)), \
                patch.object(self.stock, "_allocations", side_effect=lambda *_: seen.append("fresh") or []):
            with self.assertRaisesRegex(ValueError, "No active requirement"):
                self.stock.check_materials(self.doc, self.order)
        self.assertEqual(seen, ["A", "B", "C", "fresh"])
