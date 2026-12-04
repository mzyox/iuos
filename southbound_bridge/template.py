"""Select a reversible allocation in a real, unoccupied planning interval."""

from datetime import UTC, datetime, timedelta
from itertools import groupby

from southbound_kit.mock_receiver.topology import catalog, resource_limits, route_visits
from southbound_kit.mock_receiver.wire import operation_instance_id
from .template_capacity import commitments, concurrent_slot, quota_allows


def instant(stamp):
    return datetime.fromisoformat(stamp).astimezone(UTC)


def _release(view, unit, op, visit, predecessors, origin):
    uid, order, name = unit["unit_id"], unit["order_id"], op["operation_id"]
    records = [row for row in view["executions"] if row["order_id"] == order and row.get("unit_id") in (None, uid)]

    def instance(row):
        return row.get("operation_instance_id") or operation_instance_id(row["operation_id"], uid, row.get("visit_index", 1))

    if any(instance(row) == visit and row["state"] != "scheduled" for row in records):
        return None
    start = origin
    for pred in predecessors:
        done = [instant(row["actual_ends_at"]) for row in records if instance(row) == pred
                and row["state"] == "completed" and row.get("actual_ends_at") and row["completed_quantity"] > 0]
        if not done:
            return None
        start = max(start, max(done) + timedelta(seconds=op["min_lag_s"]))
    if view["plant"]["planning_model"] == "flow_sequence" and op["predecessor_ids"]:
        roles = {r["resource_id"]: r["role"] for r in view["resources"]}
        arrival = [instant(e["occurred_at"]) + timedelta(seconds=b["min_lag_s"])
                   for b in view["buffers"] if uid in b["occupants"] and name in {roles[r] for r in b["downstream_ids"]}
                   for e in view.get("buffer_events", ()) if e["unit_id"] == uid and e["kind"] == "buffer_enter"
                   and e["buffer_id"] == b["buffer_id"]]
        if not arrival:
            return None
        start = max(start, max(arrival))
    return start


def _windows(view, rid, origin, end):
    result = []
    for row in view["schedules"]:
        if rid in row["resource_ids"]:
            result.append((instant(row["starts_at"]), instant(row["ends_at"])))
    for row in view["executions"]:
        if row.get("resource_id") != rid:
            continue
        if row["state"] == "running":
            # Its release requires confirmed completion from MES.
            return [(origin, end)]
        begin = row.get("actual_starts_at") or row.get("starts_at")
        finish = row.get("actual_ends_at") or row.get("ends_at")
        if begin and finish:
            result.append((instant(begin), instant(finish)))
    return result


def _transition(matrix, left, right):
    if not matrix or left == right:
        return 0
    change = matrix.get(left, {}).get(right)
    return None if change is None else change["duration_s"]


def _line_slot(view, unit, op, res, ready, deadline):
    rid, stage = res["resource_id"], op["operation_id"]
    slots, quota = resource_limits(view, res)
    existing = list(commitments(view, rid)) if quota is not None or slots > 1 else []
    roles = {rid, res["role"], *res.get("groups", ())}
    if ((op["required_roles"] and roles.isdisjoint(op["required_roles"]))
            or not set(op["required_capabilities"]) <= set(res["capabilities"])
            or slots < 1 or res.get("state") != "idle" or not quota_allows(view, unit, quota, existing)):
        return None
    attribute = unit["attributes"].get(stage)
    flow = view["plant"]["planning_model"] == "flow_sequence"
    if flow and (slots != 1 or res["capabilities"] and attribute not in res["capabilities"]):
        return None
    origin = instant(view["plant"]["shift_start"])
    duration = timedelta(seconds=op["parameters"].get("resource_cycle_s", {}).get(rid, op["duration_s"]))
    if duration <= timedelta(0):
        return None
    if slots > 1 and not view["processes"]["sequence_setup"].get(stage) and not res.get("max_run"):
        return concurrent_slot(existing, res, slots, ready, deadline, duration)
    bookings = sorted((instant(row["starts_at"]), instant(row["ends_at"]), row.get("unit_id"))
                      for row in view["schedules"] if rid in row["resource_ids"])
    keys = {u["unit_id"]: u["attributes"].get(stage) for u in view["units"]}
    matrix = view["processes"]["sequence_setup"].get(stage, {})
    unavailable = _windows(view, rid, origin, deadline)
    unavailable += [(instant(a), instant(b)) for a, b in res.get("unavailable_windows", ())]
    bound = view["processes"]["run_length_bounds"].get(rid)
    from_key = res.get("initial_setup")
    prior = origin
    for i, (following, finish, next_uid) in enumerate([*bookings, (deadline, deadline, None)]):
        nxt = keys.get(next_uid)
        left = _transition(matrix, from_key, attribute)
        right = _transition(matrix, attribute, nxt) if next_uid else 0
        if left is not None and right is not None and _run_ok(bound, bookings, i, keys, attribute):
            begin = max(ready, prior + timedelta(seconds=left))
            for a, b in sorted(unavailable):
                if begin < b and begin + duration > a:
                    begin = b
            if begin + duration <= min(deadline, following - timedelta(seconds=right)):
                return begin, begin + duration
        prior, from_key = max(prior, finish), nxt
    return None


def _run_ok(bound, bookings, position, keys, added):
    if not bound:
        return True
    attrs = [keys.get(row[2]) for row in bookings]
    attrs.insert(position, added)
    sizes = [sum(1 for _ in group) for _, group in groupby(attrs)]
    return all(bound["minimum"] <= size <= bound["maximum"] for size in sizes)


def _visits(unit, definitions):
    route = route_visits(unit, *definitions)
    repeated = len({r["operation_id"] for _, r in route}) != len(route)
    latest = {}
    previous = None
    for spec, identity in route:
        refs = [latest.get(p, p) for p in spec["predecessor_ids"]]
        predecessors = {r["operation_instance_id"] for _, r in route if r["operation_instance_id"] in refs}
        if repeated and previous:
            predecessors.add(previous)
        previous = identity["operation_instance_id"]
        latest[spec["operation_id"]] = previous
        explicit = repeated or unit.get("operation_instances") or unit.get("route_version") or any(
            key in spec for key in ("unit_id", "operation_instance_id", "visit_index", "route_version"))
        yield spec, identity, predecessors, bool(explicit)


def make_template(view, order):
    if not order or any(row["order_id"] == order for row in view["schedules"]):
        return None
    source = next((row for row in view["orders"] if row["order_id"] == order), None)
    if not source:
        return None
    definitions = catalog(view["processes"]["operations"])
    plant = view["plant"]
    origin = instant(plant["shift_start"])
    deadline = origin + timedelta(seconds=plant["horizon_s"])
    if "due_s" in source:
        deadline = min(deadline, origin + timedelta(seconds=source["due_s"]))
    if "due_at" in source:
        deadline = min(deadline, instant(source["due_at"]))
    slots, bindings = [], {}
    for unit in view["units"]:
        if unit["order_id"] != order or unit.get("status", "normal") != "normal":
            continue
        for op, identity, predecessors, explicit in _visits(unit, definitions):
            operation, visit = op["operation_id"], identity["operation_instance_id"]
            uid = unit["unit_id"]
            bindings[visit, uid] = identity if explicit else {}
            if any(binding["parent_unit_id"] == unit["unit_id"] and binding["operation_id"] == operation
                   and not binding["kitting_ready"] for binding in view.get("assemblies", ())):
                continue
            ready = _release(view, unit, op, visit, predecessors, origin)
            if ready is None:
                continue
            for res in view["resources"]:
                slot = _line_slot(view, unit, op, res, ready, deadline)
                if slot:
                    slots.append((*slot, res["resource_id"], operation, uid, visit))
    if not slots:
        return None
    start, end, rid, operation, uid, visit = min(slots)
    row = dict(allocation_id="T1-template", order_id=order, operation_id=operation,
               resource_ids=[rid], starts_at=start.isoformat(), ends_at=end.isoformat(), quantity=source["quantity"])
    row.update(bindings[visit, uid])
    if plant["planning_model"] == "flow_sequence":
        row.update(unit_id=uid, quantity=1)
    return row
