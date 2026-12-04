"""Opt-in isolated ERPNext v16 Work Order with one posted batch and native SRE."""

import json
import os
from unittest import TestCase, skipUnless

from iuos.adapters.erpnext_reservation import ERPNextReservationAdapter
from tests.fakes.assembly_site import catalog
from tests.integration.prereq_audit import verify_erp_ledger
from tests.integration.native_rework_site import isolated_call, isolated_erp
from tests.integration.test_native_mes_binding import PREPARE


SETUP = """
from datetime import timedelta
from frappe.utils import now_datetime
from iuos_mes import reservation_authority as authority

frappe.set_user("Administrator")
frappe.conf.iuos_reservation_plants = ["plant"]
so = frappe.get_doc("Sales Order", data["sales_order"])
line, = so.get("items")
settings = frappe.get_single("Stock Settings")
activation, = [f.fieldname for f in settings.meta.fields if f.label == "Activate Serial / Batch No for Item"]
settings.set(activation, 1)
settings.enable_stock_reservation = 1
settings.auto_reserve_stock = 0
settings.allow_partial_reservation = 0
settings.use_serial_batch_fields = 1
settings.save()
frappe.db.commit()

def create(kind, *, set_name=None, **fields):
    return frappe.get_doc(dict(doctype=kind, **fields)).insert(set_name=set_name)

wh = create("Warehouse", warehouse_name="IUOS Source", company=so.company, is_group=0)
wip = create("Warehouse", warehouse_name="IUOS WIP", company=so.company, is_group=0)
raw = create("Item", item_code="IUOS-BATCH-RAW", item_name="IUOS batch raw material",
             item_group="All Item Groups", stock_uom="Nos", is_stock_item=1,
             has_batch_no=1, create_new_batch=0, valuation_rate=1)
operations = job_operations() if data["job_cards"] else []
bom = create("BOM", item=line.item_code, company=so.company, quantity=1, is_active=1,
             with_operations=int(bool(operations)), operations=operations,
             items=[dict(item_code=raw.name, qty=1, uom="Nos", stock_uom="Nos", rate=1,
                         operation="marriage" if operations else None)])
bom.submit()
# Submit before goods receipt. ERPNext must not silently preselect another batch.
wo = create("Work Order", company=so.company, production_item=line.item_code, qty=1,
            set_name="O" if operations else None, operations=operations,
            bom_no=bom.name, sales_order=so.name, sales_order_item=line.name,
            planned_start_date=now_datetime().replace(microsecond=0), transfer_material_against="Work Order",
            source_warehouse=wh.name, wip_warehouse=wip.name, fg_warehouse=line.warehouse,
            custom_iuos_plant_namespace="plant", custom_iuos_external_id="SRE-WO", reserve_stock=1)
wo.submit()
wo.reload()
if operations:
    configure_cards(wo)
component, = wo.required_items
batch = create("Batch", batch_id="IUOS-LOT-ONE", item=raw.name)
# Make the receipt unambiguously historical at the first time-filtered stock query.
received = (now_datetime() - timedelta(hours=1)).replace(microsecond=0)
receipt = create("Stock Entry", company=so.company, stock_entry_type="Material Receipt",
                 set_posting_time=1, posting_date=str(received.date()), posting_time=str(received.time()),
                 items=[dict(item_code=raw.name, qty=1, basic_rate=1, t_warehouse=wh.name,
                             use_serial_batch_fields=1, batch_no=batch.name)])
receipt.submit()
frappe.db.commit()
ledger, = frappe.db.sql("select timestamp(posting_date,posting_time),actual_qty from `tabStock Ledger Entry` "
                        "where voucher_no=%s and item_code=%s", (receipt.name, raw.name))
if ledger[0] != received or ledger[0] >= now_datetime() or ledger[1] != 1:
    raise ValueError(f"Expected historical receipt {received}, got {ledger}, observed at {now_datetime()}")
value = dict(order_id="O", unit_id="P", operation_id="marriage", operation_instance_id="marriage/P",
             visit_index=1, route_version="r", demand_id="need-1", quantity=1,
             material_row_id=component.name, material_id=raw.name, warehouse_id=wh.name,
             lot_id=batch.name, stock_uom=raw.stock_uom)
authority.provision("plant", [dict(work_order=wo.name, sales_order=so.name, value=value)])
actor = create("User", email="sre-validation@example.invalid", first_name="Stock validation",
               send_welcome_email=0, roles=[{"role": "Stock Manager"}])
frappe.db.commit()
for doc, permission, role in ((wo, "write", "Manufacturing User"), (so, "read", "Sales User"), (batch, "read", "Stock User")):
    if not frappe.has_permission(doc.doctype, ptype=permission, doc=doc, user=actor.name):
        actor.add_roles(role)
        frappe.db.commit()
    if doc.doctype == "Batch" and not frappe.has_permission("Batch", ptype="read", doc=doc, user=actor.name):
        from frappe.share import add
        add("Batch", doc.name, actor.name, read=1, write=0, share=0)
        frappe.db.commit()
    if not frappe.has_permission(doc.doctype, ptype=permission, doc=doc, user=actor.name):
        raise ValueError("Missing required " + doc.doctype + " " + permission + " permission")
print("IUOS_SRE=" + json.dumps(value))
"""

DENIED = """
from iuos_mes import reservation_authority as authority
for actor, enabled in (("binding-validation@example.invalid", ["plant"]), ("sre-validation@example.invalid", [])):
    frappe.set_user(actor)
    frappe.conf.iuos_reservation_plants = enabled
    try:
        authority.commit(data)
    except frappe.PermissionError:
        continue
    raise AssertionError("Unexpected reservation permission")
"""


WORKER = """
from iuos_mes import reservation_authority as authority
frappe.set_user("sre-validation@example.invalid")
roles = set(frappe.get_roles())
if "Stock Manager" not in roles or "System Manager" in roles or frappe.session.user == "Administrator":
    raise ValueError("Expected scoped stock operator")
frappe.conf.iuos_reservation_plants = ["plant"]
commands = {"snapshot": authority.snapshot, "commit": authority.commit,
            "lookup": authority.lookup, "compensate": authority.compensate}
try:
    result = commands[data["action"]](*data["args"])
except ValueError as exc:
    if "entire posted batch" in str(exc):
        from iuos_mes import reservation_store, reservation_native as n
        lot = reservation_store.rows("plant")[0]["value"]
        args = dict(item_code=lot["material_id"], warehouse=lot["warehouse_id"], batch_no=lot["lot_id"])
        args["posting_datetime"] = n.now_datetime()
        observed = [n.get_batch_qty(**args, ignore_reserved_stock=mode) for mode in (True, False)]
        posting = frappe.db.sql("select posting_date, posting_time, actual_qty from `tabStock Ledger Entry` where item_code=%s",
                                 (lot["material_id"],))
        raise RuntimeError(f"Physical batch observations {observed}, ledger {posting}, time {args['posting_datetime']}") from exc
    raise
print("IUOS_SRE=" + json.dumps(result, allow_nan=False))
"""


def _result(stdout):
    line, = [r for r in stdout.decode().splitlines() if r.startswith("IUOS_SRE=")]
    return json.loads(line.partition("=")[2])


def setup_reservation(backend, sales_order, *, job_cards=False):
    from tests.integration.prereq_job_cards import ROUTING
    data = dict(sales_order=sales_order, job_cards=job_cards)
    return _result(isolated_call(backend, (ROUTING if job_cards else "") + SETUP, data=data))


class CloneReservationGateway:
    def __init__(self, backend):
        self.backend = backend

    def _call(self, action, *args):
        try:
            return _result(isolated_call(self.backend, WORKER, data=dict(action=action, args=args)))
        except RuntimeError as exc:
            # Keep the original failure visible locally even when the workstation redacts an HTTP error.
            last = str(exc).strip().splitlines()[-1]
            known = ("RuntimeError: Physical batch observations", "ValueError: Only one entire posted batch",
                     "ValueError: Ambiguous or competing batch", "ValueError: Ineligible or started Work Order")
            print("SRE probe", action, last if last.startswith(known) else last.partition(":")[0][:50], flush=True)
            raise

    def snapshot(self, plant):
        return self._call("snapshot", plant)

    def lookup(self, plant, key):
        return self._call("lookup", plant, key)

    def commit(self, request):
        return self._call("commit", request)

    def compensate(self, plant, original, key):
        return self._call("compensate", plant, original, key)


@skipUnless(os.environ.get("IUOS_RUN_ISOLATED_SRE") == "1", "isolated SRE probe disabled")
class NativeSRE(TestCase):
    def test_physical_batch_receipt_retry_and_release(self):
        with isolated_erp(with_backend=True) as (_, backend):
            source = PREPARE + '\nprint("IUOS_SRE=" + json.dumps(order.name))'
            so = _result(isolated_call(backend, source, data=catalog()))
            value = setup_reservation(backend, so)
            client = ERPNextReservationAdapter("plant", CloneReservationGateway(backend))
            before = client.snapshot()
            key, = before["lots"]
            self.assertEqual(before["lots"][key], dict(on_hand=1, available=1, reserved=0, blocked=0))
            request = dict(plant_namespace="plant", idempotency_key="reserve", snapshot_id="cut",
                           expected_revisions=before["revisions"], target="inventory_reservation", payload=value)
            isolated_call(backend, DENIED, data=request)
            self.assertIsNone(client.lookup("reserve"))
            self.assertEqual(client.snapshot(), before)
            reply = client.commit(request)
            self.assertEqual(reply["actor"], "sre-validation@example.invalid")
            self.assertTrue(reply["created"])
            self.assertEqual(reply, client.commit(request))
            state = client.readback(reply)
            self.assertEqual(state["lots"][key], dict(on_hand=1, available=0, reserved=1, blocked=0))
            fact, = state["inventory_reservations"]
            self.assertEqual(fact["reservation_id"], reply["reservation_id"])
            undo = client.compensate("reserve", "undo")
            self.assertEqual(undo["actor"], "sre-validation@example.invalid")
            self.assertEqual(undo, client.compensate("reserve", "undo"))
            restored = client.readback(undo)
            self.assertEqual(restored["lots"], before["lots"])
            self.assertFalse(restored["inventory_reservations"])
            self.assertNotEqual(restored["revisions"], before["revisions"])
            adopted, restored_claim, again = self._reuse_and_drift(backend, client, request)
            verify_erp_ledger(self, backend, "sre", [reply, undo, adopted, restored_claim, again],
                              material_row=value["material_row_id"],
                              cancelled=(reply["reservation_id"], adopted["reservation_id"]))

    def _reuse_and_drift(self, backend, client, request):
        # A different actor's pre-existing native SRE is evidence, never ours to cancel.
        source = """
from iuos_mes import reservation_native
frappe.set_user("Administrator")
wo = frappe.get_doc("Work Order", frappe.db.get_value("Work Order Item", data["material_row_id"], "parent"))
rid = reservation_native.change(wo, data)
print("IUOS_SRE=" + json.dumps(rid))
"""
        rid = _result(isolated_call(backend, source, data=request["payload"]))
        original = client.snapshot()
        claim = dict(request, idempotency_key="adopt", expected_revisions=original["revisions"])
        reply = client.commit(claim)
        self.assertEqual(reply["reservation_id"], rid)
        self.assertFalse(reply["created"])
        self.assertEqual(client.readback(reply)["lots"], original["lots"])
        undo = client.compensate("adopt", "restore-existing")
        fact, = client.readback(undo)["inventory_reservations"]
        self.assertEqual(fact["reservation_id"], rid)
        current = client.snapshot()
        again = client.commit(dict(request, idempotency_key="second", expected_revisions=current["revisions"]))
        with self.assertRaisesRegex(RuntimeError, "Changed or already claimed lot"):
            client.commit(dict(request, idempotency_key="duplicate", expected_revisions=again["after_revisions"]))
        self.assertIsNone(client.lookup("duplicate"))
        isolated_call(backend, """
frappe.set_user("Administrator")
sre = frappe.get_doc("Stock Reservation Entry", data)
sre.cancel()
""", data=rid)
        with self.assertRaisesRegex(RuntimeError, "Claimed native reservation disappeared|Reservation changed"):
            client.compensate("second", "stale")
        self.assertIsNone(client.lookup("stale"))
        return reply, undo, again
