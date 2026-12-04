"""Interpret a trusted, cut-bound business authorization registry, never arbitrary field paths."""

from copy import deepcopy
from datetime import datetime, timedelta
from heapq import heappop, heappush
from math import prod

from ._scenarios import _binding, derive


VERSION = "business-relaxation.v1"
_FIELDS = {"kind", "object_id", "unit", "min_delta_s", "max_delta_s", "step_s", "weight",
           "source_record", "authorized_by"}
_OVERTIME = {"legal_limit_s", "regulatory_record"}
_KINDS = {"commercial_due", "authorized_overtime", "negotiable_arrival"}


def _label(value):
    if not isinstance(value, str) or not value.strip() or value.strip() != value or len(value) > 160:
        raise ValueError("A named authorization and source record are required")


def _positive(value):
    if type(value) is not int or not 0 < value < 2**31:
        raise ValueError("Expected a bounded positive integer")
    return value


def _target(wire, kind, key):
    if kind == "authorized_overtime":
        if key != wire["plant_namespace"]:
            raise ValueError("Overtime authorization belongs to another plant")
        return wire["plant"], "horizon_s", None
    if kind == "commercial_due":
        row, = [o for o in wire["orders"] if o["order_id"] == key]
        return row, "due_s", "due_at"
    row, = [s for s in wire["materials"]["supplies"] if s["supply_id"] == key]
    return row, "available_s", "available_at"


def _clock(row, seconds, stamp, shift):
    at = row.get(seconds)
    if stamp and stamp in row:
        dated = datetime.fromisoformat(row[stamp])
        if dated.utcoffset() is None or dated.microsecond:
            raise ValueError("Authorization needs an unambiguous shift clock")
        dated_s = (dated - shift) // timedelta(seconds=1)
        if at is not None and dated_s != at:
            raise ValueError("Conflicting source clocks")
        at = dated_s
    if type(at) is not int:
        raise ValueError("Missing action clock")
    return at


def _authorize(wire, rule):
    if not isinstance(rule, dict) or rule.get("kind") not in _KINDS:
        raise ValueError("This constraint is never relaxable")
    kind = rule["kind"]
    extra = _OVERTIME if kind == "authorized_overtime" else set()
    if set(rule) != _FIELDS | extra or rule["unit"] != "s":
        raise ValueError("Incomplete business authorization or unknown parameter")
    for name in ("object_id", "authorized_by", "source_record"):
        _label(rule[name])
    low, high, step, _ = (_positive(rule[k]) for k in ("min_delta_s", "max_delta_s", "step_s", "weight"))
    if low > high or (high-low) % step:
        raise ValueError("Invalid bounded action grid")
    row, seconds, stamp = _target(wire, kind, rule["object_id"])
    shift = datetime.fromisoformat(wire["plant"]["shift_start"])
    initial = _clock(row, seconds, stamp, shift)
    if kind == "authorized_overtime":
        _label(rule["regulatory_record"])
        if (row.get("wall_clock_bound") or initial + high > _positive(rule["legal_limit_s"])
                or any(r["dimension"] == "human" for r in wire["resources"])):
            raise ValueError("No unambiguous authorized extension of this shift")
    elif kind == "negotiable_arrival":
        if (row["warehouse_kind"] != "source" or row.get("incoming_quantity", 0) <= 0
                or row["source_doc"] != rule["source_record"] or wire.get("inventory_reservations")
                or any(row.get(k) for k in ("on_hand", "reserved", "blocked", "issued_unconsumed"))
                or row.get("order_id") or row.get("operation_id") or initial-high < 0
                or shift + timedelta(seconds=initial-high) <= datetime.fromisoformat(wire["as_of"])):
            raise ValueError("Only documented, uncommitted future supply can be expedited")
    return dict(rule, original_s=initial)


def authorized(wire, policy, soft):
    if (not isinstance(policy, dict) or set(policy) != {"policy_version", "source_binding", "rules"}
            or policy["policy_version"] != VERSION or policy["source_binding"] != _binding(wire)
            or not isinstance(policy["rules"], list) or len(policy["rules"]) > 32):
        raise ValueError("Expected a bounded policy on the exact authoritative cut")
    rules = {}
    for rule in policy["rules"]:
        action = _authorize(wire, rule)
        key = rule["kind"], rule["object_id"]
        if key in rules:
            raise ValueError("Duplicate authorization for one constraint instance")
        rules[key] = action
    return [rules[k] for k in sorted(rules) if not (soft and k[0] == "commercial_due")]


def domain_size(rules):
    return prod(2 + (r["max_delta_s"]-r["min_delta_s"]) // r["step_s"] for r in rules) - 1


def ordered_changes(rules):
    """Lazy monotone enumeration. Each vector has exactly one predecessor."""
    heap = [(0, 0, ())]
    while heap:
        count, cost, changes = heappop(heap)
        if count:
            yield cost, changes
            i, delta = changes[-1]
            rule = rules[i]
            larger = delta + rule["step_s"]
            if larger <= rule["max_delta_s"]:
                heappush(heap, (count, cost + rule["step_s"]*rule["weight"], (*changes[:-1], (i, larger))))
        for i in range(changes[-1][0] + 1 if changes else 0, len(rules)):
            delta = rules[i]["min_delta_s"]
            heappush(heap, (count+1, cost + delta*rules[i]["weight"], (*changes, (i, delta))))


def scenario(wire, rules, changes, policy_id):
    changed, actions, diff = deepcopy(wire), [], []
    shift = datetime.fromisoformat(wire["plant"]["shift_start"])
    for i, delta in changes:
        rule = rules[i]
        kind, key = rule["kind"], rule["object_id"]
        row, seconds, stamp = _target(changed, kind, key)
        value = rule["original_s"] + (-delta if kind == "negotiable_arrival" else delta)
        fields = {seconds: value} if seconds in row else {}
        if stamp and stamp in row:
            fields[stamp] = (shift + timedelta(seconds=value)).isoformat()
        diff.append(dict(kind=kind, object_id=key, before={k: row[k] for k in fields}, after=fields))
        row.update(fields)
        actions.append(dict(rule, delta_s=delta, proposed_s=value))
    selection = dict(policy_id=policy_id, policy_version=VERSION, actions=actions)
    derived, lineage = derive(wire, changed, selection)
    return derived, lineage, actions, diff
