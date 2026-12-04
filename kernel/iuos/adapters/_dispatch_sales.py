"""Resolve plant-scoped Sales Order names for native dispatch."""

from ._frappe import id_filter
from .http_client import AdapterError


def sales_orders(erp, plant, orders):
    filters = (("custom_iuos_plant_namespace", "=", plant), ("docstatus", "!=", 2),
               *id_filter("custom_iuos_order_id", orders))
    fields = ("name", "custom_iuos_order_id", "custom_iuos_plant_namespace", "docstatus")
    result = {}
    try:
        mapped = tuple(erp.list("Sales Order", fields, filters))
    except AdapterError as exc:
        # Sites without the optional order mapping fields reject the custom query.
        if exc.status not in (403, 417):
            raise
        mapped = ()
    for row in mapped:
        order = row["custom_iuos_order_id"]
        if (order in result or order not in orders or row["custom_iuos_plant_namespace"] != plant or
                row["docstatus"] == 2):
            raise AdapterError(f"ERPNext Sales Order mapping is ambiguous for {order}")
        result[order] = row["name"]
    missing = sorted(set(orders) - result.keys())
    if missing:
        native = (("docstatus", "!=", 2), *id_filter("name", missing))
        for row in erp.list("Sales Order", ("*",), native):
            if row["name"] in missing and row.get("custom_iuos_plant_namespace") in (plant, "", None):
                result[row["name"]] = row["name"]
    return result
