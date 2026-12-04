"""Read effective validation transactions without deleting masters or cancelled audit records."""

import json
from pathlib import Path

from iuos.adapters.erpnext_dispatch import DOCTYPE


ROOT = Path(__file__).resolve().parents[2]


def counts(test):
    plant, erp, aps = test.plant, test.erp, test.aps
    fields = [("custom_iuos_plant_namespace", "=", plant), ("docstatus", "<", 2)]
    scope = [("plant_namespace", "=", plant)]
    sales = list(erp.list("Sales Order", ["name", "custom_iuos_order_id"], fields))
    master = json.loads((ROOT / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
    allowed = {o["id"] for o in master["orders"]} if plant == master["plant_namespace"] else set()
    rows = {kind: list(erp.list(kind, ["name"], fields)) for kind in (
        "Work Order", "Purchase Order", "Purchase Receipt", "Stock Entry")}
    orders = [r["name"] for r in rows["Work Order"]]
    rows["Job Card"] = list(erp.list("Job Card", ["name"], [("work_order", "in", orders),
                                                            ("docstatus", "<", 2)])) if orders else []
    rows["test Sales Order"] = [r for r in sales if r["custom_iuos_order_id"] not in allowed]
    rows[DOCTYPE] = list(erp.list(DOCTYPE, ["name"], scope))
    prefix = plant + ":"
    rows["frePPLe manufacturingorder"] = [r for r in aps.rows("manufacturingorder")
        if any(str(r.get(k) or "").startswith(prefix) for k in ("source", "demand", "operation", "reference"))]
    rows["frePPLe test demand"] = [r for r in aps.rows("demand", {"name__startswith": prefix})
                                  if r["name"].startswith(prefix) and r["name"][len(prefix):] not in allowed]
    return {k: len(v) for k, v in rows.items()}


def assert_clean(test):
    result = counts(test)
    test.assertFalse(any(result.values()), result)
    path = ROOT / ".tmp/t2" / (test.plant + ".clean.json")
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
