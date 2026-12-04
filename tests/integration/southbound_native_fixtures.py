"""Create uniquely owned validation documents. Never reset an existing plant or post stock."""

from datetime import UTC, datetime, timedelta
from urllib.parse import quote
from uuid import uuid4

from deploy.bootstrap import seed_discrete as d
from deploy.bootstrap.seed_automotive_erp import _sales_item
from deploy.bootstrap.seed_automotive_frepple import _dispatch_rows
from iuos.adapters.shift_erp import ORDER, read_erp_shift
from iuos.adapters.shift_frepple import read_shift_frepple


def insert_erp(test, kind, body, *, submit=False):
    erp = test.erp
    doc = erp.request("POST", "/api/resource/" + quote(kind, safe=""), body=body)["data"]
    test.addCleanup(retire_owned, erp, kind, doc["name"])
    if submit:
        doc = erp.document("PUT", kind, doc["name"], {"docstatus": 1, "modified": doc["modified"]})
    return doc


def retire_owned(erp, kind, key):
    if kind == "Work Order":
        for row in list(erp.list("Job Card", ["name"], [("work_order", "=", key)])):
            retire_owned(erp, "Job Card", row["name"])
    doc = erp.document("GET", kind, key)
    if doc["docstatus"] == 1:
        erp.request("POST", "/api/method/frappe.client.cancel", body={"doctype": kind, "name": key})
    elif doc["docstatus"] == 0:
        erp.request("DELETE", "/api/resource/" + quote(kind, safe="") + "/" + quote(key, safe=""))
    # A cancelled stock movement may legally reference the historical Work Order and BOM.
    if list(erp.list(kind, ["name"], [("name", "=", key), ("docstatus", "<", 2)])):
        raise AssertionError(f"Active fixture remained in ERPNext: {kind} {key}")



def insert_aps(test, model, row, *, identity="name"):
    aps = test.aps
    base = f"/api/input/{model}/"
    # POST in frePPLe may update on collision. Check the exact natural key first.
    match = {identity: row[identity]} if identity in row else {k: row[k] for k in ("operation", "resource")}
    def stored():
        return [r for r in aps.rows(model, match) if all(r[k] == v for k, v in match.items())]
    test.assertFalse(stored(), match)
    aps.request("POST", base, body=[row])
    def remove():
        for r in stored():
            aps.request("DELETE", base + quote(str(r[identity]), safe="") + "/")
        test.assertFalse(stored(), match)
    test.addCleanup(remove)
    test.assertEqual(len(stored()), 1, match)


def demand(test, order, item, due):
    plant = test.plant
    insert_aps(test, "demand", dict(name=f"{plant}:{order}", item=f"{plant}:{item}", customer=plant,
                                    location=plant, status="open", quantity=1, due=due))


def automotive_order(test):
    plant, erp = test.plant, test.erp
    scene = read_erp_shift(erp, plant)
    lines = read_shift_frepple(test.credentials["frepple"], {"plant_namespace": plant})["lines"]
    sample = next(row for row in scene["vehicles"] if row["initial"] == "raw")
    key = "T1-" + uuid4().hex[:12]
    vehicle = {**sample, "order": key, "id": key + "-U"}
    master = next(erp.list(ORDER, ["name"], [("custom_iuos_plant_namespace", "=", plant)]))
    master = erp.document("GET", ORDER, master["name"])
    fields = ("company", "customer", "currency", "conversion_rate", "selling_price_list", "price_list_currency",
              "plc_conversion_rate", "transaction_date", "order_type", "set_warehouse", "delivery_date")
    insert_erp(test, ORDER, {**{k: master[k] for k in fields}, "reserve_stock": 0, "ignore_pricing_rule": 1,
                             "custom_iuos_order_id": key, "custom_iuos_plant_namespace": plant,
                             "custom_iuos_seed_key": plant + ":" + key, "custom_iuos_due_s": scene["horizon_s"],
                             "items": [_sales_item(plant, vehicle, master["delivery_date"], master["set_warehouse"])]})
    operations, loads = _dispatch_rows(plant, lines, [vehicle])
    for row in operations:
        insert_aps(test, "operation", row)
    for row in loads:
        insert_aps(test, "operationresource", row, identity="id")
    demand(test, key, "vehicle", master["delivery_date"] + "T23:59:59+00:00")
    return key


def discrete_order(test):
    """Put the input requirement on the second operation so the first start needs no stock posting."""
    erp = test.erp
    orig, = erp.list("BOM", ["name"], [("item", "=", d.PRODUCT), ("is_default", "=", 1), ("docstatus", "=", 1)])
    master = erp.document("GET", "BOM", orig["name"])
    fields = ("operation", "description", "workstation_type", "time_in_mins", "fixed_time", "sequence_id")
    ops = [{k: r[k] for k in fields} for r in master["operations"]]
    item = dict(item_code=d.RAW, qty=1, uom="Nos", stock_uom="Nos", rate=1, operation=ops[1]["operation"])
    bom = insert_erp(test, "BOM", dict(item=d.PRODUCT, company=d.COMPANY, quantity=1, with_operations=1,
                                      is_active=1, is_default=0, operations=ops, items=[item]), submit=True)
    anchor = (datetime.now(UTC) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    data = dict(company=d.COMPANY, production_item=d.PRODUCT, bom_no=bom["name"], qty=1, operations=ops,
                planned_start_date=anchor.strftime("%Y-%m-%d %H:%M:%S"), expected_delivery_date=anchor.date().isoformat(),
                custom_iuos_plant_namespace=test.plant, custom_iuos_external_id="T1-" + uuid4().hex,
                custom_iuos_due_s=28800, transfer_material_against="Work Order", reserve_stock=0,
                source_warehouse="D3-raw - IUOS", wip_warehouse="D3-wip - IUOS", fg_warehouse="D3-fg - IUOS")
    order = insert_erp(test, "Work Order", data, submit=True)["name"]
    demand(test, order, "product", (anchor + timedelta(hours=8)).isoformat())
    card, = erp.list("Job Card", ["name", "modified"], [("work_order", "=", order), ("operation", "=", d.STEPS[0])])
    # The fixture prepares a Job Card only. No PLC command or stock movement is issued.
    card = erp.document("PUT", "Job Card", card["name"], {**card, "workstation": "D3-M1b",
                                                          "custom_iuos_process_version": bom["name"]})
    reply = erp.request("POST", "/api/method/iuos_mes.job_card.transition", body=dict(name=card["name"],
                        modified=card["modified"], action="start", occurred_at=(anchor + timedelta(hours=12)).isoformat()))
    test.assertTrue(reply["message"]["actual_start_date"] or reply["message"]["time_logs"])
    # A separate unstarted order can use the available primary station without scheduling
    # a successor ahead of the first order's in-progress operation.
    new = insert_erp(test, "Work Order", {**data, "source_warehouse": "D3-other - IUOS", "custom_iuos_external_id": "T1-" + uuid4().hex}, submit=True)
    demand(test, new["name"], "product", (anchor + timedelta(hours=8)).isoformat())
    return new["name"]
