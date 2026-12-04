"""Read submitted work orders from a single managed plant."""

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from iuos.domain import WorkOrder, sha256_hex
from iuos.domain.plant_time import plant_zone, shift_minutes

from ._frappe import FrappeClient, id_filter
from ._values import timestamp
from .http_client import AdapterError

_FIELDS = ("name", "production_item", "qty", "bom_no", "expected_delivery_date",
           "planned_end_date", "sales_order", "modified", "docstatus", "status")
_CUSTOM_FIELDS = ("custom_iuos_priority", "custom_iuos_due_minutes", "custom_iuos_external_id")
_PLANT = "custom_iuos_plant_namespace"
_INACTIVE = {"Stopped", "Closed", "Cancelled", "Completed"}


class ERPNextOrderAdapter:
    def __init__(self, base_url, api_key="", api_secret="", site_host="frontend", *,
                 shift_start="08:00", plant_timezone="UTC", custom_order_fields=False, transport=None,
                 plant_namespace="", site_timezone=None):
        self._erp = FrappeClient(base_url, api_key, api_secret, site_host, transport)
        self._shift_start = shift_start
        self._plant_timezone = plant_timezone
        self._site_timezone = site_timezone
        self._plant = plant_namespace
        self._fields = _FIELDS + (_CUSTOM_FIELDS if custom_order_fields else ())
        if plant_namespace:
            self._fields += (_PLANT, "custom_iuos_due_s")

    def health(self):
        return self._erp.ping()

    def read_orders(self, order_ids=None) -> tuple[WorkOrder, ...]:
        return self.read_snapshot(order_ids)[0]

    def read_versions(self, order_ids):
        return self.read_snapshot(order_ids)[1]

    def read_snapshot(self, order_ids=None):
        if order_ids is not None and not order_ids:
            return (), {}
        filters = id_filter("name", order_ids)
        if self._plant:
            filters += ((_PLANT, "=", self._plant), ("docstatus", "=", 1))
        wanted = None if order_ids is None else set(order_ids)
        rows = {}
        for row in self._erp.list("Work Order", self._fields, filters):
            if wanted is not None and row["name"] not in wanted:
                continue
            if self._plant and (row.get(_PLANT) != self._plant or row.get("docstatus") != 1):
                continue
            if row.get("docstatus", 1) != 1 or row.get("status") in _INACTIVE:
                continue
            rows[row["name"]] = row
        orders = tuple(self._order(rows[key]) for key in sorted(rows))
        return orders, {key: sha256_hex(row) for key, row in rows.items()}

    def _order(self, row):
        due_at = str(row.get("expected_delivery_date") or row.get("planned_end_date") or "").strip()
        due_minutes = row.get("custom_iuos_due_minutes", row.get("due_minutes"))
        if due_at:
            if len(due_at) == 10:
                due = datetime.combine(date.fromisoformat(due_at), time(23, 59), plant_zone(self._plant_timezone))
            else:
                due = datetime.fromisoformat(due_at) if self._site_timezone else timestamp(due_at)
                if due.tzinfo is None:
                    due = due.replace(tzinfo=plant_zone(self._site_timezone))
                if self._plant_timezone != "UTC" or self._site_timezone:
                    due_at = due.isoformat()
            if due_minutes is None and not self._plant:
                due_minutes = shift_minutes(due, self._shift_start, self._plant_timezone)
        try:
            quantity = Decimal(str(row["qty"]))
        except InvalidOperation as exc:
            raise AdapterError(f"Work Order {row['name']} has invalid quantity") from exc
        if not quantity.is_finite() or quantity <= 0 or quantity != quantity.to_integral_value():
            raise AdapterError(f"Work Order {row['name']} requires a positive whole quantity")
        due_s = row.get("custom_iuos_due_s") or None
        if due_s is not None and type(due_s) is not int:
            raise AdapterError(f"Work Order {row['name']} requires an integer due_s")
        return WorkOrder(row["name"], row["production_item"], int(quantity), row["bom_no"], due_at,
                         int(row.get("custom_iuos_priority", row.get("priority")) or 0), int(due_minutes or 0),
                         row.get("custom_iuos_external_id") or row.get("external_id") or
                         row.get("sales_order") or row["name"], due_s=due_s)
