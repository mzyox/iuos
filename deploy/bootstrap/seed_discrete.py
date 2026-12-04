"""Build and reverse an isolated native manufacturing ledger through Frappe REST."""

from datetime import timedelta

from .seed_stack import erp_ensure, erp_path
from .seed_discrete_frepple import reset_schedule, seed_schedule

PLANT = "plant.default.discrete"
RAW, PRODUCT = "D3-RAW", "D3-FG"
STEPS = ("D3-STEP1", "D3-STEP2")
STATIONS = ("D3-M1", "D3-M2")
ROLES = ("D3-R1", "D3-R2")
WAREHOUSES = ("raw", "wip", "fg", "other")
COMPANY = "IUOS Native Lab"
SUPPLIER = "D3 Supplier"
KEY = "custom_iuos_plant_namespace"


def _schema(erp):
    for doctype, fields in {
        "Job Card": {"process_version": "Data"},
        "Work Order": {"plant_namespace": "Data", "due_s": "Int", "external_id": "Data"},
        "Stock Entry": {"plant_namespace": "Data"},
        "Purchase Order": {"plant_namespace": "Data"},
        "Purchase Receipt": {"plant_namespace": "Data"},
    }.items():
        for name, kind in fields.items():
            erp_ensure(erp, "Custom Field", {"dt": doctype, "fieldname": "custom_iuos_" + name},
                       label="IUOS " + name.replace("_", " ").title(), fieldtype=kind, no_copy=1)


def _submit(erp, kind, payload):
    doc = erp.request("POST", erp_path(kind), body=payload)["data"]
    stored = erp.document("PUT", kind, doc["name"], {"docstatus": 1, "modified": doc["modified"]})
    if stored["docstatus"] != 1:
        raise ValueError(f"ERPNext did not submit {kind} {doc['name']}")
    return stored


def _masters(erp):
    company = erp.document("GET", "Company", COMPANY)
    currency = company["default_currency"]
    warehouses = {name: erp_ensure(erp, "Warehouse", {"warehouse_name": "D3-" + name, "company": COMPANY},
                                   is_group=0)["name"] for name in WAREHOUSES}
    for item in (RAW, PRODUCT):
        erp_ensure(erp, "Item", {"item_code": item}, item_name=item, item_group="All Item Groups",
                   stock_uom="Nos", is_stock_item=1, valuation_rate=1, is_purchase_item=1)
    for station, role, op in zip(STATIONS, ROLES, STEPS):
        erp_ensure(erp, "Workstation Type", {"name": role}, workstation_type=role)
        erp_ensure(erp, "Workstation", {"workstation_name": station}, workstation_type=role, production_capacity=1)
        erp_ensure(erp, "Operation", {"name": op})
    supplier = erp_ensure(erp, "Supplier", {"supplier_name": SUPPLIER}, supplier_type="Company",
                          supplier_group="Raw Material", default_currency=currency)
    prices = erp_ensure(erp, "Price List", {"price_list_name": "D3 Buying"}, currency=currency,
                        buying=1, selling=0, enabled=1)
    return dict(company=COMPANY, warehouses=warehouses, raw=RAW, product=PRODUCT, resources=list(STATIONS),
                operations=list(STEPS), supplier=supplier["name"], buying_price_list=prices["name"], currency=currency)


def _bom(erp):
    existing = list(erp.list("BOM", ["name"], [("item", "=", PRODUCT), ("company", "=", COMPANY),
                                               ("docstatus", "=", 1), ("is_active", "=", 1)]))
    if existing:
        row, = existing
        return row["name"]
    ops = [dict(operation=op, description=op, workstation_type=role, time_in_mins=duration, fixed_time=1,
                sequence_id=i)
           for i, (op, role, duration) in enumerate(zip(STEPS, ROLES, (1.25, 1.5)), 1)]
    raw = dict(item_code=RAW, qty=1, uom="Nos", stock_uom="Nos", rate=1, operation=STEPS[0])
    return _submit(erp, "BOM", dict(item=PRODUCT, company=COMPANY, quantity=1, with_operations=1,
                                     is_active=1, items=[raw], operations=ops))["name"]


def _stock(erp, data, qty, *, incoming):
    wh = data["warehouses"]
    purpose = "Material Receipt" if incoming else "Material Issue"
    rows = [dict(item_code=RAW, qty=qty, t_warehouse=wh["raw"], basic_rate=1),
            dict(item_code=RAW, qty=10, t_warehouse=wh["other"], basic_rate=1)] if incoming else [
            dict(item_code=RAW, qty=qty, s_warehouse=wh["raw"])]
    return _submit(erp, "Stock Entry", {KEY: PLANT, "company": COMPANY, "stock_entry_type": purpose,
                                         "purpose": purpose, "items": rows})["name"]


def issue(erp, data, qty=1):
    return _stock(erp, data, qty, incoming=False)


def _buy(data):
    return {KEY: PLANT, "company": COMPANY, "supplier": data["supplier"], "currency": data["currency"],
            "conversion_rate": 1, "buying_price_list": data["buying_price_list"],
            "price_list_currency": data["currency"], "plc_conversion_rate": 1}


def _purchase(erp, data, anchor):
    future = (anchor.date() + timedelta(days=1)).isoformat()
    line = dict(item_code=RAW, qty=2, uom="Nos", stock_uom="Nos", conversion_factor=1, rate=1,
                schedule_date=future, warehouse=data["warehouses"]["raw"])
    return _submit(erp, "Purchase Order", {**_buy(data), "schedule_date": future, "items": [line]})["name"]


def receipt(erp, data):
    order = erp.document("GET", "Purchase Order", data["po"])
    row, = order["items"]
    qty = row["qty"] - row["received_qty"]
    line = dict(item_code=RAW, qty=qty, received_qty=qty, uom="Nos", stock_uom="Nos", conversion_factor=1,
                rate=row["rate"], warehouse=row["warehouse"], purchase_order=order["name"],
                purchase_order_item=row["name"])
    return _submit(erp, "Purchase Receipt", {**_buy(data), "items": [line]})["name"]


def _order(erp, data, anchor, index):
    wh = data["warehouses"]
    namespace = PLANT if index < 3 else PLANT + ".external"
    # A REST insert does not run the Desk form's BOM expansion callback.
    rows = erp.document("GET", "BOM", data["bom"])["operations"]
    operations = [{key: row.get(key) for key in ("operation", "workstation_type", "time_in_mins", "sequence_id",
                                                  "batch_size", "hour_rate", "fixed_time")} for row in rows]
    payload = dict(company=COMPANY, production_item=PRODUCT, bom_no=data["bom"], qty=1, operations=operations,
                   custom_iuos_plant_namespace=namespace, custom_iuos_external_id=f"D3-WO-{index}",
                   custom_iuos_due_s=index * 3600, planned_start_date=anchor.strftime("%Y-%m-%d %H:%M:%S"),
                   expected_delivery_date=anchor.date().isoformat(), transfer_material_against="Work Order",
                   source_warehouse=wh["raw"], wip_warehouse=wh["wip"], fg_warehouse=wh["fg"], reserve_stock=0)
    name = _submit(erp, "Work Order", payload)["name"]
    cards = erp.list("Job Card", ["name", "operation"], [("work_order", "=", name), ("docstatus", "=", 0)])
    if sorted(r["operation"] for r in cards) != list(STEPS):
        raise RuntimeError(f"Unexpected Job Cards for {name}")
    return name


def seed(erp, anchor):
    _schema(erp)
    reset(erp)
    data = _masters(erp)
    data["opening"] = _stock(erp, data, 2, incoming=True)
    data["bom"] = _bom(erp)
    data["po"] = _purchase(erp, data, anchor)
    data["external"] = _order(erp, data, anchor, 3)
    data["orders"] = [_order(erp, data, anchor, i) for i in (1, 2)]
    return data


def _retire(erp, kind, row):
    if row["docstatus"] == 1:
        erp.request("POST", "/api/method/frappe.client.cancel", body={"doctype": kind, "name": row["name"]})
    elif row["docstatus"] == 0:
        erp.request("DELETE", erp_path(kind, row["name"]))


def _check_bins(erp):
    filters = [("company", "=", COMPANY), ("warehouse_name", "in", ["D3-" + key for key in WAREHOUSES])]
    names = [row["name"] for row in erp.list("Warehouse", ["name"], filters)]
    if not names:
        return
    fields = ["actual_qty", "ordered_qty", "reserved_qty_for_production", "planned_qty"]
    filters = [("warehouse", "in", names), ("item_code", "in", [RAW, PRODUCT])]
    for row in erp.list("Bin", ["warehouse", "item_code", *fields], filters):
        if any(float(row[key] or 0) for key in fields):
            raise RuntimeError(f"Validation stock or reservations remain after reversal: {row}")


def reset(erp):
    """Cancel only the isolated fixtures. Submitted ledger history remains auditable."""
    for kind in ("Work Order", "Stock Entry", "Purchase Receipt", "Purchase Order"):
        namespaces = [PLANT, PLANT + ".external"] if kind == "Work Order" else [PLANT]
        filters = [(KEY, "in", namespaces), ("company", "=", COMPANY), ("docstatus", "<", 2)]
        rows = list(erp.list(kind, ["name", "creation", "docstatus", KEY], filters))
        for row in sorted(rows, key=lambda r: r["creation"], reverse=True):
            if row[KEY] not in namespaces:
                raise ValueError("Unexpected document outside validation scope")
            if kind == "Work Order":
                cards = list(erp.list("Job Card", ["name", "docstatus", "operation", "work_order"],
                                      [("work_order", "=", row["name"]), ("docstatus", "<", 2)]))
                for card in sorted(cards, key=lambda r: r["operation"], reverse=True):
                    if card["work_order"] != row["name"]:
                        raise ValueError("Unexpected Job Card work order")
                    _retire(erp, "Job Card", card)
            _retire(erp, kind, row)
        if rows and list(erp.list(kind, ["name"], filters)):
            raise RuntimeError(f"Validation reset left active {kind} documents")
    _check_bins(erp)


def seed_plant(erp, aps, project, anchor):
    reset_schedule(aps, PLANT)
    data = seed(erp, anchor)
    routing = dict(zip(STEPS, zip(ROLES, (75, 90), strict=True), strict=True))
    stations = dict(zip(STATIONS, ROLES, strict=True))
    seed_schedule(aps, project, PLANT, stations, routing, dict.fromkeys(data["orders"], 1),
                  anchor + timedelta(hours=8))
    return data


def reset_plant(erp, aps):
    try:
        reset_schedule(aps, PLANT)
    finally:
        reset(erp)


def main():
    """Run 'python -m deploy.bootstrap.seed_discrete seed|reset' from the project root."""
    import argparse
    from datetime import UTC, datetime
    import json
    from pathlib import Path

    from iuos.adapters.shift_erp import erp_client
    from .seed_config import load_seed_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("seed", "reset"))
    parser.add_argument("--config", type=Path, default=Path("iuos.toml"))
    options = parser.parse_args()
    config, credentials = load_seed_config(options.config)
    if config["runtime"].get("compose_project") != "iuos-auto-validation":
        raise SystemExit("Only the dedicated validation stack is supported.")
    erp = erp_client(config["erpnext"], credentials["erpnext"])
    if options.action == "seed":
        anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        data = seed_plant(erp, credentials["frepple"], config["runtime"]["compose_project"], anchor)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        reset_plant(erp, credentials["frepple"])
        print(f"Cancelled validation transactions for {PLANT}.")


if __name__ == "__main__":
    main()
