"""Own a two-unit PO, one receipt and a one-unit transfer in the local discrete fixture."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from deploy.bootstrap import seed_discrete as d


ALT = "D3-other - IUOS"
PRIMARY = "D3-raw - IUOS"
WIP = "D3-wip - IUOS"


def submit(test, kind, body):
    erp = test.erp
    body = {**body, d.KEY:test.plant}
    row = erp.request("POST","/api/resource/"+quote(kind,safe=""),body=body)["data"]
    key = row["name"]
    def cancel():
        doc = erp.document("GET",kind,key)
        test.assertEqual(doc[d.KEY],test.plant)
        if doc["docstatus"]==1:
            erp.request("POST","/api/method/frappe.client.cancel",body={"doctype":kind,"name":key})
        elif doc["docstatus"]==0:
            erp.request("DELETE","/api/resource/"+quote(kind,safe="")+"/"+quote(key,safe=""))
    test.addCleanup(cancel)
    return erp.document("PUT",kind,key,{"docstatus":1,"modified":row["modified"]})


def multiwarehouse(test, config, order):
    test.assertEqual(config.raw_config["runtime"]["compose_project"],"iuos-auto-validation")
    test.assertEqual(test.plant,"plant.default.discrete")
    erp = test.erp
    src = erp.document("GET","Work Order",order)
    test.assertEqual(src["source_warehouse"],ALT)
    test.assertTrue(src["custom_iuos_external_id"].startswith("T1-"))
    money = erp.document("GET","Company",d.COMPANY)["default_currency"]
    base = d._buy(dict(supplier=d.SUPPLIER,currency=money,buying_price_list="D3 Buying"))
    date = (datetime.now(UTC).date()+timedelta(days=1)).isoformat()
    line = dict(item_code=d.RAW,uom="Nos",stock_uom="Nos",conversion_factor=1,rate=1,warehouse=ALT)
    po = submit(test,"Purchase Order",dict(base,schedule_date=date,items=[dict(line,qty=2,schedule_date=date)]))
    item, = po["items"]
    submit(test,"Purchase Receipt",dict(base,items=[dict(line,qty=1,received_qty=1,purchase_order=po["name"],
                                                         purchase_order_item=item["name"])]))
    path = "/api/method/erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry"
    transfer = erp.request("POST",path,body=dict(work_order_id=order,purpose="Material Transfer for Manufacture",
                                                qty=1))["message"]
    moved, = transfer["items"]
    test.assertEqual((moved["s_warehouse"],moved["t_warehouse"],moved["qty"]),(ALT,WIP,1))
    submit(test,"Stock Entry",transfer)
    raw = config.raw_config
    return replace(config,raw_config={**raw,"inventory":{**raw["inventory"],"source_warehouses":[PRIMARY,ALT]}}),po["name"]


def evidence(test, snapshot, order, po):
    supplies = snapshot["materials"]["supplies"]
    arrivals = [r for r in supplies if r["source_doc"]==po]
    test.assertEqual([(r["warehouse_id"],r["on_hand"],r["incoming_quantity"]) for r in arrivals],[(ALT,0,1)])
    requirements = snapshot["materials"]["requirements"]
    row, = [r for r in requirements if r.get("order_id")==order]
    test.assertEqual((row["allowed_warehouse_ids"],row["gross_quantity"],row["satisfied_quantity"],row["quantity"]),
                     ([ALT],1,1,0))
    sid = row["wip_claims"][0]["supply_id"]
    balance, = [r for r in supplies if r["supply_id"]==sid]
    test.assertEqual((balance["warehouse_id"],balance["warehouse_kind"],balance["issued_unconsumed"],balance["available"]),
                     (WIP,"wip",1,0))
    test.assertTrue(any(r["allowed_warehouse_ids"]==[PRIMARY] for r in requirements))
    return dict(outstanding_po=arrivals, demand=row, wip=balance)

