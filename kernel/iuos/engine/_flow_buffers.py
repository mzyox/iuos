"""CP-SAT finite storage, transit delays and intake limits for multi-stage flows."""

from itertools import combinations

from iuos.domain.flow_instances import flow_key
from ._flow_isolation_constraints import isolate_buffer
from iuos.domain.flow_requirements import visit_requirements


def _single_slot(model, buffer_id, departures, arrivals):
    # A zero-dwell transfer still needs the slot. A cumulative interval of length
    # zero alone would let it pass a different unit waiting in the occupied slot.
    for a, b in combinations(sorted(departures), 2):
        if a not in arrivals or b not in arrivals:
            if a in arrivals or b in arrivals:
                opening, newcomer = (b, a) if a in arrivals else (a, b)
                model.add(departures[opening] <= arrivals[newcomer])
            continue
        first = model.new_bool_var(f"{buffer_id}/{a}/{b}/first")
        model.add(departures[a] <= arrivals[b]).only_enforce_if(first)
        model.add(departures[b] <= arrivals[a]).only_enforce_if(~first)


def _arrival(model, buffer, unit, produced, consume_at, guard, horizon):
    source, target = buffer["upstream"], buffer["downstream"]
    uid = unit["id"]
    rules = visit_requirements(unit, target)
    lag, travel = rules.get("min_lag_s", 0), buffer["min_lag_s"]
    limit = rules.get("max_wait_s")
    clock = produced
    entry = 0
    if produced is None:
        clock = buffer.get("opening_completed_s", {}).get(uid)
        entry = buffer.get("opening_entries_s", {}).get(uid)
        if entry is None:
            entry = clock if clock is not None else 0
    if limit is None:
        if produced is not None:
            model.add(consume_at >= produced + max(lag, travel))
        elif uid in buffer.get("opening_entries_s", {}):
            model.add(consume_at >= entry + travel)
            model.add(consume_at >= (clock if clock is not None else entry) + lag)
        return 0 if produced is None else produced + travel
    predecessor_lag = (visit_requirements(unit, source).get("min_lag_s", 0) if produced is not None
                       else rules.get("predecessor_min_lag_s", 0))
    lower = max(travel, lag, predecessor_lag)
    key = flow_key(unit, target)[1]
    fields = dict(unit_id=uid, predecessor=source, successor=target, min_lag_s=lower)
    minimum = guard("min_lag", key, **fields)
    maximum = guard("max_wait_s", key, **fields, max_wait_s=limit)
    # The diagnostic model can relax travel as well, including the arrival time
    # used by the finite inventory interval. Otherwise it implies the lower bound twice.
    model.add(consume_at >= clock + max(lag, predecessor_lag)).only_enforce_if(minimum)
    model.add(consume_at >= (entry if produced is None else produced) + travel).only_enforce_if(minimum)
    # Planned completions are nonnegative and historical completions are constants.
    # Keep the original unbounded wire integer in the explanation.
    useful_limit = min(limit, horizon + (max(0, -clock) if isinstance(clock, int) else 0))
    model.add(consume_at <= clock + useful_limit).only_enforce_if(maximum)
    return 0 if produced is None else produced + travel * minimum


def add_flow_buffers(model, scene, units, starts, ends, guard):
    for pair, buffer in scene["buffers"].items():
        source, target = buffer["upstream"], buffer["downstream"]
        intake = []
        stays = []
        travel = buffer["min_lag_s"]
        if type(travel) is not int or travel < 0:
            raise ValueError(f"transport_s.{pair} must be a nonnegative integer")
        capacity = scene["buffers"][pair]["capacity"]
        opening = buffer["opening"]
        model.add(opening == sum(u["initial"] == target for u in units.values()))
        model.add(opening <= capacity)
        for uid, consume_at in starts[target].items():
            produced = ends[source].get(uid)
            arrive_at = _arrival(model, buffer, units[uid], produced, consume_at, guard, scene["horizon_s"])
            if produced is not None and travel and "max_wait_s" in visit_requirements(units[uid], target):
                # Interval endpoints accept an affine expression with a single variable.
                at = model.new_int_var(0, scene["horizon_s"], f"{pair}:{uid}:arrive")
                model.add(at == arrive_at)
                arrive_at = at
            waiting = model.new_int_var(0, scene["horizon_s"], f"{pair}:{uid}:queue_time")
            stays.append(model.new_interval_var(arrive_at, waiting, consume_at, f"{pair}:{uid}:inventory"))
            if produced is not None and buffer["intake_window_s"]:
                window_s = buffer["intake_window_s"]
                intake.append(model.new_fixed_size_interval_var(arrive_at, window_s, f"{pair}:{uid}:intake"))
        model.add_cumulative(stays, [1] * len(stays), capacity)
        isolate_buffer(model, scene, pair, starts[target], ends[source], capacity, guard)
        if buffer.get("single_slot_fifo"):
            _single_slot(model, pair, starts[target], ends[source])
        if intake:
            model.add_cumulative(intake, [1] * len(intake), buffer["intake_limit"])
