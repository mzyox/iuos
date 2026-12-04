"""Validate proposed WMS lot claims against the frozen wire cut and scheduled operation instants."""

from collections import Counter

from southbound_kit.mock_receiver.wire import operation_instance_id
from twin_hub.common import second


def _second(op, side, shift):
    stamp = op.get(side + "s_at")
    offset = op.get(side + "_s")
    if stamp:
        actual = second(stamp) - shift
        if offset is not None and actual != offset:
            raise ValueError("Lot allocation operation timestamps disagree")
        return actual
    if type(offset) is not int:
        raise ValueError("Lot allocation requires dated candidate operations")
    return offset


def _eligible(requirement, op, units):
    oid, uid = op["order_id"], op.get("unit_id") or ""
    if requirement.get("order_id") not in (None, "", oid):
        return 0
    option = requirement.get("option_code")
    if not option:
        return 1
    return sum(u["order_id"] == oid and (not uid or u["unit_id"] == uid)
               and (uid or u.get("unit_kind", "primary") == "primary") and (uid or u.get("status", "normal") == "normal")
               and (uid or requirement["operation_id"] in u["route"]) and option in u["options"] for u in units)


def _instance(op):
    return op.get("operation_instance_id") or operation_instance_id(op["operation_id"], op.get("unit_id") or "",
                                                                   op.get("visit_index", 1))


def _locked_steps(snapshot, rows, selected, as_of):
    """Rolling evidence from other orders can already have a claim on the selected orders' sources."""
    shift = second(snapshot["plant"]["shift_start"])
    outside = {r["order_id"] for r in rows if r["order_id"] not in selected}
    booked = {(r["order_id"], _instance(r)): r for r in snapshot.get("schedules", ())}
    for fact in snapshot.get("executions", ()):
        if fact["order_id"] not in outside or fact["state"] not in ("completed", "running") or not fact.get("actual_starts_at"):
            continue
        key = fact["order_id"], _instance(fact)
        start = second(fact["actual_starts_at"])
        operation = dict(fact, start_s=start-shift, operation_instance_id=key[1], starts_at=fact["actual_starts_at"])
        if fact.get("actual_ends_at"):
            operation["ends_at"] = fact["actual_ends_at"]
        else:
            schedule = booked.get(key, {})
            finish = fact.get("ends_at") or schedule.get("ends_at")
            begin = fact.get("starts_at") or schedule.get("starts_at")
            if finish and begin:
                duration = second(finish) - second(begin)
                end = second(finish)
                if as_of:
                    end = start + duration
                    if end <= second(as_of):
                        end = second(as_of) + duration
                elif end <= start:
                    end = start + duration
                operation.update(end_s=end-shift, ends_at=None)
        yield operation


def _demands(snapshot, operations):
    shift = second(snapshot["plant"]["shift_start"])
    result = {}
    split = {u["order_id"] for u in snapshot["units"] if u.get("unit_kind", "primary") == "primary"
             and u.get("status") in ("hold", "scrapped")}
    counts = {r["order_id"]: r["quantity"] for r in snapshot["orders"] if r["order_id"] in split}
    for req in snapshot.get("materials", {}).get("requirements", ()):
        if not req["quantity"]:
            continue
        matches = []
        for op in operations:
            uid = op.get("unit_id") or ""
            if req["operation_id"] in (op["operation_id"], _instance(op)) and (count := _eligible(req, op, snapshot["units"])):
                matches.append((uid, op, count))
        for index, (uid, op, count) in enumerate(sorted(matches, key=lambda m: (m[0], m[1].get("visit_index", 1)))):
            qty = req["quantity"] * count
            if req.get("order_id") and not req.get("option_code"):
                divisor = max(len(matches), counts.get(op["order_id"], 0)) if uid else len(matches)
                qty = req["quantity"] // divisor + (index < req["quantity"] % divisor)
            key = (req["demand_id"], op["order_id"], _instance(op))
            if key in result:
                raise ValueError("Duplicate operation instance for material requirement")
            when = req.get("consume_at", "start")
            if not uid:
                primaries = [u["unit_id"] for u in snapshot["units"] if u["order_id"] == op["order_id"]
                             and u.get("unit_kind", "primary") == "primary"]
                uid = primaries[0] if len(primaries) == 1 else ""
            result[key] = (dict(req, operation_id=op["operation_id"]), op["order_id"], uid, when, _second(op, when, shift), qty)
    return result


def validate_claims(snapshot, operations, rows, *, as_of=None):
    if not isinstance(rows, list):
        raise ValueError("material_lot_allocations must be an array")
    shift = second(snapshot["plant"]["shift_start"])
    supplies = {r["supply_id"]: r for r in snapshot.get("materials", {}).get("supplies", ())}
    if not all(isinstance(r, dict) and isinstance(r.get("order_id"), str) for r in rows):
        raise ValueError("Invalid material lot allocation identity")
    scope = {op["order_id"] for op in operations}
    needs = _demands(snapshot, [*operations, *_locked_steps(snapshot, rows, scope, as_of)])
    by_issue, by_lot, pairs = Counter(), Counter(), set()
    groups = {key: (key[0], key[1], fields[2]) for key, fields in needs.items()}
    sizes = Counter(groups.values())
    pins = {key: (*group, key[2]) if sizes[group] > 1 else group for key, group in groups.items()}
    reservations = {pin: Counter() for pin in pins.values()}
    for row in rows:
        key = tuple(row.get(k) for k in ("demand_id", "order_id", "operation_instance_id"))
        if "operation_instance_id" not in row:
            candidates = [k for k, fields in needs.items() if k[:2] == key[:2] and
                          (fields[2], fields[0]["operation_id"]) == (row.get("unit_id"), row.get("operation_id"))]
            key = candidates[0] if len(candidates) == 1 else key
        lot_id = row.get("supply_id")
        if key not in needs or lot_id not in supplies or (key, lot_id) in pairs:
            raise ValueError(f"Unmatched or duplicate material lot allocation {key} / {lot_id}")
        req, order, uid, when, at, _ = needs[key]
        lot, qty = supplies[lot_id], row.get("allocated_quantity")
        if type(qty) is not int or qty < 1:
            raise ValueError("Lot claims must allocate positive integer quantities")
        if (row.get("unit_id") != uid or row.get("item_id") != req["item_id"] or lot["item_id"] != req["item_id"]
                or row.get("warehouse_id") != lot["warehouse_id"] or lot["warehouse_id"] not in req["allowed_warehouse_ids"]
                or lot["warehouse_kind"] != "source" or lot["stock_uom"] != req["stock_uom"]
                or lot.get("order_id") not in (None, "", order) or lot.get("operation_id") not in (None, "", req["operation_id"])
                or row.get("operation_id") != req["operation_id"] or row.get("consume_at") != when):
            raise ValueError(f"Incompatible material lot allocation {key} / {lot_id}")
        arrival = second(lot["available_at"]) - shift if lot.get("available_at") else lot["available_s"]
        if type(row.get("consume_s")) is not int or row["consume_s"] != at or arrival > at:
            raise ValueError(f"Invalid consumption instant for {key} / {lot_id}")
        pairs.add((key, lot_id))
        by_issue[key] += qty
        by_lot[lot_id] += qty
        reservations[pins[key]][lot_id] += qty
    if any(by_issue[key] != fields[-1] for key, fields in needs.items()):
        raise ValueError("Material lot allocation leaves a demand partially satisfied")
    if any(qty > supplies[sid]["available"] for sid, qty in by_lot.items()):
        raise ValueError("Material lot allocation exceeds source lot capacity")
    return dict(reservations)
