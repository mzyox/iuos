"""Reconstruct additional physical capacity usage independently from the frozen wire."""
from collections import defaultdict
from itertools import pairwise
import re

from twin_hub.common import second


def _stamp(value):
    if not re.search(r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$", value):
        raise ValueError("Invalid reservation UTC offset")
    return second(value)


def _mes(snapshot, key, row, span):
    matches = [r for r in snapshot["executions"] if r["execution_id"] == row["execution_id"]]
    if len(matches) != 1:
        raise ValueError("Missing or duplicate MES reservation owner")
    rec = matches[0]
    if key != (rec["resource_id"], rec.get("slot_id")) or rec["unit_id"] != row["unit_id"]:
        raise ValueError("Wrong physical slot or unit in MES confirmation")
    start = second(rec["actual_starts_at"])
    if rec["state"] == "completed":
        finish = second(rec["actual_ends_at"])
    elif rec["state"] == "running" and not rec.get("actual_ends_at") and second(rec["starts_at"]) == start:
        finish = second(rec["ends_at"])
    else:
        raise ValueError("Ambiguous MES reservation progress")
    if (start, finish) != span:
        raise ValueError("MES reservation interval differs from the actual")


def _check_actuals(snapshot, result):
    approved = {r["operation_instance_id"]: r for r in snapshot.get("schedules", ())}
    for fact in snapshot["executions"]:
        windows = result.get((fact.get("resource_id"), fact.get("slot_id")))
        if not windows or fact["state"] not in ("running", "completed"):
            continue
        start = second(fact["actual_starts_at"])
        if fact["state"] == "completed":
            end = second(fact["actual_ends_at"])
        else:
            basis = approved.get(fact["operation_instance_id"], {})
            a, b = (second(fact.get(k) or basis.get(k)) for k in ("starts_at", "ends_at"))
            cut = second(snapshot["as_of"])
            if a >= b:
                raise ValueError("Cannot compare reservation with invalid approved duration")
            end = (cut if start + b - a <= cut else start) + (b - a)
        if any(start < y and x < end for x, y in windows):
            raise ValueError("External slot reservation conflicts with locked MES occupation")


def capacity_windows(snapshot, bindings):
    """Only nonproductive external occupancy creates a new block. MES already owns its interval."""
    result, ledger = defaultdict(list), defaultdict(list)
    seen = set()
    for key, slot in bindings.slots.items():
        if "reservations" not in slot:
            continue
        rows = slot["reservations"]
        if (not key[1] or snapshot.get("consistency") != "revision_checked"
                or not isinstance(rows, (tuple, list)) or not rows):
            raise ValueError("Unverified slot reservations")
        for r in rows:
            fields = {"reservation_id", "revision", "starts_at", "ends_at", "unit_id", "effect"}
            if r["effect"] == "mes_window":
                fields.add("execution_id")
            if set(r) != fields or any(not isinstance(v, str) or not v.strip() for v in r.values()):
                raise ValueError("Malformed slot reservation")
            rid, uid = r["reservation_id"], r["unit_id"]
            span = _stamp(r["starts_at"]), _stamp(r["ends_at"])
            if (rid in seen or span[0] >= span[1]
                    or snapshot["revisions"].get("slot_reservation:" + rid) != r["revision"]):
                raise ValueError("Duplicate, invalid or stale slot reservation")
            seen.add(rid)
            ledger["slot", key].append(span)
            ledger["unit", uid].append(span)
            if r["effect"] == "mes_window":
                _mes(snapshot, key, r, span)
            elif r["effect"] == "capacity_only" and uid not in bindings.units and key not in bindings.held.values():
                result[key].append(span)
            else:
                raise ValueError("Ambiguous external slot occupancy")
    for group in ledger.values():
        if any(a[1] > b[0] for a, b in pairwise(sorted(group))):
            raise ValueError("Reservation overlaps another claim on one slot or unit")
    if result:
        _check_actuals(snapshot, result)
    return result
