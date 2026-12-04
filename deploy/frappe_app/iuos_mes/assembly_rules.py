"""Closed, indivisible assembly ownership. No generic field-path updates."""

from copy import deepcopy
from hashlib import sha256
import json


IDENTITY = ("order_id", "unit_id", "operation_id", "operation_instance_id", "visit_index",
            "route_version", "slot_id", "quantity", "compatible_family")
SLOT = {*IDENTITY, "sales_order", "segment_id", "binding_policy", "child_unit_id"}
VALUE = {*IDENTITY, "previous_child_unit_id", "new_child_unit_id", "binding_policy"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def token(value):
    require(isinstance(value, str) and 0 < len(value) <= 140 and value == value.strip()
            and value.isprintable(), "Invalid assembly identifier")
    return value


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def slot_key(row):
    return "assembly:" + row["operation_instance_id"] + "/" + row["slot_id"]


def _keys(row):
    return [slot_key(row), *("unit:" + c for c in [row["previous_child_unit_id"], row["new_child_unit_id"]] if c)]


def _identity(row):
    for k in IDENTITY:
        if k not in ("visit_index", "quantity"):
            token(row[k])
    require(type(row["visit_index"]) is int and row["visit_index"] > 0, "Expected an exact parent visit")
    require(type(row["quantity"]) is int and row["quantity"] == 1, "An assembly slot accepts exactly one piece")


def request_keys(body):
    require(isinstance(body, dict) and set(body) == {"plant_namespace", "idempotency_key", "target", "snapshot_id",
            "expected_revisions", "payload"} and body["target"] == "assembly_binding", "Invalid binding request")
    for name in ("plant_namespace", "snapshot_id", "idempotency_key"):
        token(body[name])
    row = body["payload"]
    require(isinstance(row, dict) and set(row) == VALUE, "Binding payload must be exact")
    _identity(row)
    old, new = row["previous_child_unit_id"], token(row["new_child_unit_id"])
    if old is not None:
        token(old)
    require(new not in (old, row["unit_id"]) and row["binding_policy"] == ("soft" if old else "unbound"),
            "Only unbound or soft slots can be changed")
    keys = _keys(row)
    versions = body["expected_revisions"]
    require(isinstance(versions, dict) and set(versions) == {*keys, "order:" + row["order_id"]},
            "Expected the exact affected revision vector")
    for revision in versions.values():
        token(revision)
    return keys


def provisioned(slots, children):
    require(slots and children, "Empty assembly catalog")
    rows, visits = {}, {}
    parents = {r["unit_id"] for r in slots}
    for child in children:
        require(set(child) == {"unit_id", "family", "status"}, "Invalid controlled component")
        uid = token(child["unit_id"])
        token(child["family"])
        key = "unit:" + uid
        require(uid not in parents and key not in rows and child["status"] in ("normal", "hold", "scrapped"),
                "Expected distinct single-level components")
        rows[key] = dict(child, parent_unit_id=None, slot_key=None, version=1)
    for slot in slots:
        require(set(slot) == SLOT, "Invalid assembly slot")
        _identity(slot)
        token(slot["sales_order"])
        if slot["segment_id"] != "":
            token(slot["segment_id"])
        visit = slot["operation_instance_id"]
        signature = tuple(slot[k] for k in (*IDENTITY[:6], "segment_id", "sales_order"))
        require(visits.setdefault(visit, signature) == signature, "Ambiguous parent visit")
        key, child = slot_key(slot), slot["child_unit_id"]
        policy = slot["binding_policy"]
        require(key not in rows and policy in ("unbound", "soft", "hard")
                and (child is None) == (policy == "unbound"), "Invalid initial policy or duplicate slot")
        if child is not None:
            unit = rows.get("unit:" + token(child))
            require(unit and not unit["slot_key"] and unit["family"] == slot["compatible_family"],
                    "Duplicate or incompatible initial component")
            unit.update(parent_unit_id=slot["unit_id"], slot_key=key)
        rows[key] = dict(slot, version=1, actual_locked=False, last_value=None)
    return rows


def crosscheck(rows):
    for key, row in rows.items():
        if key.startswith("assembly:"):
            uid = row["child_unit_id"]
            require(slot_key(row) == key and (uid is None) == (row["binding_policy"] == "unbound"),
                    "Conflicting parent slot")
            if uid is not None:
                child = rows.get("unit:" + uid)
                require(child and child["parent_unit_id"] == row["unit_id"] and child["slot_key"] == key
                        and child["family"] == row["compatible_family"], "Missing matching component owner")
        else:
            parent = row["parent_unit_id"]
            slot = rows.get(row["slot_key"])
            require(key == "unit:" + row["unit_id"] and ((parent is None and row["slot_key"] is None)
                    or slot and slot["unit_id"] == parent and slot["child_unit_id"] == row["unit_id"]),
                    "Conflicting component owner")


def transition(before, value):
    after = deepcopy(before)
    key = slot_key(value)
    slot = after[key]
    require(all(slot[k] == value[k] for k in IDENTITY) and not slot["actual_locked"]
            and slot["binding_policy"] == value["binding_policy"]
            and slot["child_unit_id"] == value["previous_child_unit_id"], "Locked or changed parent visit")
    new = after["unit:" + value["new_child_unit_id"]]
    require(not new["slot_key"] and new["family"] == slot["compatible_family"] and new["status"] == "normal",
            "Unavailable or incompatible component")
    if slot["child_unit_id"]:
        after["unit:" + slot["child_unit_id"]].update(parent_unit_id=None, slot_key=None)
    new.update(parent_unit_id=slot["unit_id"], slot_key=key)
    slot.update(child_unit_id=new["unit_id"], binding_policy="soft", last_value=deepcopy(value))
    return after


def projected(rows, revisions):
    crosscheck(rows)
    children, visits, facts = {}, {}, []
    for key, row in sorted(rows.items()):
        if key.startswith("unit:"):
            children[row["unit_id"]] = {k: v for k, v in row.items() if k != "version"}
            continue
        visit = row["operation_instance_id"]
        group = visits.setdefault(visit, dict(parent_unit_id=row["unit_id"], operation_id=row["operation_id"],
                                             order_id=row["order_id"], route_version=row["route_version"],
                                             visit_index=row["visit_index"],
                                             operation_instance_id=visit, segment_id=row["segment_id"],
                                             kitting_ready=True, slots=[]))
        child = row["child_unit_id"]
        group["kitting_ready"] &= bool(child and rows["unit:" + child]["status"] == "normal")
        group["slots"].append(dict(slot_id=row["slot_id"], compatible_types=[row["compatible_family"]], quantity=1,
                                   bound_unit_ids=[child] if child else [], actual_locked=row["actual_locked"],
                                   binding_policy="locked" if row["actual_locked"] or row["binding_policy"] == "hard"
                                   else "rebindable"))
        if row["last_value"] is not None:
            facts.append(dict(value=deepcopy(row["last_value"]), actual_locked=row["actual_locked"], revision=revisions[key]))
    return dict(assemblies=list(visits.values()), children=children, assembly_bindings=facts, revisions=revisions)
