"""Account for physical slot occupancy and cumulative throughput on a proposed template."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta

from southbound_kit.mock_receiver.wire import operation_instance_id


def _key(row):
    iid = row.get("operation_instance_id") or operation_instance_id(
        row["operation_id"], row.get("unit_id") or "", row.get("visit_index", 1))
    return row["order_id"], iid


def commitments(view, rid):
    origin = datetime.fromisoformat(view["plant"]["shift_start"])
    end = origin + timedelta(seconds=view["plant"]["horizon_s"])
    quantities = {row["order_id"]: row["quantity"] for row in view["orders"]}
    rows = defaultdict(list)
    for row in sorted(view["schedules"], key=lambda r: r["allocation_id"]):
        rows[_key(row)].append(row)
    for actual in view["executions"]:
        if actual["state"] == "scheduled":
            continue
        matches = rows[_key(actual)]
        booking = matches.pop() if matches else {}
        machine = actual.get("resource_id")
        group = {machine, *booking.get("resource_ids", ())}
        matches.append({**booking, **actual, "resource_ids": group})
    for batch in rows.values():
        for row in batch:
            if rid not in row["resource_ids"]:
                continue
            begin = row.get("actual_starts_at") or row.get("starts_at")
            finish = row.get("actual_ends_at") or row.get("ends_at")
            a = max(datetime.fromisoformat(begin), origin) if begin else origin
            b = min(datetime.fromisoformat(finish), end) if finish and row.get("state") != "running" else end
            quantity = row.get("quantity") or (1 if row.get("unit_id") else quantities.get(row["order_id"]))
            if a < b:
                yield a, b, row.get("completed_quantity", quantity) if row.get("state") == "completed" else quantity


def quota_allows(view, unit, quota, commitments):
    if quota is None:
        return True
    count = 1
    if view["plant"]["planning_model"] != "flow_sequence":
        count = next(row["quantity"] for row in view["orders"] if row["order_id"] == unit["order_id"])
    return count + sum(quantity if quantity is not None else quota for _, _, quantity in commitments) <= quota


def concurrent_slot(commitments, resource, slots, ready, deadline, duration):
    changes = Counter()
    for a, b, _ in commitments:
        changes[a] += 1
        changes[b] -= 1
    for begin, finish in resource.get("unavailable_windows", ()):
        changes[datetime.fromisoformat(begin)] += slots
        changes[datetime.fromisoformat(finish)] -= slots
    occupied, start = 0, ready
    for at, delta in sorted(changes.items()):
        if occupied >= slots:
            start = max(start, at)
        elif start + duration <= min(deadline, at):
            return start, start + duration
        occupied += delta
    if occupied < slots and start + duration <= deadline:
        return start, start + duration
    return None
