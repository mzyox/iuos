"""Recompute flow buffer occupancy and timing from the reported schedule."""

from collections import defaultdict

from iuos.domain.flow_instances import flow_key
from iuos.domain.flow_requirements import visit_requirements

from ._flow_opening import audited_opening_bound


def _operation_time(operations, unit, stage, time_key):
    rows = operations.get(flow_key(unit, stage), ())
    if len(rows) == 1 and type(rows[0].get(time_key)) is int:
        return rows[0][time_key]
    return None


def _check_fifo_stays(name, stays, violations):
    # An opening unit is already first. At a later common instant a zero-time
    # transfer can complete before a new occupant enters the empty slot.
    previous_exit, previous_unit = None, None
    for entry, _, exit_s, unit in sorted(stays):
        if previous_exit is not None and entry < previous_exit:
            violations.append(f"{name}/{unit} FIFO entry at {entry} precedes {previous_unit}'s exit at {previous_exit}")
        if previous_exit is None or exit_s >= previous_exit:
            previous_exit, previous_unit = exit_s, unit


def _audit_wait(zone, unit, upstream_end, withdrawal, violations):
    src, dst = zone["upstream"], zone["downstream"]
    rules = visit_requirements(unit, dst)
    limit = rules.get("max_wait_s")
    if type(limit) is not int or limit < 0:
        return
    predecessor = upstream_end
    if predecessor is None:
        predecessor = zone.get("opening_completed_s", {}).get(unit["id"])
    if predecessor is None:
        violations.append(f"max_wait: {unit['id']}/{dst} lacks a confirmed {src} completion")
        return
    lag = max(rules.get("min_lag_s", 0), rules.get("predecessor_min_lag_s", 0))
    if src in unit["route"]:
        lag = max(lag, visit_requirements(unit, src).get("min_lag_s", 0))
    lag = max(lag, zone["min_lag_s"])
    wait = withdrawal - predecessor
    if not lag <= wait <= limit:
        violations.append(f"max_wait: {unit['id']}/{dst} waited {wait}s after {src}, required {lag}..{limit}s")


def _check_buffer(name, upstream, downstream, opening_stage, scenario, units, operations, violations):
    capacity = scenario["buffers"][name]["capacity"]
    transport_s = scenario["buffers"][name]["min_lag_s"]
    if type(transport_s) is not int or transport_s < 0:
        violations.append(f"transport_s.{name} must be a nonnegative integer")
        transport_s = None
    inventory = defaultdict(lambda: [0, 0], {0: [0, 0]})
    new_arrivals = []
    fifo_stays = []
    opening_inventory = 0
    for unit_id, unit in units.items():
        initial = unit["initial"]
        upstream_end = None
        if initial == opening_stage:
            arrival = 0
            opening_inventory += 1
        elif upstream in unit["route"]:
            upstream_end = _operation_time(operations, unit, upstream, "end_s")
            arrival = None if upstream_end is None or transport_s is None else upstream_end + transport_s
            if arrival is not None:
                new_arrivals.append(arrival)
        else:
            continue

        withdrawal = _operation_time(operations, unit, downstream, "start_s")
        if scenario["buffers"][name].get("single_slot_fifo") and withdrawal is not None:
            if initial == opening_stage:
                fifo_stays.append((0, 0, withdrawal, unit_id))
            elif upstream_end is not None:
                fifo_stays.append((upstream_end, 1, withdrawal, unit_id))
        if arrival is not None:
            inventory[arrival][0] += 1
            if not 0 <= arrival <= scenario["horizon_s"]:
                violations.append(f"{name}/{unit_id} arrives outside the shift")
        if withdrawal is not None:
            _audit_wait(scenario["buffers"][name], unit, upstream_end, withdrawal, violations)
            inventory[withdrawal][1] += 1
            if initial == opening_stage and withdrawal < audited_opening_bound(
                    scenario["buffers"][name], unit_id, visit_requirements(unit, downstream).get("min_lag_s", 0)):
                violations.append(f"{name}/{unit_id} withdrew before its opening buffer lag elapsed")
            if upstream_end is not None and withdrawal < upstream_end + visit_requirements(unit, downstream).get("min_lag_s", 0):
                violations.append(f"{name}/{unit_id} violates operation min_lag_s")
            if upstream_end is not None and withdrawal < upstream_end:
                violations.append(f"{name}/{unit_id} starts {downstream} before {upstream} finishes")
            elif arrival is None or withdrawal < arrival:
                violations.append(f"{name}/{unit_id} consumed before arrival")

    _check_fifo_stays(name, fifo_stays, violations)
    if opening_inventory != scenario["buffers"][name]["opening"]:
        violations.append(f"{name} opening occupancy disagrees with starting routes")
    if opening_inventory > capacity:
        violations.append(f"{name} opening occupancy {opening_inventory} exceeds capacity {capacity}")
    occupancy = 0
    peak = opening_inventory
    events = []
    for time_s, (arrivals, withdrawals) in sorted(inventory.items()):
        # The inventory after simultaneous events counts only units still waiting.
        occupancy += arrivals - withdrawals
        peak = max(peak, occupancy)
        events.append(dict(time_s=time_s, arrivals=arrivals, withdrawals=withdrawals, occupancy=occupancy))
        if not 0 <= occupancy <= capacity:
            violations.append(f"{name} occupancy {occupancy} at {time_s}s is outside 0..{capacity}")
    if occupancy != 0:
        violations.append(f"{name} closes with occupancy {occupancy}")
    return dict(capacity=capacity, opening_inventory=opening_inventory, peak=peak, events=events), new_arrivals


def _check_intake(arrivals, rule, violations):
    width = rule["window_s"]
    if width <= 0:
        violations.append("buffer intake window must have positive duration")
        return None
    peak = first = 0
    arrivals.sort()
    for last, arrival in enumerate(arrivals):
        while arrival - arrivals[first] >= width:
            first += 1
        peak = max(peak, last - first + 1)
    if peak > rule["limit"]:
        violations.append(f"buffer intake peaks at {peak}, above {rule['limit']} per {width}s")
    return peak
