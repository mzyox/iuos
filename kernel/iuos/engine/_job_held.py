"""Permanent station reservations established by confirmed unit dispositions."""
from collections import defaultdict

from iuos.domain.instances import instance_key
from iuos.domain.unit_isolation import held_slots
from ._job_progress import job_reservations


def reserve_stations(schedule):
    for rid, uids in held_slots(schedule.graph, "station").items():
        if rid in getattr(schedule, "slot_model", {}).get("resource_slots", {}):
            continue  # Each physical slot already excludes pending work for its own held unit.
        for uid in uids:
            active = schedule.assume("held_station_capacity", rid, resource_id=rid, unit_id=uid)
            interval = schedule.model.new_optional_fixed_size_interval_var(0, schedule.plan.horizon_s, active,
                                                                           f"held/{rid}/{uid}")
            schedule.intervals[rid].append(interval)


def occupied_by_hold(graph, rid, unit_id):
    return unit_id in held_slots(graph, "station").get(rid, ())


def held_station_checks(z3, graph, plan, windows, assignments, origin):
    """Use the independently bound dispatch clocks and all load-change instants."""
    held = held_slots(graph, "station")
    if not held:
        return
    identities = {instance_key(op): op.unit_id for op in plan.operations}
    external = defaultdict(list)
    for row, a, b in job_reservations(graph, windows, origin, plan):
        if a is None or b is None:
            continue
        for rid in set(row.resource_ids) & held.keys():
            if row.unit_id not in held[rid]:
                external[rid].append((a, b))
    for rid, uids in held.items():
        capacity = graph.resources[rid].capacity
        active = [(key, a, b) for key, a, b in assignments.get(rid, ()) if identities[key] not in uids]
        events = {0, *(a for a, _ in external[rid]), *(windows[key][0] for key, _, _ in active)}
        for second in sorted(t for t in events if 0 <= t < plan.horizon_s):
            occupied = len(uids) + sum(a <= second < b for a, b in external[rid])
            load = z3.Sum([z3.If(z3.And(a <= second, second < b), 1, 0) for _, a, b in active])
            yield occupied + load <= capacity, dict(resource_id=rid, held_units=uids, capacity=capacity, time_s=second)
