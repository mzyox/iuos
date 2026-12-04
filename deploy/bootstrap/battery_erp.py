"""Seed submitted battery BOM, orders, inventory and procurement using Frappe REST."""

from datetime import timedelta
import json

from .seed_discrete import KEY, _retire, _schema, _submit
from .seed_stack import erp_ensure


def _scope(erp, scenario):
    if erp.base_url != "http://127.0.0.1:38080" or scenario["plant_namespace"] != "plant.default.battery":
        raise ValueError("Expected battery fixtures on the dedicated ERPNext validation site")


def _masters(erp, s):
    company = s["company"]
    currency = erp.document("GET", "Company", company)["default_currency"]
    wh = {key: erp_ensure(erp, "Warehouse", {"warehouse_name": name, "company": company}, is_group=0)["name"]
          for key, name in s["warehouses"].items()}
    if [wh["raw"]] != s["inventory"]["source_warehouses"] or wh["wip"] != s["inventory"]["wip_warehouse"]:
        raise ValueError("Battery inventory configuration differs from ERPNext warehouses")
    for item in [s["product"], *(row["item"] for row in s["materials"])]:
        erp_ensure(erp, "Item", {"item_code": item}, item_name=item, item_group="All Item Groups",
                   stock_uom="Nos", is_stock_item=1, valuation_rate=1, is_purchase_item=1)
    for role in sorted({r["role"] for r in s["resources"]}):
        erp_ensure(erp, "Workstation Type", {"name": role}, workstation_type=role)
    for r in s["resources"]:
        doc = erp_ensure(erp, "Workstation", {"workstation_name": r["resource_id"]},
                         workstation_type=r["role"], production_capacity=1)
        if (doc["name"], doc["workstation_type"], doc["production_capacity"]) != (r["resource_id"], r["role"], 1):
            raise ValueError(f"Incompatible workstation {r['resource_id']}")
    for op in s["operations"]:
        erp_ensure(erp, "Operation", {"name": op["id"]})
    supplier = erp_ensure(erp, "Supplier", {"supplier_name": "B5-Supplier"}, supplier_type="Company",
                          supplier_group="Raw Material", default_currency=currency)
    prices = erp_ensure(erp, "Price List", {"price_list_name": "B5-Buying"}, currency=currency,
                        buying=1, selling=0, enabled=1)
    return dict(company=company, warehouses=wh, product=s["product"], resources=[r["resource_id"] for r in s["resources"]],
                operations=[r["id"] for r in s["operations"]], supplier=supplier["name"],
                buying_price_list=prices["name"], currency=currency)


def _bom(erp, s):
    ops = [dict(operation=r["id"], description=r["skill"], workstation_type=r["role"], fixed_time=1,
                sequence_id=r["sequence_id"], time_in_mins=r["duration_s"] / 60,
                custom_iuos_parameters=json.dumps(r.get("parameters", {}))) for r in s["operations"]]
    indexes = {row["operation"]: i for i, row in enumerate(ops, 1)}
    items = [dict(item_code=r["item"], qty=r["quantity"], uom="Nos", stock_uom="Nos", rate=1,
                  operation=r["operation"], operation_row_id=indexes[r["operation"]]) for r in s["materials"]]
    payload = {KEY: s["plant_namespace"], "item": s["product"], "company": s["company"], "quantity": 1,
               "with_operations": 1, "is_active": 1, "operations": ops, "items": items}
    doc = _submit(erp, "BOM", payload)
    if doc.get(KEY) != s["plant_namespace"] or [op["sequence_id"] for op in doc["operations"]] != [
            op["sequence_id"] for op in ops]:
        raise ValueError("ERPNext BOM changed the battery namespace or sequence groups")
    return doc


def _order(erp, data, s, anchor, bom, spec, plant):
    # v16 Work Orders require groups starting at one and incrementing by one.
    # BOM sequence IDs remain the source of the topology, including duplicate groups.
    groups = {group: i for i, group in enumerate(sorted({r["sequence_id"] for r in bom["operations"]}), 1)}
    ops = [{**{k: row.get(k) for k in ("operation", "workstation_type", "time_in_mins", "batch_size",
                                         "hour_rate", "fixed_time")}, "sequence_id": groups[row["sequence_id"]]}
           for row in bom["operations"]]
    wh = data["warehouses"]
    payload = dict(company=s["company"], production_item=s["product"], bom_no=bom["name"], qty=1, operations=ops,
                   custom_iuos_plant_namespace=plant, custom_iuos_external_id=spec["external_id"],
                   custom_iuos_due_s=spec["due_s"], planned_start_date=anchor.strftime("%Y-%m-%d %H:%M:%S"),
                   expected_delivery_date=(anchor + timedelta(seconds=spec["due_s"])).date().isoformat(),
                   transfer_material_against="Work Order", source_warehouse=wh["raw"], wip_warehouse=wh["wip"],
                   fg_warehouse=wh["fg"], reserve_stock=0)
    doc = _submit(erp, "Work Order", payload)
    name = doc["name"]
    cards = erp.list("Job Card", ["operation", "sequence_id"], [("work_order", "=", name), ("docstatus", "=", 0)])
    if sorted((r["operation"], r["sequence_id"]) for r in cards) != sorted((r["operation"], r["sequence_id"]) for r in ops):
        raise RuntimeError(f"Job Card route mismatch for {name}")
    return name


def _buy(s, data):
    return {KEY: s["plant_namespace"], "company": s["company"], "supplier": data["supplier"],
            "currency": data["currency"], "conversion_rate": 1, "buying_price_list": data["buying_price_list"],
            "price_list_currency": data["currency"], "plc_conversion_rate": 1}


def seed(erp, s, anchor):
    _scope(erp, s)
    erp_ensure(erp, "Custom Field", {"dt": "BOM Operation", "fieldname": "custom_iuos_parameters"},
               label="IUOS Parameters", fieldtype="Small Text", no_copy=1)
    reset(erp, s)
    data = _masters(erp, s)
    lines = [dict(item_code=r["item"], qty=r["quantity"], t_warehouse=data["warehouses"][r["warehouse"]],
                  basic_rate=1) for r in s["opening_stock"]]
    data["opening"] = _submit(erp, "Stock Entry", {KEY: s["plant_namespace"], "company": s["company"],
                              "stock_entry_type": "Material Receipt", "items": lines})["name"]
    bom = _bom(erp, s)
    data["bom"] = bom["name"]
    purchase = s["purchase"]
    arrival = (anchor + timedelta(days=purchase["arrival_day"])).date().isoformat()
    line = dict(item_code=purchase["item"], qty=purchase["quantity"], uom="Nos", stock_uom="Nos",
                conversion_factor=1, rate=1, schedule_date=arrival, warehouse=data["warehouses"][purchase["warehouse"]])
    data["po"] = _submit(erp, "Purchase Order", {**_buy(s, data), "schedule_date": arrival, "items": [line]})["name"]
    plant = s["plant_namespace"]
    data["external"] = _order(erp, data, s, anchor, bom, s["external_order"], plant + ".external")
    data["orders"] = [_order(erp, data, s, anchor, bom, spec, plant) for spec in s["orders"]]
    return data


def receive(erp, s, data):
    _scope(erp, s)
    doc = erp.document("GET", "Purchase Order", data["po"])
    row, = doc["items"]
    p = s["purchase"]
    if (doc.get(KEY), doc["docstatus"], doc["company"], row["item_code"], row["warehouse"], row["qty"]) != (
            s["plant_namespace"], 1, s["company"], p["item"], data["warehouses"][p["warehouse"]], p["quantity"]):
        raise ValueError("Unexpected Purchase Order for the battery receipt")
    if row["received_qty"]:
        raise ValueError("Battery Purchase Order already received in whole or part")
    line = dict(item_code=row["item_code"], qty=row["qty"], received_qty=row["qty"], uom=row["uom"],
                stock_uom=row["stock_uom"], conversion_factor=row["conversion_factor"], rate=row["rate"],
                warehouse=row["warehouse"], purchase_order=doc["name"], purchase_order_item=row["name"])
    return _submit(erp, "Purchase Receipt", {**_buy(s, data), "items": [line]})["name"]


def check_bins(erp, s):
    wh = [r["name"] for r in erp.list("Warehouse", ["name"], [("company", "=", s["company"]),
          ("warehouse_name", "in", list(s["warehouses"].values()))])]
    if not wh:
        return
    fields = ["actual_qty", "ordered_qty", "planned_qty", "reserved_qty_for_production", "reserved_stock"]
    for row in erp.list("Bin", ["item_code", "warehouse", *fields], [("warehouse", "in", wh)]):
        if any(float(row.get(field) or 0) for field in fields):
            raise RuntimeError(f"Battery stock or reservations remain after reversal: {row}")


def reset(erp, s):
    _scope(erp, s)
    plant = s["plant_namespace"]
    _schema(erp)
    erp_ensure(erp, "Custom Field", {"dt": "BOM", "fieldname": KEY}, label="IUOS Plant Namespace",
               fieldtype="Data", no_copy=1)
    for kind in ("Work Order", "Purchase Receipt", "Stock Entry", "Purchase Order", "BOM"):
        scopes = [plant, plant + ".external"] if kind == "Work Order" else [plant]
        filters = [(KEY, "in", scopes), ("company", "=", s["company"]), ("docstatus", "<", 2)]
        fields = ["name", "creation", "docstatus", KEY]
        if kind == "BOM":
            filters.append(("item", "=", s["product"]))
            fields.append("item")
        rows = sorted(erp.list(kind, fields, filters), key=lambda row: row["creation"], reverse=True)
        for row in rows:
            if row[KEY] not in scopes or (kind == "BOM" and row["item"] != s["product"]):
                raise ValueError("ERPNext returned an unscoped document during reset")
            if kind == "Work Order":
                cards = erp.list("Job Card", ["work_order", "name", "docstatus", "sequence_id"],
                                 [("work_order", "=", row["name"]), ("docstatus", "<", 2)])
                for card in sorted(cards, key=lambda card: card["sequence_id"], reverse=True):
                    if card["work_order"] != row["name"]:
                        raise ValueError("Unexpected battery Job Card owner")
                    _retire(erp, "Job Card", card)
            _retire(erp, kind, row)
        if list(erp.list(kind, ["name"], filters)):
            raise RuntimeError(f"Active battery {kind} records remain after reversal")
    check_bins(erp, s)
