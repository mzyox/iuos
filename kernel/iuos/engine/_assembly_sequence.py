"""Sequence optional physical visits on each assembly flow line."""

from dataclasses import asdict

from ._assembly_slots import slot_timing, slot_windows
from ._flow_parallel import final_windows


def setup_label(unit, stage, table):
    attrs = unit.get("attributes", {})
    if stage in attrs:
        return attrs[stage]
    labels = set(table).union(*(row.keys() for row in table.values()))
    return next((v for v in attrs.values() if isinstance(v, str) and v in labels), "")


def _change(table, before, after):
    entry = table.get(before, {}).get(after)
    if entry is not None:
        return entry.seconds, entry.cost
    return (0, 0) if not table else (None, None)


def _sequence(schedule, rid, flow, units, sid):
    model, line = schedule.model, flow.lines[rid]
    table = flow.sequence_setup.get(line.stage, {})
    bounds = flow.run_length_bounds.get(rid)
    if sid:
        visits = [(schedule.tasks[key], selected) for key, selected in schedule.slot_choices[sid].items()]
        initial = schedule.slot_model["resource_slots"][rid][sid]
    else:
        visits = [(t, t.choices[rid]) for t in schedule.tasks.values() if rid in t.choices]
        visits.extend((t, True) for t in schedule.tasks.values() if t.locked and rid in t.locked.resource_ids)
        initial = line.initial_setup
    windows = slot_windows(schedule, rid, sid)
    if not visits or not table and not bounds:
        return [], 0
    kinds = [initial, *(setup_label(units[t.spec.unit_id], line.stage, table) for t, _ in visits)]
    empty = model.new_bool_var(f"{rid}/empty")
    count = sum(present for _, present in visits)
    model.add(count == 0).only_enforce_if(empty)
    model.add(count > 0).only_enforce_if(~empty)
    arcs, costs, bound = [(0, 0, empty)], [], 0
    runs = [0, *(model.new_int_var(1, len(visits), f"{rid}/run/{i}") for i in range(len(visits)))]
    for i, (_, present) in enumerate(visits, 1):
        if sid and line.stage == flow.stages[0] and kinds[i] not in line.capabilities:
            model.add(present == 0)
        arcs.append((i, i, False if present is True else ~present))
    for i in range(len(visits)+1):
        for j in range(len(visits)+1):
            if i == j:
                continue
            left, right = visits[i-1][0] if i else None, visits[j-1][0] if j else None
            switch, cost = _change(table, kinds[i], kinds[j]) if j else (0, 0)
            if switch is None:
                continue
            arc = model.new_bool_var(f"{rid}/{i}/{j}")
            arcs.append((i, j, arc))
            if bounds and left and not left.locked and (not j or kinds[i] != kinds[j]):
                model.add(runs[i] >= bounds.minimum).only_enforce_if(arc)
            if right:
                previous_end = left.end if left else min(0, right.start) if right.locked else 0
                model.add(right.start >= previous_end + (0 if right.locked else switch)).only_enforce_if(arc)
                if sid:
                    slot_timing(schedule, right, switch, arc, windows)
                if bounds:
                    model.add(runs[j] == (runs[i]+1 if kinds[i] == kinds[j] else 1)).only_enforce_if(arc)
                    if not right.locked:
                        model.add(runs[j] <= bounds.maximum).only_enforce_if(arc)
                costs.append(cost * arc)
                bound = max(bound, cost)
    model.add_circuit(arcs)
    return costs, bound * len(visits)


def sequence_lines(schedule, routes):
    flow = schedule.graph.planning.flow
    units = {r["unit_id"]: r for r in schedule.graph.units}
    costs, ceiling = [], 0
    for rid in flow.lines:
        for sid in schedule.slot_model.get("resource_slots", {}).get(rid, (None,)):
            terms, maximum = _sequence(schedule, rid, flow, units, sid)
            costs.extend(terms)
            ceiling += maximum
    if flow.sliding_window_caps:
        starts = {uid: schedule.tasks[(units[uid]["order_id"], route[-1].operation_instance_id)].start
                  for uid, route in routes.items() if route and units[uid]["unit_kind"] == "primary"
                  and units[uid]["order_id"] in schedule.plan.order_ids}
        scene = dict(lines={}, horizon_s=schedule.plan.horizon_s, stages=flow.stages,
                     sliding_window_caps=[asdict(row) for row in flow.sliding_window_caps])
        if schedule.slot_model:
            launches = {(t.spec.unit_id, t.spec.operation_instance_id): t.start for t in schedule.tasks.values()
                        if t.spec.operation_id == flow.stages[-1] and units[t.spec.unit_id]["unit_kind"] == "primary"}
            scene["earliest_slot_start"] = min((s for s in launches.values() if type(s) is int), default=0)
            units = {key: units[key[0]] for key in launches}
            starts = launches
        final_windows(schedule.model, scene, units, starts)
    return sum(costs), ceiling


def flow_rows(graph, operations, selected):
    flow = graph.planning.flow
    units = {u["unit_id"]: u for u in graph.units}
    rows = {rid: [] for rid in flow.lines}
    previous = {rid: r.initial_setup for rid, r in flow.lines.items()}
    if selected:
        previous.update({(s.resource_id, s.slot_id): s.initial_setup for s in graph.topology.slots})
    for op in sorted(operations, key=lambda r: (r.start_s, r.unit_id if selected else "", r.operation_instance_id)):
        rid, = op.resource_ids
        table = flow.sequence_setup.get(op.operation_id, {})
        label = setup_label(units[op.unit_id], op.operation_id, table)
        sid = selected.get((op.order_id, op.operation_instance_id))
        location = (rid, sid) if sid else rid
        binding = dict(slot_id=sid, segment_id=graph.topology.segments[0].segment_id) if sid else {}
        duration, cost = _change(table, previous[location], label)
        rows[rid].append(dict(unit=op.unit_id, unit_id=op.unit_id, operation_id=op.operation_id,
                              operation_instance_id=op.operation_instance_id, visit_index=op.visit_index,
                              route_version=op.route_version, start_s=op.start_s, end_s=op.end_s,
                              setup_from=previous[location], setup_to=label, setup_s=duration, setup_cost=cost, **binding))
        previous[location] = label
    return rows
