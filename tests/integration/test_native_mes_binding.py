"""Opt-in site-local assembly transactions against a disposable clone of the validation tenant."""

import json
import os
from unittest import TestCase, skipUnless

from iuos.adapters.erpnext_binding import ERPNextBindingAdapter
from tests.fakes.assembly_site import catalog, request
from tests.integration.prereq_audit import verify_erp_ledger
from tests.integration.native_rework_site import isolated_call, isolated_erp


PREPARE = """
from frappe.utils import add_days, today
from iuos_mes import assembly_authority as authority, report_locks

frappe.set_user("Administrator")
schema = frappe.get_doc("DocType", "IUOS Dispatch Execution")
existing = {f.fieldname for f in schema.fields}
for field in ("operation_instance_id", "visit_index", "route_version"):
    if field not in existing:
        schema.append("fields", dict(fieldname=field, label=field.replace("_", " ").title(),
                      fieldtype="Int" if field == "visit_index" else "Data", set_only_once=1,
                      default="1" if field == "visit_index" else None))
if len(schema.fields) != len(existing):
    schema.save()
report_locks.install()
frappe.db.commit()
source = frappe.db.sql('''SELECT so.name FROM `tabSales Order` so
    JOIN `tabSales Order Item` li ON so.name=li.parent
    WHERE so.custom_iuos_plant_namespace!='' AND li.custom_iuos_vehicle_id!=''
      AND li.qty=1 AND so.docstatus!=2 ORDER BY so.name LIMIT 1''')
if not source:
    raise ValueError("The validation clone needs an automotive one-piece Sales Order")
order = frappe.copy_doc(frappe.get_doc("Sales Order", source[0][0]))
order.custom_iuos_seed_key = "plant:binding-test"
order.custom_iuos_plant_namespace = "plant"
order.custom_iuos_order_id = "O"
order.transaction_date = today()
order.delivery_date = add_days(today(), 7)
order.set("payment_schedule", [])
line = next(item for item in order.items if item.qty == 1 and item.custom_iuos_vehicle_id)
line.custom_iuos_vehicle_id = "P"
line.delivery_date = order.delivery_date
order.set("items", [line])
order.insert()
order.submit()
actor = frappe.get_doc(dict(doctype="User", email="binding-validation@example.invalid",
                            first_name="Validation", send_welcome_email=0,
                            roles=[{"role": r} for r in ("Manufacturing Manager", "Sales User")]))
actor.insert()
frappe.db.commit()
frappe.conf.iuos_assembly_plants = ["plant"]
slots, children = data
for slot in slots:
    slot.update(sales_order=order.name, segment_id="")
authority.provision("plant", slots, children)
"""

WORKER = """
from iuos_mes import assembly_authority as authority
frappe.set_user("binding-validation@example.invalid")
frappe.conf.iuos_assembly_plants = ["plant"]
commands = {"snapshot": authority.snapshot, "commit": authority.commit,
            "lookup": authority.lookup, "compensate": authority.compensate}
result = commands[data["action"]](*data["args"])
print("IUOS_BINDING=" + json.dumps(result, ensure_ascii=True, allow_nan=False))
"""


class CloneBindingGateway:
    """Each call opens a new primary transaction. No HTTP route exists."""

    def __init__(self, backend):
        self.backend = backend

    def _call(self, action, *args):
        stdout = isolated_call(self.backend, WORKER, data=dict(action=action, args=args))
        line, = [r for r in stdout.decode().splitlines() if r.startswith("IUOS_BINDING=")]
        return json.loads(line.partition("=")[2])

    def snapshot(self, plant):
        return self._call("snapshot", plant)

    def commit(self, body):
        return self._call("commit", body)

    def lookup(self, plant, key):
        return self._call("lookup", plant, key)

    def compensate(self, plant, original, key):
        return self._call("compensate", plant, original, key)


@skipUnless(os.environ.get("IUOS_RUN_ISOLATED_MES_BINDING") == "1", "isolated MES binding probe disabled")
class NativeMESBinding(TestCase):
    def test_fresh_receipt_ownership_and_conditional_recovery(self):
        with isolated_erp(with_backend=True) as (_, backend):
            isolated_call(backend, PREPARE, data=catalog())
            client = ERPNextBindingAdapter("plant", CloneBindingGateway(backend))
            original = client.snapshot()
            body = request(original)
            first = client.commit(body)
            self.assertEqual(first["actor"], "binding-validation@example.invalid")
            self.assertEqual(first, client.commit(body))
            self.assertEqual(client.readback(first)["children"]["new"]["parent_unit_id"], "P")
            undo = client.compensate("commit-1", "undo-1")
            self.assertEqual(undo, client.compensate("commit-1", "undo-1"))
            restored = client.readback(undo)
            self.assertEqual(restored["children"], original["children"])
            self.assertNotEqual(restored["revisions"], original["revisions"])
            verify_erp_ledger(self, backend, "binding", [first, undo])
