"""Exact mapping from verified pending actions and controlled site identities to v1.1 writes."""

import json

from iuos.domain import canonical_json, sha256_hex
from iuos.domain.execution_capability import CapabilityTable

WMS = "inventory_reservation"
MES = "assembly_binding"
VISIT = ("order_id", "operation_id", "operation_instance_id", "unit_id", "visit_index", "route_version")


def require(test, reason):
    if not test:
        raise ValueError(reason)


def _one(rows):
    values = list(rows)
    require(len(values) == 1, "Missing or ambiguous authoritative identity")
    return values[0]


def _operation(plan, uid, operation, instance=None):
    op = _one(o for o in plan.operations if o.unit_id == uid and o.operation_id == operation
              and (not instance or instance == o.operation_instance_id))
    require(op.route_version and uid and op.operation_instance_id and type(op.visit_index) is int and op.visit_index > 0,
            "A versioned operation instance is required")
    return {k: getattr(op, k) for k in VISIT}


def _inventory(plan, wire, mapping, row):
    require(row in plan.material_lot_allocations, "Unverified lot allocation")
    op = _operation(plan, row["unit_id"], row["operation_id"], row["operation_instance_id"])
    key = op["order_id"], op["operation_instance_id"], row["demand_id"], row["supply_id"]
    entry = (mapping or {}).get(key)
    require(entry and op["order_id"] == row["order_id"], "No explicit order-line and physical lot mapping")
    supply = _one(s for s in wire["materials"]["supplies"] if s["supply_id"] == key[-1])
    qty = row["allocated_quantity"]
    require(type(qty) is int and qty > 0 and supply["available_s"] <= 0 and supply["incoming_quantity"] == 0
            and min(supply["available"], supply["on_hand"] - supply["blocked"] - supply["reserved"]) >= qty
            and supply["warehouse_id"] == row["warehouse_id"] and supply["item_id"] == row["item_id"]
            and supply["stock_uom"] == entry["stock_uom"], "Posted lot and unit evidence required")
    payload = dict(op, demand_id=row["demand_id"], material_id=row["item_id"], warehouse_id=row["warehouse_id"],
                   quantity=qty, lot_id=entry["lot_id"], material_row_id=entry["material_row_id"], stock_uom=entry["stock_uom"])
    lot = "inventory:" + "/".join(payload[k] for k in ("warehouse_id", "material_id", "lot_id"))
    return WMS, payload, [lot], dict(supply=supply, allocation=row, mapping=entry)


def _assembly(plan, wire, authority, row):
    require(authority and authority["plant_namespace"] == plan.plant_namespace, "No native MES authority")
    op = _operation(plan, row["parent_unit_id"], row["operation_id"])
    visit = _one(v for v in authority["assemblies"] if v["operation_instance_id"] == op["operation_instance_id"])
    require(visit["parent_unit_id"] == op["unit_id"] and all(visit[k] == op[k] for k in VISIT if k != "unit_id"),
            "Parent visit does not match native registration")
    kit = _one(v for v in wire["assemblies"] if v["parent_unit_id"] == op["unit_id"]
               and v["operation_id"] == op["operation_id"])
    slot = _one(s for s in visit["slots"] if s["slot_id"] == row["slot_id"])
    source = _one(s for s in kit["slots"] if s["slot_id"] == row["slot_id"])
    old_ids = tuple(row["previous_bound_unit_ids"])
    require(len(old_ids) <= 1 and old_ids == tuple(slot["bound_unit_ids"]) == tuple(source["bound_unit_ids"])
            and slot["quantity"] == source["quantity"] == 1 and slot["binding_policy"] == "rebindable"
            and not slot["actual_locked"] and source.get("binding_policy", kit.get("binding_policy",
                    "locked" if old_ids else "unbound")) in ("rebindable", "unbound"), "Locked or ambiguous slot")
    new, old = _one(row["proposed_bound_unit_ids"]), old_ids[0] if old_ids else None
    family = _one(slot["compatible_types"])
    name = "assembly:" + op["operation_instance_id"] + "/" + row["slot_id"]
    children = {c: authority["children"][c] for c in (new, old) if c}
    require(new != old and family in source["compatible_types"] and children[new]["status"] == "normal"
            and children[new]["family"] == family and not children[new]["slot_key"] and not children[new]["parent_unit_id"]
            and (not old or children[old]["slot_key"] == name and children[old]["parent_unit_id"] == op["unit_id"]
                 and children[old]["family"] == family), "Child ownership or compatibility changed")
    payload = dict(op, compatible_family=family, slot_id=row["slot_id"], quantity=1, previous_child_unit_id=old,
                   new_child_unit_id=new, binding_policy="soft" if old else "unbound")
    keys = [name, *("unit:" + c for c in children)]
    require(all(authority["revisions"].get(k) == wire["revisions"].get(k)
                for k in [*keys, "order:" + op["order_id"]]), "Authoritative MES revisions differ")
    return MES, payload, keys, dict(slot=slot, children=children, segment_id=visit["segment_id"])


def _mapped(plan, wire, inventory, assembly):
    changes = []
    for action in plan.pending_external_actions:
        if action["kind"] == "warehouse_lot_reservation":
            require(action["allocations"], "Empty WMS action")
            for row in action["allocations"]:
                require(row["item_id"] == action["item_id"], "Conflicting material identity")
                yield _inventory(plan, wire, inventory, row)
        elif action["kind"] == "assembly_rebinding":
            changes.append({k: v for k, v in action.items() if k != "kind"})
            yield _assembly(plan, wire, assembly, changes[-1])
        else:
            raise ValueError("Unsupported prerequisite target")
    require(tuple(changes) == plan.assembly_rebindings, "Incomplete assembly change set")


def prepare_actions(plan, wire, *, inventory=None, assembly=None, capabilities=None):
    """Use a freshly wire-validated cut and separately accepted receiver capabilities."""
    require(wire["protocol_version"] == "1.1" and wire["plant_namespace"] == plan.plant_namespace
            and wire["consistency"] == plan.consistency == "revision_checked" and not wire.get("pending_transactions")
            and isinstance(capabilities, CapabilityTable) and capabilities.plant == plan.plant_namespace
            and capabilities.protocol == "1.1" and capabilities.source == wire.get("source_id", wire["plant_namespace"]),
            "An accepted v1.1 source is required")
    rows = list(_mapped(plan, wire, inventory, assembly))
    require(capabilities.can_execute(t for t, *_ in rows), "Missing accepted prerequisite capability")
    seen, result = set(), []
    for target, payload, keys, before in sorted(rows, key=lambda r: (r[0] != WMS, r[2][0])):
        require(not seen.intersection(keys), "Multiple writes to one physical object require a combined native action")
        seen.update(keys)
        versions = {k: wire["revisions"].get(k) for k in [*keys, "order:" + payload["order_id"]]}
        require(all(isinstance(v, str) and v and plan.version_tokens.get(k) == v for k, v in versions.items()),
                "Missing or changed authoritative prerequisite revision")
        for k, v in payload.items():
            if k not in ("quantity", "visit_index") and not (k == "previous_child_unit_id" and v is None):
                require(isinstance(v, str) and v.strip(), "Incomplete prerequisite identity")
        body = dict(plant_namespace=plan.plant_namespace, snapshot_id=plan.snapshot_id, target=target, payload=payload,
                    expected_revisions=versions)
        result.append(dict(request=body, before=before, capability_digest=sha256_hex(capabilities)))
    return json.loads(canonical_json(result))
