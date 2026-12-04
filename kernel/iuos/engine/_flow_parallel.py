"""Alternative line assignments and per-line setup sequences for a flow stage."""

from itertools import pairwise

from iuos.domain.flow_instances import flow_key
from iuos.domain.flow_requirements import line_qualified, visit_requirements
from ._flow_setup_history import history_state
from ._execution_windows import shift_anchor, shift_second


def parallel_lines(model, scene, stage, units, starts, ends, locks, frontiers, guard):
    by_line = {}
    for name, line in scene["lines"].items():
        if line["stage"] != stage:
            continue
        slots = scene.get("resource_slots", {}).get(name)
        if not slots:
            by_line[name] = _circuit(model, scene, stage, units, starts, ends, locks, frontiers, guard, name, line)
            continue
        circuits = {sid: _circuit(model, scene, stage, units, starts, ends, locks, frontiers, guard,
                                  name, dict(line, initial_setup=slots[sid],
                                             isolated_setup_history=scene.get("slot_history", {}).get(sid, ())), sid)
                    for sid in sorted(slots)}
        by_line[name] = _parent(model, name, slots, circuits, scene, locks)
    for uid in starts:
        model.add_exactly_one(group[0][uid] for group in by_line.values() if uid in group[0])
    return by_line


def _parent(model, name, slots, circuits, scene, locks):
    """One parent assignment per visit. Exchangeable slots use first-visit order."""
    selected, prior = {}, {}
    for sid, (choices, _, _) in circuits.items():
        if (sid in scene.get("held_slots", {}) or sid in scene.get("slot_history", {})
                or any(lock.slot_id == sid for lock in locks.values())):
            continue
        setup = slots[sid], tuple(scene["slot_windows"][sid])
        if setup in prior:
            prefix = []
            for uid in sorted(choices):
                model.add(choices[uid] <= sum(prefix))
                prefix.append(prior[setup][uid])
        prior[setup] = choices
    for uid in next(iter(circuits.values()))[0]:
        selected[uid] = model.new_bool_var(f"{name}:parent:{uid}")
        model.add(selected[uid] == sum(group[0][uid] for group in circuits.values()))
    return selected, {sid: row[1] for sid, row in circuits.items()}, [c for row in circuits.values() for c in row[2]]


def _assign(model, scene, stage, units, starts, ends, locks, frontiers, guard, name, line, slot, select):
    held = scene.get("held_slots", {}).get(slot, ())
    if held:
        evidence = guard("unit_hold_scrapped", name, slot_id=slot, unit_ids=list(held), capacity=1)
        model.add(len(held) <= 1).only_enforce_if(evidence)
    for uid, chosen in select.items():
        lock = locks.get(flow_key(units[uid], stage))
        if lock:
            model.add(chosen == int(lock.line == name and (not slot or lock.slot_id == slot)))
        else:
            model.add(ends[uid] == starts[uid] + line["cycle_s"]).only_enforce_if(chosen)
            if not slot and name in frontiers:
                model.add(starts[uid] >= frontiers[name]).only_enforce_if(chosen)
        if held and (not lock or lock.state == "running"):
            model.add(chosen == 0).only_enforce_if(evidence)


def _circuit(model, scene, stage, units, starts, ends, locks, frontiers, guard, name, line, slot=None):
    frozen = {lock.unit_id for lock in locks.values() if lock.stage == stage}
    occupied = guard("resource_non_overlap", name, capacity=1, **({"slot_id": slot} if slot else {}))
    ordered = sorted(starts) if slot else starts
    eligible = [uid for uid in ordered if (stage != scene["stages"][0] or units[uid]["attributes"][stage] in line["capabilities"])
                and line_qualified(name, line, visit_requirements(units[uid], stage))]
    if any(lock.line == name and lock.unit_id not in eligible for lock in locks.values()):
        model.add_bool_or([])
    select = {uid: model.new_bool_var(f"{name}:{uid}") for uid in eligible}
    maximum = len(eligible) + len(line.get("isolated_setup_history", ()))
    run = {uid: model.new_int_var(1, maximum, f"{name}:{uid}:run") for uid in eligible}
    empty = model.new_bool_var(f"{name}:empty")
    model.add(sum(select.values()) == 0).only_enforce_if(empty)
    model.add(sum(select.values()) >= 1).only_enforce_if(~empty)
    nodes = {None: 0, **{uid: ix for ix, uid in enumerate(eligible, 1)}}
    arcs = [(0, 0, empty)]
    choices = {}
    costs = []
    for uid in eligible:
        arcs.append((nodes[uid], nodes[uid], ~select[uid]))
    _assign(model, scene, stage, units, starts, ends, locks, frontiers, guard, name, line, slot, select)
    frontier = max(frontiers.get(None, 0), frontiers.get((name, slot), 0))
    minimum = scene["run_length_bounds"].get(name, {}).get("minimum", 1)
    windows = _windows(scene, name, slot, guard) if slot else ()
    if slot:
        _check_prefix(model, line.get("isolated_setup_history", ()), windows, occupied)
    for before in nodes:
        for after in nodes:
            if before == after:
                continue
            edge = model.new_bool_var(f"{name}:{before}->{after}")
            arcs.append((nodes[before], nodes[after], edge))
            choices[before, after] = edge
            if before is not None and before not in frozen and minimum > 1:
                if after is None or units[before]["attributes"][stage] != units[after]["attributes"][stage]:
                    model.add(run[before] >= minimum).only_enforce_if(edge)
            if after is None:
                continue
            previous = line["initial_setup"] if before is None else units[before]["attributes"][stage]
            current = units[after]["attributes"][stage]
            previous_end = 0 if before is None else ends[before]
            previous, previous_end, prefix = history_state(line, before, after, previous, previous_end)
            setup = scene["setup"][stage][previous][current]
            historic = after in frozen
            duration = 0 if historic else setup["seconds"]
            if not (slot and historic and before is None and prefix is None):
                model.add(starts[after] >= previous_end + duration).only_enforce_if([edge, occupied])
            if slot and not historic:
                model.add(starts[after] >= frontier + duration).only_enforce_if(edge)
            for a, b, active in windows:
                left = model.new_bool_var("slot_before_outage")
                model.add(ends[after] <= a).only_enforce_if([active, edge, left])
                model.add(starts[after] >= b + duration).only_enforce_if([active, edge, ~left])
            if not historic and name in scene["run_length_bounds"]:
                model.add(run[after] <= scene["run_length_bounds"][name]["maximum"]).only_enforce_if(edge)
            prior = prefix if prefix is not None else run.get(before, 0)
            length = prior + 1 if previous == current else 1
            model.add(run[after] == length).only_enforce_if(edge)
            costs.append(setup["cost"] * edge)
    model.add_circuit(arcs)
    return select, choices, costs


def _check_prefix(model, history, windows, occupied):
    # Isolated visits are absent from the circuit. Their MES windows remain physical facts.
    if any(a[1] > b[0] for a, b in pairwise(history)):
        model.add_bool_or([]).only_enforce_if(occupied)
    for start, end, *_ in history:
        for a, b, active in windows:
            if start < b and a < end:
                model.add_bool_or([]).only_enforce_if(active)


def _windows(scene, name, slot, guard):
    anchor = shift_anchor(scene)
    spans = [(shift_second(a, anchor), shift_second(b, anchor)) for a, b in scene["slot_windows"][slot]]
    spans.extend((a, b) for rid, a, b in scene["slot_parent_windows"] if rid == name and a is not None and b is not None)
    return [(a, b, guard("resource_window", name, slot_id=slot, start_s=a, end_s=b))
            for a, b in spans if a < scene["horizon_s"]]


def final_windows(model, scene, units, starts):
    """Order simultaneous launches by physical unit ID, matching the wire verifier."""
    if not scene["sliding_window_caps"] or (not starts and not scene.get("slot_history")):
        return
    starts = dict(starts)
    options_by_unit = {uid: u["options"] for uid, u in units.items()}
    fixed = [e for line in scene["lines"].values() if line["stage"] == scene["stages"][-1]
             for e in line.get("isolated_setup_history", ())]
    for rid, slots in scene.get("resource_slots", {}).items():
        if scene["lines"][rid]["stage"] == scene["stages"][-1]:
            fixed.extend(event for sid in slots for event in scene.get("slot_history", {}).get(sid, ()))
    for begin, _, uid, _, options in fixed:
        starts.setdefault(uid, begin)
        options_by_unit[uid] = options
    if not starts:
        return
    ids = sorted(starts)
    count = len(ids)
    slots = [model.new_int_var(0, count - 1, f"final-order/{i}") for i in range(count)]
    model.add_all_different(slots)
    # A total order of (processing start, unit ID) across the parallel final lines.
    previous = None
    for index, slot in enumerate(slots):
        lower = min([0, *(e[0] for e in fixed), scene.get("earliest_slot_start", 0)])
        time = model.new_int_var(lower, scene["horizon_s"], f"final-start/{index}")
        model.add_element(slot, [starts[u] for u in ids], time)
        rank = time * count + slot
        if previous is not None:
            model.add(rank > previous)
        previous = rank
    for rule in scene["sliding_window_caps"]:
        width = rule["window"]
        options = [int(rule["option"] in options_by_unit[uid]) for uid in ids]
        loads = [model.new_bool_var(f"final/{rule['option']}/{i}") for i in range(count)]
        for slot, active in zip(slots, loads, strict=True):
            model.add_element(slot, options, active)
        for start in range(count - width + 1):
            model.add(sum(loads[start:start + width]) <= rule["limit"])
