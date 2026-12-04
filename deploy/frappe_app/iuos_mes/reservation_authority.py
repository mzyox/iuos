"""Non-HTTP service for a trusted worker using one primary transaction per call."""

from datetime import UTC, datetime

import frappe

from . import reservation_native as native
from . import reservation_store as store
from .assembly_rules import digest, require, token
from .assembly_store import atomic
from .reservation_rules import lot


TARGET = "inventory_reservation"


def provision(plant, rows):
    store.authorize(plant, "System Manager")
    require(rows, "Empty Work Order mapping")
    with atomic():
        for row in rows:
            store.enroll(plant, row)
            saved, = store.rows(plant, row["value"])
            native.inspect(plant, saved, True)


def snapshot(plant):
    store.authorize(plant)
    revisions, lots, facts = {}, {}, []
    for row in store.rows(plant):
        v = row["value"]
        key = lot(v)
        versions, levels, doc, _ = native.inspect(plant, row)
        for obj, version in versions.items():
            require(revisions.setdefault(obj, version) == version, "Inconsistent order revision")
        lots[key] = levels
        if doc:
            facts.append(dict(reservation_id=doc.name, revision=versions[key],
                              remaining_quantity=v["quantity"], value=v))
    return dict(plant_namespace=plant, revisions=revisions, lots=lots, inventory_reservations=facts)


def lookup(plant, key):
    store.authorize(plant)
    return store.event(plant, key)[1]


def _retry(plant, key, fingerprint):
    saved, receipt = store.event(plant, key, True)
    require(receipt is None or saved == fingerprint, "Changed request for existing inventory key")
    return receipt


def _settle(plant, key, fingerprint, row, before, rid, created, original=None):
    value = row["value"]
    store.advance(plant, row, None if original else key)
    updated, = store.rows(plant, value)
    after, levels, doc, _ = native.inspect(plant, updated, True)
    require(before[lot(value)] != after[lot(value)] and before["order:" + value["order_id"]] ==
            after["order:" + value["order_id"]], "Unexpected stock or order revision")
    if original and created:
        require(doc is None and levels["available"] == value["quantity"], "Failed to release exact batch")
    else:
        require(doc and doc.name == rid, "Reservation identity changed")
    reply = dict(plant_namespace=plant, target=TARGET, idempotency_key=key, before_revisions=before,
                 after_revisions=after, action="compensate" if original else "commit", reverses=original,
                 value=value, reservation_id=rid, created=created, recorded_at=datetime.now(UTC).isoformat(),
                 actor=frappe.session.user)
    store.record(plant, fingerprint, reply)
    return reply


def commit(request):
    require(set(request) == {"plant_namespace", "target", "idempotency_key", "snapshot_id", "payload",
                             "expected_revisions"} and request["target"] == TARGET, "Invalid reservation request")
    plant, key, value = request["plant_namespace"], token(request["idempotency_key"]), request["payload"]
    store.authorize(plant)
    token(request["snapshot_id"])
    lot(value)
    fingerprint = digest(["commit", request])
    with atomic():
        if prior := _retry(plant, key, fingerprint):
            return prior
        row, = store.rows(plant, value)
        versions, _, doc, wo = native.inspect(plant, row, True)
        require(not row["active_key"] and versions == request["expected_revisions"], "Changed or already claimed lot")
        rid = doc.name if doc else native.change(wo, value)
        return _settle(plant, key, fingerprint, row, versions, rid, doc is None)


def compensate(plant, original, key):
    store.authorize(plant)
    require(token(key) != token(original), "Separate compensation key required")
    fingerprint = digest(["compensate", plant, original, key])
    with atomic():
        if prior := _retry(plant, key, fingerprint):
            return prior
        _, receipt = store.event(plant, original, True)
        require(receipt and receipt["action"] == "commit", "Unknown original stock outcome")
        row, = store.rows(plant, receipt["value"])
        versions, _, doc, wo = native.inspect(plant, row, True)
        require(row["active_key"] == original and versions == receipt["after_revisions"] and doc
                and doc.name == receipt["reservation_id"], "Reservation changed or already compensated")
        if receipt["created"]:
            native.change(wo, receipt["value"], doc)
        return _settle(plant, key, fingerprint, row, versions, receipt["reservation_id"], receipt["created"], original)
