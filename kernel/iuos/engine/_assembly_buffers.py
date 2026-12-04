"""Reserve physical buffer slots over each local transfer and child-to-parent handoff."""

from collections import defaultdict
from itertools import combinations

from iuos.domain.unit_isolation import held_slots
from ._execution_windows import shift_second


def _selection(model, task, resources):
    if task.locked:
        return bool(set(task.locked.resource_ids).intersection(resources))
    choices = [task.choices[rid] for rid in resources if rid in task.choices]
    if not choices:
        return False
    if len(choices) == 1:
        return choices[0]
    uses = model.new_bool_var("uses_buffer_endpoint")
    model.add_max_equality(uses, choices)
    return uses


def _occupants(row, origin):
    opening = {uid: 0 for uid in row.get("opening_occupants", row["occupants"])}
    for lane in row.get("lanes", ()):
        for entry in lane["units"]:
            uid = entry["unit_id"]
            if uid in opening and entry.get("entered_at"):
                opening[uid] = shift_second(entry["entered_at"], origin)
    return opening


def _transfer_index(schedule, edges, routes):
    pairs = {(e.source, e.sink, e.unit_id) for e in edges if e.sink in schedule.tasks}
    owners = {u["unit_id"]: u["order_id"] for u in schedule.graph.units}
    for uid, path in routes.items():
        for before, after in zip(path, path[1:]):
            oid = owners[uid]
            if (oid, after.operation_instance_id) in schedule.tasks:
                pairs.add(((oid, before.operation_instance_id), (oid, after.operation_instance_id), uid))
    outgoing, incoming = defaultdict(set), defaultdict(set)
    for transfer in pairs:
        source, sink, _ = transfer
        for key, index in ((source, outgoing), (sink, incoming)):
            if task := schedule.tasks.get(key):
                for rid in task.locked.resource_ids if task.locked else task.choices:
                    index[rid].add(transfer)
    return owners, outgoing, incoming


def _transfers(schedule, row, index, routes, opening):
    owners, outgoing, incoming = index
    # Preserve the original selection order, including optional alternatives at
    # just one endpoint. Pairs absent at both endpoints cannot use this buffer.
    pairs = set()
    for rid in row["upstream_ids"]:
        pairs.update(outgoing.get(rid, ()))
    for rid in row["downstream_ids"]:
        pairs.update(incoming.get(rid, ()))
    for uid in opening:
        for op in routes.get(uid, ()):
            key = (owners[uid], op.operation_instance_id)
            if key in schedule.tasks and _selection(schedule.model, schedule.tasks[key], row["downstream_ids"]) is not False:
                if not any(b == key and u == uid for _, b, u in pairs):
                    pairs.add((None, key, uid))
                break
    for src, dst, uid in sorted(pairs, key=str):
        before = schedule.tasks.get(src)
        after = schedule.tasks[dst]
        left = _selection(schedule.model, before, row["upstream_ids"]) if before else uid in opening
        right = _selection(schedule.model, after, row["downstream_ids"])
        if left is not False and right is not False:
            begin = before.end if before else opening[uid]
            yield uid, begin, after.start, [left, right]


def _occupancy(schedule, row, index, routes):
    model = schedule.model
    bid, horizon = row["buffer_id"], schedule.plan.horizon_s
    guard = schedule.assume("finite_buffer", bid, capacity=row["capacity"])
    held = set(held_slots(schedule.graph, "buffer").get(bid, ()))
    opening = _occupants(row, schedule.shift)
    stays, intake, handed = [], [], set()
    fifo = []
    for uid, begin, finish, endpoints in _transfers(schedule, row, index, routes, opening):
        if uid in held:
            continue
        present = model.new_bool_var(f"{bid}/{uid}/transfer")
        model.add_min_equality(present, [guard, *endpoints])
        model.add(finish >= begin + row["min_lag_s"]).only_enforce_if(present)
        elapsed = model.new_int_var(0, 2**40, f"{bid}/{uid}/dwell")
        stays.append(model.new_optional_interval_var(begin, elapsed, finish, present, bid + "/" + uid))
        if uid in opening:
            handed.add(uid)
        if row.get("intake_window_s") and uid not in opening:
            intake.append(model.new_optional_fixed_size_interval_var(begin, row["intake_window_s"], present, bid))
        fifo.append((uid, begin, finish, present))
    permanent = max(0, row["initial_occupancy"] - len(handed | set(opening).intersection(held))) + len(held)
    cap = row["capacity"] - permanent
    if cap <= 0:
        for _, _, _, present in fifo:
            model.add(present == 0)
        model.add(cap >= 0).only_enforce_if(guard)
    else:
        model.add_cumulative(stays, [1] * len(stays), cap)
    if intake:
        model.add_cumulative(intake, [1] * len(intake), row["intake_limit"])
    if row["kind"] != "random_access" and not row["resequence_policy"]["allow_resequence"]:
        _fifo(model, fifo)


def _fifo(model, visits):
    for a, b in combinations(visits, 2):
        # Opening and simultaneous entrants retain a stable physical unit order.
        first = model.new_bool_var("fifo_order")
        earlier = a[1] * 2 + int(a[0] > b[0]) <= b[1] * 2
        model.add(earlier).only_enforce_if(first)
        model.add(a[1] * 2 + int(a[0] > b[0]) > b[1] * 2).only_enforce_if(~first)
        model.add(a[2] <= b[2]).only_enforce_if(a[3], b[3], first)
        model.add(b[2] <= a[2]).only_enforce_if(a[3], b[3], ~first)


def add_assembly_buffers(schedule, edges, routes):
    if not schedule.graph.buffers:
        return
    index = _transfer_index(schedule, edges, routes)
    for row in schedule.graph.buffers:
        _occupancy(schedule, row, index, routes)
