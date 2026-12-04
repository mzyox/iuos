"""Account for unavailable physical slots in the deterministic flow model."""


def isolate_lines(model, scene, parallel, stages, guard):
    for rid, occupants in scene.get("isolated_stations", {}).items():
        line = scene["lines"][rid]
        evidence = guard("unit_hold_scrapped", rid, unit_ids=list(occupants), capacity=line["capacity"])
        model.add(len(occupants) <= line["capacity"]).only_enforce_if(evidence)
        if rid in scene.get("resource_slots", {}) or len(occupants) < line["capacity"]:
            continue
        if rid in parallel:
            model.add(sum(parallel[rid][0].values()) == 0).only_enforce_if(evidence)
        elif stages[line["stage"]]:
            model.add_bool_or([]).only_enforce_if(evidence)


def isolate_buffer(model, scene, name, departures, productions, capacity, guard):
    occupants = scene.get("isolated_buffers", {}).get(name, ())
    if not occupants:
        return
    horizon = scene["horizon_s"]
    evidence = guard("unit_hold_scrapped", name, unit_ids=list(occupants), buffer_capacity=capacity)
    model.add(len(occupants) <= capacity).only_enforce_if(evidence)
    if len(occupants) >= capacity and departures:
        model.add_bool_or([]).only_enforce_if(evidence)
    frozen = model.new_optional_fixed_size_interval_var(0, horizon, evidence, name + "/isolated")
    intervals, demands = [frozen], [len(occupants)]
    for uid, stop in departures.items():
        entry = productions.get(uid, 0)
        length = model.new_int_var(0, horizon, name + "/" + uid + "/occupied")
        intervals.append(model.new_interval_var(entry, length, stop, name + "/" + uid + "/physical"))
        demands.append(1)
    model.add_cumulative(intervals, demands, capacity)
