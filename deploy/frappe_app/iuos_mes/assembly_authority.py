"""Site-local binding authority. This module exports no whitelisted HTTP commands.

Call from a trusted worker in its own Frappe transaction. The worker commits
the transaction before obtaining receipts or read-back in a fresh transaction.
"""

from copy import deepcopy
from datetime import UTC, datetime

import frappe

from . import assembly_store as store
from .assembly_rules import crosscheck, digest, projected, provisioned, request_keys, require, slot_key, token, transition


def _versions(plant, rows, *, lock=False):
    result = {}
    for key, row in sorted(rows.items()):
        if key.startswith("assembly:"):
            oid = "order:" + row["order_id"]
            version = store.order_revision(plant, row, lock)
            require(result.setdefault(oid, version) == version, "Conflicting order identity")
            actual = store.actual(plant, row, lock)
            require(actual == row["actual_locked"], "MES actual and binding interlock disagree")
        result[key] = digest([plant, key, row])
    return result


def provision(plant, slots, children):
    """One-time controlled catalog enrollment. Never use this to replace a live registry."""
    store.authorize(plant, {"System Manager"})
    rows = provisioned(slots, children)
    crosscheck(rows)
    with store.atomic():
        _versions(plant, rows, lock=True)
        store.create(plant, rows)


def snapshot(plant):
    store.authorize(plant, store.READERS)
    rows = store.read(plant)
    require(rows, "No registered assembly authority for plant")
    return dict(plant_namespace=plant, **projected(rows, _versions(plant, rows)))


def _receipt(event):
    return {key: value for key, value in event.items() if key not in ("before", "after")}


def lookup(plant, idempotency_key):
    store.authorize(plant, store.READERS)
    _, event = store.event(plant, idempotency_key)
    if event is not None:
        current = store.read(plant)
        require(event["after"].keys() <= current.keys(), "Missing register object for event")
        return _receipt(event)


def _retry(plant, key, fingerprint):
    saved_hash, previous = store.event(plant, key, lock=True)
    if previous is not None:
        require(saved_hash == fingerprint, "Assembly idempotency key reused with changed payload")
        store.locked(plant, previous["after"])
        return _receipt(previous)


def _write(plant, key, fingerprint, before, after, expected, value, *, reverses=None):
    crosscheck(after)
    for name, row in sorted(after.items()):
        row["version"] = before[name]["version"] + 1
        store.update(plant, name, row)
    revisions = {**expected, **{k: digest([plant, k, v]) for k, v in after.items()}}
    event = dict(plant_namespace=plant, target="assembly_binding", idempotency_key=key,
                 action="compensate" if reverses else "commit", reverses=reverses, value=value,
                 before_revisions=expected, after_revisions=revisions,
                 recorded_at=datetime.now(UTC).isoformat(), actor=frappe.session.user,
                 before=before, after=after)
    store.record(plant, key, fingerprint, event)
    return _receipt(event)


def commit(request):
    request = deepcopy(request)
    keys = request_keys(request)
    plant, key = request["plant_namespace"], request["idempotency_key"]
    store.authorize(plant, store.MANAGERS)
    fingerprint = digest(["commit", request])
    with store.atomic():
        if result := _retry(plant, key, fingerprint):
            return result
        before = store.locked(plant, keys)
        crosscheck(before)
        versions = _versions(plant, before, lock=True)
        require(versions == request["expected_revisions"], "Assembly, component or order changed")
        after = transition(before, request["payload"])
        return _write(plant, key, fingerprint, before, after, versions, request["payload"])


def compensate(plant, request_id, idempotency_key):
    store.authorize(plant, store.MANAGERS)
    original, key = token(request_id), token(idempotency_key)
    require(key != original, "Compensation needs its own event identity")
    fingerprint = digest(["compensate", plant, original, key])
    with store.atomic():
        if result := _retry(plant, key, fingerprint):
            return result
        _, event = store.event(plant, original, lock=True)
        require(event and event["action"] == "commit", "Original assembly outcome is unknown")
        current = store.locked(plant, event["after"])
        versions = _versions(plant, current, lock=True)
        require(current == event["after"] and versions == event["after_revisions"],
                "Recovery requires an unchanged binding, order and both components")
        require(not current[slot_key(event["value"])]["actual_locked"], "Assembly has started")
        return _write(plant, key, fingerprint, current, deepcopy(event["before"]), versions,
                      event["value"], reverses=original)


def mark_actual(doc, method=None):
    """Run after dispatch validation, inside the same transaction as the actual."""
    plant = doc.plant_namespace
    if doc.state not in ("running", "completed") or not store.enabled(plant):
        return
    candidates = store.visit_slots(plant, doc)
    keys = [k for k, r in candidates.items() if r["operation_instance_id"] == doc.get("operation_instance_id")]
    if not keys:
        require(not any(doc.operation_id in (r["operation_id"], r["operation_id"] + "/" + doc.unit_id)
                        for r in candidates.values()), "Unregistered assembly visit")
        return
    store.authorize(plant, store.READERS)
    store.permitted(doc, "write")
    slots = store.locked(plant, keys, permission=None)
    require(all(store.matching(r, doc) and r["child_unit_id"] for r in slots.values()),
            "Segment, route or component missing at assembly start")
    children = store.locked(plant, ["unit:" + r["child_unit_id"] for r in slots.values()], permission=None)
    crosscheck({**slots, **children})
    require(all(c["status"] == "normal" for c in children.values()), "Assembly has unavailable components")
    for key, row in slots.items():
        require(row["actual_locked"] == (doc.state == "completed"), "Unexpected assembly actual state")
        row.update(actual_locked=True, version=row["version"]+1)
        store.update(plant, key, row)
