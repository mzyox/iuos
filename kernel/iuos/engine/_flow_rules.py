"""Independently audit a multi-stage plan using only the Python standard library."""

from collections import Counter, defaultdict

from iuos.domain.flow_instances import flow_key, route_instance
from iuos.domain.flow_requirements import line_qualified, visit_requirements
from iuos.domain.flow import model_input, weighted_lateness
from iuos.domain.canonical import _normalize
from iuos.domain.rework import routed_units
from ._assembly_flow_audit import assembly_flow_report
from ._flow_runs import check_runs
from ._flow_opening import missing_wait_clocks, opening_scene
from ._flow_isolation_verify import audited_scene
from ._flow_setup_history import history_state
from ._flow_buffer_rules import _operation_time, _check_buffer, _check_intake
from ._lot_expectations import flow_stock_report
from ._execution_windows import shift_progress
from ._slot_audit import audit_slot_rows, slot_predecessor


def _check_identity(row, unit, stage, lock, violations):
    expected = route_instance(unit, stage)
    if lock:
        expected = lock.identity
    elif not unit.get("operation_instances"):
        expected["operation_id"] = f"{stage}/{unit['id']}"
    if any(row[key] != value for key, value in expected.items() if key in row):
        violations.append(f"{unit['id']}/{stage} has a different operation instance or route version")


def _check_duration(name, line, unit, start, end, progress, violations):
    locks, frontiers = progress
    label = f"{name}/{unit['id']}"
    lock = locks.get(flow_key(unit, line["stage"]))
    if lock:
        if (name, start, end) != (lock.line, lock.start, lock.end):
            violations.append(f"{label} conflicts with the recorded execution")
    else:
        if start < max(frontiers.get(None, 0), frontiers.get(name, 0)):
            violations.append(f"{label} starts before reported progress")
        if end - start != line["cycle_s"]:
            violations.append(f"{label} processing duration must be {line['cycle_s']}")


def _check_line(name, line, rows, scenario, units, operations, violations, progress):
    stage = line["stage"]
    previous_key, preceding = line["initial_setup"], None
    previous_end = None if line.get("slot_id") else 0
    keys = []
    totals = dict(units=len(rows), changeovers=0, setup_s=0, setup_cost=0)

    if line.get("capacity", 1) - len(scenario.get("isolated_stations", {}).get(name, ())) > 1:
        violations.append(f"multi_capacity_resource is unsupported for flow_sequence on {name}")
    if line.get("shift_quota") is not None and len(rows) > line["shift_quota"]:
        violations.append(f"{name} shift_quota {line['shift_quota']} exceeded by {len(rows)} units")

    for row in rows:
        unit_id = row.get("unit")
        unit = units.get(unit_id)
        if unit is None:
            violations.append(f"{name} references unknown unit {unit_id!r}")
            continue
        if stage not in unit["route"]:
            violations.append(f"{name}/{unit_id} is outside the required route")
            continue
        task = flow_key(unit, stage)
        _check_identity(row, unit, stage, progress[0].get(task), violations)
        operations[task].append(row)

        key = unit["attributes"][stage]
        if line.get("slot_id"):
            previous_key, previous_end = slot_predecessor(line, unit_id, previous_key, previous_end)
        else:
            previous_key, previous_end, _ = history_state(line, preceding, unit_id, previous_key, previous_end)
        label = f"{name}/{unit_id}"
        keys.append(key)
        if stage == scenario["stages"][0] and key not in line["capabilities"]:
            violations.append(f"{label} has ineligible setup attribute {key}")
        if not line_qualified(name, line, visit_requirements(unit, stage)):
            violations.append(f"{label} does not satisfy the operation's required roles and capabilities")
        if (row.get("setup_from"), row.get("setup_to")) != (previous_key, key):
            violations.append(f"{label} setup labels must be {previous_key} -> {key}")

        transition = scenario["setup"][stage].get(previous_key, {}).get(key)
        if transition is None:
            violations.append(f"{label} has no transition from {previous_key} to {key}")
        else:
            seconds, cost = transition["seconds"], transition["cost"]
            totals["changeovers"] += previous_key != key
            totals["setup_s"] += seconds
            totals["setup_cost"] += cost
            if type(row.get("setup_s")) is not int or row["setup_s"] != seconds:
                violations.append(f"{label} setup duration must be {seconds}")
            if type(row.get("setup_cost")) is not int or row["setup_cost"] != cost:
                violations.append(f"{label} setup cost must be {cost}")

        start, end = row.get("start_s"), row.get("end_s")
        if type(start) is not int or type(end) is not int:
            violations.append(f"{label} has missing or noninteger processing times")
        else:
            if (start >= end or not 0 < end <= scenario["horizon_s"] or
                    start < 0 and not (line.get("slot_id") and task in progress[0])):
                violations.append(f"{label} processing is outside the shift or has nonpositive duration")
            _check_duration(name, line, unit, start, end, progress, violations)
            if previous_end is not None and start < previous_end:
                violations.append(f"{label} overlaps its previous unit or is out of order")
            elif task not in progress[0] and transition is not None and start < (previous_end or 0) + seconds:
                violations.append(f"{label} has insufficient time for the {seconds}s setup")
            previous_end = end
        previous_key, preceding = key, unit_id

    return totals, check_runs(keys, name, rows, units, stage, scenario, progress[0], violations)


def _audit_parent(name, line, rows, scene, units, operations, violations, progress):
    slots = scene.get("resource_slots", {}).get(name)
    segment = scene.get("segment_id")
    if not slots:
        if any("slot_id" in r or "segment_id" in r for r in rows):
            violations.append(f"{name} has an undeclared slot or segment")
        return _check_line(name, line, rows, scene, units, operations, violations, progress)
    if not segment or len(slots) != line["capacity"]:
        violations.append(f"{name} slot count or segment differs from the plant")
    quota = line.get("shift_quota")
    if quota is not None and len(rows) + scene.get("reserved_units", {}).get(name, 0) > quota:
        violations.append(f"{name} shift_quota {quota} exceeded by {len(rows)} units")
    grouped = defaultdict(list)
    for row in rows:
        slot, uid = row.get("slot_id"), row["unit"]
        if not isinstance(slot, str) or slot not in slots or row.get("segment_id") != segment:
            violations.append(f"{name}/{uid} has an invalid slot or segment")
            continue
        grouped[slot].append(row)
    totals, runs = Counter(), {}
    for slot, setup in slots.items():
        if not isinstance(setup, str) or not setup.strip():
            violations.append(f"{name}/{slot} has no initial setup")
            continue
        events = scene.get("slot_history", {}).get(slot, ())
        local = dict(line, initial_setup=setup, capacity=1, slot_id=slot, shift_quota=None, isolated_setup_history=events)
        audit_slot_rows(scene, name, slot, grouped[slot], units, progress, violations)
        context = dict(scene, lines={**scene["lines"], name: local})
        metrics, runs[slot] = _check_line(name, local, grouped[slot], context, units, operations, violations, progress)
        totals.update(metrics)
    return dict(totals), runs


def _check_coverage(units, operations, violations):
    for unit in units.values():
        unit_id, initial = unit["id"], unit["initial"]
        route = unit["route"]
        if route is None:
            violations.append(f"{unit_id} has invalid initial state {initial!r}")
            continue
        counts = {stage: len(operations[flow_key(unit, stage)]) for stage in route}
        if counts != dict.fromkeys(route, 1):
            violations.append(f"{unit_id} coverage expects {'/'.join(route)}, received {counts}")


def _check_sliding_windows(rows, units, rules, violations):
    sequence = [units.get(row.get("unit")) for row in rows]
    results = []
    for rule in rules:
        width, option, limit = rule["window"], rule["option"], rule["limit"]
        if width <= 0:
            violations.append(f"sliding window for {option} must have positive width")
            results.append({**rule, "peak": None})
            continue
        if len(sequence) < width:
            results.append({**rule, "peak": None})
            continue
        slots = [int(unit is not None and option in unit["options"]) for unit in sequence]
        count = sum(slots[:width])
        peak = count
        for right in range(width, len(slots)):
            count += slots[right] - slots[right - width]
            peak = max(peak, count)
        if peak > limit:
            violations.append(f"sliding window for {option} peaks at {peak}, above {limit} in {width} slots")
        results.append({**rule, "peak": peak})
    return results


def _check_orders(orders, units, operations, violations, final, soft):
    ids = Counter(order["id"] for order in orders)
    assigned = defaultdict(list)
    for unit_id, unit in units.items():
        order_id = unit["order"]
        if order_id not in ids:
            violations.append(f"{unit_id} references unknown order {order_id}")
        assigned[order_id].append(unit_id)
    results = []
    for order in orders:
        order_id, quantity, due_s = order["id"], order["quantity"], order["due_s"]
        if ids[order_id] != 1:
            violations.append(f"duplicate order {order_id}")
        unit_ids = assigned[order_id]
        finishes = [_operation_time(operations, units[unit_id], final, "end_s") for unit_id in unit_ids]
        complete = [finish for finish in finishes if finish is not None]
        if len(unit_ids) != quantity or len(complete) != quantity:
            violations.append(f"{order_id} quantity {quantity} has {len(unit_ids)} assigned and {len(complete)} completed")
        finish_s = max(complete, default=None) if len(complete) == quantity else None
        slack_s = due_s - finish_s if finish_s is not None else None
        if not soft and slack_s is not None and slack_s < 0:
            violations.append(f"{order_id} misses its deadline by {-slack_s}s")
        results.append(dict(id=order_id, quantity=quantity, due_s=due_s, finish_s=finish_s, slack_s=slack_s))
    return results


def _plan_rows(plan, lines, violations):
    stages = plan.get("stages")
    if not isinstance(stages, dict):
        violations.append("plan stages must be an object keyed by line name")
        return {}
    if set(stages) != set(lines):
        violations.append("plan line names differ from scenario line names")
    valid = {}
    for name in lines:
        rows = stages.get(name, [])
        if not isinstance(rows, list):
            violations.append(f"{name} rows must be an array")
            continue
        valid[name] = [row for row in rows if isinstance(row, dict) and isinstance(row.get("unit"), str)]
        if len(valid[name]) != len(rows):
            violations.append(f"{name} has malformed operation rows")
    return valid


def verify_flow_rules(scenario: dict, plan: dict, *, executions=()) -> dict:
    """Return constraint violations and metrics recomputed from the input schedules."""
    scenario = model_input(scenario)
    plan = _normalize(plan)
    if scenario.get("assemblies") or routed_units(scenario["units"], True):
        return assembly_flow_report(scenario, plan, executions)
    violations = []
    horizon = plan.get("horizon_s", scenario["horizon_s"])
    if type(horizon) is not int or not 0 < horizon <= scenario["horizon_s"]:
        violations.append("plan horizon must be a positive integer within the shift")
    elif horizon < scenario["horizon_s"]:
        scenario = {**scenario, "horizon_s": horizon}
    if len({u["id"] for u in scenario["units"]}) != len(scenario["units"]):
        violations.append("scenario has duplicate unit IDs")
    operations = defaultdict(list)
    stages = _plan_rows(plan, scenario["lines"], violations)
    try:
        scenario, policy = audited_scene(scenario, stages, executions, plan.get("as_of"), violations)
        scenario, executions, _ = opening_scene(scenario, policy.executions)
        violations.extend(missing_wait_clocks(scenario))
        progress = shift_progress(scenario, executions, plan.get("as_of"))
    except (TypeError, ValueError, OverflowError) as exc:
        return {"ok": False, "violations": [*violations, str(exc)]}

    units = {unit["id"]: unit for unit in scenario["units"]}
    line_totals, line_runs = {}, {}
    for name, line in scenario["lines"].items():
        line_totals[name], line_runs[name] = _audit_parent(
            name, line, stages.get(name, []), scenario, units, operations, violations, progress,
        )
    _check_coverage(units, operations, violations)
    buffers, intake_peak = {}, None
    for name, buf in scenario["buffers"].items():
        target = buf["downstream"]
        buffers[name], arrivals = _check_buffer(name, buf["upstream"], target, target,
                                                scenario, units, operations, violations)
        if buf["intake_window_s"] or buf["intake_limit"]:
            rule = dict(window_s=buf["intake_window_s"], limit=buf["intake_limit"])
            intake_peak = _check_intake(arrivals, rule, violations)
    final = scenario["stages"][-1]
    final_rows = [row for name, line in scenario["lines"].items() if line["stage"] == final for row in stages.get(name, [])]
    sliding_windows = _final_windows(final_rows, units, scenario, violations)
    soft = plan.get("allow_tardiness", False)
    orders = _check_orders(scenario["orders"], units, operations, violations, final, soft)
    late = {o["id"]: max(0, -(o["slack_s"] or 0)) for o in orders} if soft else {}
    if plan.get("tardiness_s", {}) != late or plan.get("total_tardiness_s", 0) != weighted_lateness(scenario, late):
        violations.append("reported tardiness differs from independently computed lateness")

    makespan_s = max((row["end_s"] for row in final_rows if type(row.get("end_s")) is int), default=0)
    total_cost = sum(totals["setup_cost"] for totals in line_totals.values())
    for field, label, expected in (("makespan_s", "makespan", makespan_s), ("total_cost", "total cost", total_cost)):
        if type(plan.get(field)) is not int or plan[field] != expected:
            violations.append(f"reported {label} is {plan.get(field)!r}, recomputed {expected}")
    times = {key: (items[0].get("start_s"), items[0].get("end_s")) for key, items in operations.items() if items}
    materials = flow_stock_report(scenario, times, plan, violations, progress)
    return dict(
        as_of=plan.get("as_of"),
        ok=not violations,
        violations=violations,
        orders=orders,
        buffers=buffers,
        line_totals=line_totals,
        line_runs=line_runs,
        intake_peak=intake_peak,
        sliding_windows=sliding_windows,
        makespan_s=makespan_s,
        total_cost=total_cost, total_tardiness_s=weighted_lateness(scenario, late),
        **materials,
    )


def _final_windows(rows, units, scene, violations):
    sequence = list(rows)
    known = {r["unit"] for r in rows}
    units = dict(units)
    for rid, line in scene["lines"].items():
        if line["stage"] == scene["stages"][-1]:
            events = list(line.get("isolated_setup_history", ()))
            for sid in scene.get("resource_slots", {}).get(rid, {}):
                events.extend(scene.get("slot_history", {}).get(sid, ()))
            for start, _, uid, _, options in events:
                if uid not in known:
                    sequence.append(dict(unit=uid, start_s=start))
                    units[uid] = dict(options=options)
                    known.add(uid)
    sequence.sort(key=lambda r: (r["start_s"] if type(r.get("start_s")) is int else -1, r["unit"],
                                 str(r.get("operation_instance_id", ""))))
    return _check_sliding_windows(sequence, units, scene["sliding_window_caps"], violations)
