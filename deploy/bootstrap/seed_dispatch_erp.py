"""Install an empty, plant-scoped execution DocType for approved dispatches."""

from pathlib import Path
from urllib.parse import quote

from iuos.adapters.erpnext_dispatch import DOCTYPE


def _field(name, kind="Data", **attributes):
    return {"fieldname": name, "fieldtype": kind, "label": name.replace("_", " ").title(), **attributes}


def seed_dispatch_schema(http, ensure):
    # Frappe Datetime uses the site's local clock without an offset. Preserve the
    # exact, offset-bearing planning instants across plants and timezone changes.
    clock = {"reqd": 1, "description": "ISO 8601 timestamp including seconds and UTC offset"}
    fields = [
        _field("dispatch_key", unique=1, hidden=1, set_only_once=1),
        _field("execution_id", reqd=1, set_only_once=1),
        _field("plant_namespace", reqd=1, set_only_once=1, search_index=1),
        _field("order_id", reqd=1, set_only_once=1, search_index=1, in_list_view=1),
        _field("sales_order", "Link", options="Sales Order", reqd=0, set_only_once=1),
        _field("operation_id", reqd=1, set_only_once=1, in_list_view=1),
        _field("operation_instance_id", set_only_once=1), _field("visit_index", "Int", default="1", set_only_once=1),
        _field("route_version", set_only_once=1),
        _field("unit_id", set_only_once=1),
        _field("resource_id", reqd=1, in_list_view=1),
        _field("state", reqd=1, in_list_view=1),
        _field("completed_quantity", "Int", default="0", non_negative=1),
        _field("starts_at", **clock), _field("ends_at", **clock), _field("process_version", reqd=1),
        _field("actual_starts_at", description=clock["description"]),
        _field("actual_ends_at", description=clock["description"]),
    ]
    permissions = [{"role": role, "read": 1, "create": 1, "write": 1, "delete": 1}
                   for role in ("System Manager", "Manufacturing Manager")]
    operator = {"role": "Manufacturing User", "read": 1, "write": 1, "create": 0, "delete": 0}
    permissions.append(operator)
    doc = ensure(http, "DocType", {"name": DOCTYPE}, module="Manufacturing", custom=1, track_changes=1,
                 autoname="field:dispatch_key", naming_rule="By fieldname", fields=fields, permissions=permissions)
    if not doc.get("custom") or doc.get("autoname") != "field:dispatch_key":
        raise ValueError(f"ERPNext {DOCTYPE} requires deterministic dispatch_key naming")
    current = [dict(field) for field in doc["fields"]]
    existing = {field["fieldname"]: field for field in current}
    changed = False
    for expected in fields:
        name = expected["fieldname"]
        actual = existing.get(name, {})
        if not actual and name in ("actual_starts_at", "actual_ends_at", "operation_instance_id", "visit_index", "route_version"):
            current.append(expected)
            changed = True
            continue
        if any(actual.get(key) != value for key, value in expected.items()
               if key in ("fieldtype", "options", "unique", "set_only_once")):
            raise ValueError(f"ERPNext {DOCTYPE}.{expected['fieldname']} does not match the dispatch schema")
        if name in ("sales_order", "actual_starts_at", "actual_ends_at") and actual.get("reqd"):
            actual["reqd"] = 0
            changed = True
    roles = list(doc["permissions"])
    existing_operator = next((role for role in roles if role["role"] == operator["role"]
                              and not role.get("permlevel")), None)
    if existing_operator is None:
        roles.append(operator)
        changed = True
    elif any(existing_operator.get(k) != v for k, v in operator.items()):
        existing_operator.update(operator)
        changed = True
    if changed:
        path = "/api/resource/DocType/" + quote(DOCTYPE, safe="")
        saved = http.request("PUT", path, body={"modified": doc["modified"], "fields": current, "permissions": roles})["data"]
        optional = {"sales_order", "actual_starts_at", "actual_ends_at"}
        if not optional.issubset(f["fieldname"] for f in saved["fields"] if not f.get("reqd")):
            raise ValueError(f"ERPNext {DOCTYPE} did not persist the optional reporting fields")


def seed_dispatch_form(http, ensure):
    # Frappe v16 skips doctype_js hooks for custom DocTypes.
    script = Path(__file__).resolve().parents[1] / "frappe_app/iuos_mes/public/js/dispatch.js"
    desired = {"dt": DOCTYPE, "view": "Form", "enabled": 1, "script": script.read_text(encoding="utf-8")}
    name = "IUOS Dispatch Reporting"
    doc = ensure(http, "Client Script", {"name": name}, **desired)
    if doc["dt"] != DOCTYPE:
        raise ValueError(f"ERPNext {name} belongs to a different DocType")
    if any(doc.get(key) != value for key, value in desired.items()):
        http.document("PUT", "Client Script", name, {**desired, "modified": doc["modified"]})
