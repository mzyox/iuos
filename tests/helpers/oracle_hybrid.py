"""Raw-wire exhaustive oracle for tiny fixed-batch, one-handoff, one-finish examples.

Only the standard library is used. Membership and transfer quantities are fixed by
the cut; enumerate partitions and integer flows, retaining only those witnesses.
"""

from datetime import datetime
from itertools import combinations, product


def _offset(wire, stamp):
    return int((datetime.fromisoformat(stamp) - datetime.fromisoformat(wire["plant"]["shift_start"])).total_seconds())


def _busy(wire, obj):
    return {t for a, b in obj.get("unavailable_windows", ()) for t in range(_offset(wire, a), _offset(wire, b))}


def _groupings(batches, visits):
    if not batches:
        if not visits:
            yield []
        return
    batch, *rest = batches
    c = batch["cycle"]
    for size in range(c["min_load"], min(len(visits), c["max_load"]) + 1):
        for group in combinations(sorted(visits), size):
            if set(group) != set(batch["member_instance_ids"]):
                continue
            for remainder in _groupings(rest, visits.difference(group)):
                yield [(batch, group), *remainder]


def _phases(batch, cutoff, latest):
    c = batch["cycle"]
    actual = c["actual"]
    load, work, unload = (c[k] for k in ("load_s", "process_s", "unload_s"))
    for begin in range(actual.get("load_start_s", cutoff), latest-load-work-unload+1):
        start = begin + load
        if not any(a <= begin and start <= b for a, b in c["load_windows_s"]):
            continue
        end = start + work
        for exit_at in range(end, latest-unload+1):
            free = exit_at + unload
            if not any(a <= exit_at and free <= b for a, b in c["unload_windows_s"]):
                continue
            row = dict(load_start_s=begin, load_end_s=start, start_s=start, end_s=end,
                       unload_start_s=exit_at, release_s=free)
            if any(row[k] != v or v > cutoff for k, v in actual.items()):
                continue
            if c["state"] == "loading" and start <= cutoff or c["state"] == "unloading" and free <= cutoff:
                continue
            if c["state"] == "running" and (exit_at < cutoff or "end_s" not in actual and end <= cutoff):
                continue
            use = {(batch["resource_id"], t) for t in range(begin, free)}
            use.update((c["handling_resource_id"], t) for t in (*range(begin, start), *range(exit_at, free)))
            yield end, free, use


def _upstream(groups, edges, cut, busy, resources):
    if not groups:
        yield {}
        return
    (batch, ids), *rest = groups
    quota = resources[batch["resource_id"]]["shift_quota"]
    latest = min(edges[i]["available_s"] - edges[i]["transfer_s"] for i in ids)
    for end, release, use in _phases(batch, cut, latest):
        if busy.intersection(use) or end > 0 and quota is not None and quota < len(ids):
            continue
        for other in _upstream(rest, edges, cut, busy | use, resources):
            yield other | dict.fromkeys(ids, (end, release))


def _fifo(records, capacity):
    events = []
    for rank, (enter, leave, qty) in enumerate(records):
        events.append((enter, 1, rank, 0, qty))
        events.append((leave, int(leave == enter), rank, 1, qty))
    queue = []
    for _, _, rank, departure, qty in sorted(events):
        if departure:
            if queue[:qty] != [rank] * qty:
                return False
            del queue[:qty]
        else:
            queue.extend([rank] * qty)
            if len(queue) > capacity:
                return False
    return not queue


def _finish(wire, ordered, clocks, resources, members, specs):
    zone, = wire["buffers"]
    orders = {o["order_id"]: o for o in wire["orders"]}
    horizon = wire["plant"]["horizon_s"]
    domain = []
    for h in ordered:
        key, at = h["source_instance_id"], h["available_s"]
        end, release = clocks[key]
        u = members[key]
        target = u["operation_instances"][1]
        if h["target_instance_id"] != target["operation_instance_id"] or at < release + h["transfer_s"]:
            return
        op = specs[target["operation_id"]]
        role, = op["required_roles"]
        dur = op["duration_s"]
        stop = min(orders[u["order_id"]]["due_s"], horizon)-dur
        low = max(at+zone["min_lag_s"], end+op["min_lag_s"])
        high = min(stop, end+op["parameters"].get("max_wait_s", horizon*2))
        choices = []
        for slot in wire["topology"]["slots"]:
            rid = slot["resource_id"]
            r = resources[rid]
            if r["role"] != role or not set(op["required_capabilities"]) <= set(r["capabilities"]):
                continue
            down = _busy(wire, slot) | _busy(wire, r)
            for t in range(low, high+1):
                if down.isdisjoint(range(t, t+dur)):
                    choices.append((rid, slot["slot_id"], at, t, t+dur, h["quantity"]))
        domain.append(choices)
    yield from _assign(domain, zone["capacity"], resources)


def _assign(domain, capacity, resources):
    best = None

    def visit(i, used, times, quota, finish):
        nonlocal best
        if best is not None and finish >= best:
            return
        if i == len(domain):
            best = finish
            return
        for rid, slot, arrive, start, end, qty in domain[i]:
            hits = {(slot, second) for second in range(start, end)}
            allowed = resources[rid]["shift_quota"]
            count = quota.get(rid, 0) + qty
            if used.intersection(hits) or allowed is not None and count > allowed:
                continue
            newer = [*times, (arrive, start, qty)]
            if _fifo(newer, capacity):
                visit(i+1, used | hits, newer, quota | {rid: count}, max(finish, end))

    visit(0, set(), [], {}, 0)
    if best is not None:
        yield best


def optimum(wire):
    """Return the proved tiny remaining makespan, or None if all assignments fail."""
    t = wire["topology"]
    if any(len(u["operation_instances"]) != 2 for u in wire["units"]):
        raise ValueError("Only a single downstream stage is in this oracle domain")
    cut = max(0, _offset(wire, wire["as_of"]))
    ordered = sorted(t["handoffs"], key=lambda h: (h["available_s"], h["lot_id"], h["handoff_id"]))
    members = {u["operation_instances"][0]["operation_instance_id"]: u for u in wire["units"]}
    edges = {h["source_instance_id"]: h for h in ordered}
    if edges.keys() != members.keys() or len(ordered) != len(members) or any(h["available_s"] < cut for h in ordered):
        return None
    resources = {r["resource_id"]: r for r in wire["resources"]}
    busy = {(rid, sec) for rid, r in resources.items() for sec in _busy(wire, r)}
    specs = {s["operation_id"]: s for s in wire["processes"]["operations"]}
    best = None
    for amounts in product(*(range(h["output_quantity"]+1) for h in ordered)):
        if not all(q == h["quantity"] == h["input_quantity"] == h["output_quantity"] == 1
                   for h, q in zip(ordered, amounts)):
            continue
        for groups in _groupings(t["batches"], set(members)):
            for clocks in _upstream(groups, edges, cut, busy, resources):
                for end in _finish(wire, ordered, clocks, resources, members, specs):
                    best = end if best is None else min(best, end)
    return None if best is None else max(0, best-cut)
