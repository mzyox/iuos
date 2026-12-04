"""Independent ERP clone audit. Read native rows without calling either authority."""

from hashlib import sha256
import json

from tests.integration.native_rework_site import isolated_call


_READ = """
frappe.set_user("Administrator")
table = {"sre": "iuos_sre_event", "binding": "iuos_binding_event"}[data["kind"]]
events = frappe.db.sql("SELECT event_id, receipt FROM " + table + " WHERE plant=%s ORDER BY event_id", ("plant",))
docs = []
if data["kind"] == "sre":
    docs = frappe.db.sql("SELECT name, docstatus FROM `tabStock Reservation Entry` WHERE voucher_type='Work Order' "
                         "AND voucher_detail_no=%s ORDER BY name", (data["material_row"],))
print("IUOS_AUDIT=" + json.dumps(dict(docs=docs, events=[(k, json.loads(v)) for k,v in events])))
"""


def verify_erp_ledger(test, backend, kind, expected, *, material_row=None, cancelled=()):
    output = isolated_call(backend, _READ, data=dict(kind=kind, material_row=material_row))
    line, = [r for r in output.decode().splitlines() if r.startswith("IUOS_AUDIT=")]
    result = json.loads(line.partition("=")[2])
    test.assertEqual(result["docs"], [[key, 2] for key in sorted(cancelled)])
    test.assertEqual(len(result["events"]), len(expected))
    entries = dict(result["events"])
    if kind == "binding":
        forward, reverse = (entries[event["idempotency_key"]] for event in expected)
        test.assertEqual(forward["after"], reverse["before"])
        for name, initial in forward["before"].items():
            final = reverse["after"][name]
            test.assertEqual(final, dict(initial, version=initial["version"] + 2))
    public = {key: {k: v for k, v in value.items() if k not in ("before", "after")} for key, value in entries.items()}
    test.assertEqual(public, {event["idempotency_key"]: event for event in expected})
    for event in expected:
        if event["action"] == "compensate":
            prior = dict(result["events"])[event["reverses"]]
            test.assertEqual(prior["action"], "commit")
            test.assertEqual(prior["after_revisions"], event["before_revisions"])
    digest = sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    print("Reconciled", kind, "events", len(expected), "cancelled", len(cancelled), digest, flush=True)
