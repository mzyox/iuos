"""Check the raw line-by-line assembly schedule against its input routes and bound slots."""

from collections import Counter, defaultdict
from types import SimpleNamespace

from iuos.domain.assembly_rebinding import project_bindings
from iuos.domain.flow import weighted_lateness
from iuos.domain.flow_instances import route_instance
from iuos.domain.flow_requirements import line_qualified, visit_requirements
from iuos.domain.rework import REPAIR_STATES
from ._execution_windows import shift_anchor, shift_progress
from ._flow_runs import check_runs
from ._slot_audit import audit_slot_rows
from ._lot_expectations import flow_stock_report
from ._marriage_audit import ownership_checks, physical_routes, transfer_checks
from ._rebinding_audit import audit_changes


def _routes(units, kits):
    declared = set()
    routes = {}
    for uid, unit in units.items():
        route = []
        for i, stage in enumerate(unit["route"]):
            req = visit_requirements(unit, stage, index=i)
            if req.get("declared_visit"):
                declared.add((uid, i))
            route.append(SimpleNamespace(**route_instance(unit, stage, index=i), min_lag_s=req.get("min_lag_s", 0),
                                         predecessor_ids=req.get("predecessor_ids", ()), parameters=req))
        routes[uid] = route
    return physical_routes(routes, kits, declared)


def _held(units, kind, location):
    return {uid for uid, unit in units.items()
            if unit.get("status") in ("hold", "scrapped")
            and (position := unit.get("current_position")) and position["kind"] == kind and position["ref_id"] == location}


def _zones(scene, units):
    for name, b in scene["buffers"].items():
        endpoints = {key: b.get(key) or [rid for rid, line in scene["lines"].items() if line["stage"] == b[side]]
                     for side, key in (("upstream", "upstream_ids"), ("downstream", "downstream_ids"))}
        yield dict(b, **endpoints, buffer_id=name, initial_occupancy=b["opening"], occupants=b.get("opening_entries_s", ()),
                   held_unit_ids=_held(units, "buffer", name))


def _setting(unit, stage, table):
    attrs = unit["attributes"]
    if stage in attrs:
        return attrs[stage]
    known = set(table).union(*(changes.keys() for changes in table.values()))
    return next((value for value in attrs.values() if isinstance(value, str) and value in known), "")


def _line(scene, rid, rows, units, slots, progress, horizon, errors):
    line = scene["lines"][rid]
    stage, previous, finish = line["stage"], line["initial_setup"], 0
    table, settings, cost = scene["setup"].get(stage, {}), [], 0
    occupied = _held(units, "station", rid)
    occupied.update(lock.unit_id for lock in progress[0].values()
                    if lock.line == rid and lock.state == "running" and units[lock.unit_id].get("status") in ("hold", "scrapped"))
    if line.get("slot_id"):
        occupied.clear()  # A station hold is checked against its exact physical slot before replay.
    if len(occupied) > line["capacity"]:
        errors.append(f"unit_hold_scrapped: {rid} exceeds physical capacity")
    if line.get("shift_quota") is not None and sum(r["end_s"] > 0 for r in rows) > line["shift_quota"]:
        errors.append(f"shift_quota exceeded on {rid}")
    for row in rows:
        uid = row["unit"]
        unit = units[uid]
        start, end = row["start_s"], row["end_s"]
        identity = route_instance(unit, stage, row.get("operation_instance_id"))
        locked = progress[0].get((unit["order"], identity["operation_instance_id"]))
        if locked:
            identity = locked.identity
        if any(row.get(k) != value for k, value in identity.items()):
            errors.append(f"subassembly_routing: inconsistent visit identity for {uid}/{stage}")
        requirements = visit_requirements(unit, stage, identity["operation_instance_id"])
        if not line_qualified(rid, line, requirements):
            errors.append(f"resource_qualified: {uid}/{stage} cannot use {rid}")
        key = uid, identity["operation_instance_id"]
        if key in slots:
            errors.append(f"subassembly_routing: duplicate operation {key}")
        if type(start) is not int or type(end) is not int:
            raise ValueError("Flow assembly visits require integer seconds")
        if uid not in occupied and len(occupied) == line["capacity"] and end > 0:
            errors.append(f"unit_hold_scrapped: {rid} is occupied by isolated units")
        if locked and (start, end, rid) != (locked.start, locked.end, locked.line):
            errors.append(f"execution_progress: {key} differs from recorded execution")
        cycle = requirements.get("resource_cycle_s", {}).get(rid, line["cycle_s"])
        frontier = max(progress[1].get(None, 0), progress[1].get(rid, 0))
        if not locked and (start < frontier or end - start != cycle):
            errors.append(f"timing: {key} has invalid release or duration")
        if end <= start or end > horizon or start < finish and not (locked and finish == 0):
            errors.append(f"timing: {key} overlaps or lies outside the shift")
        setting = _setting(unit, stage, table)
        settings.append(setting)
        transition = table.get(previous, {}).get(setting)
        if table and transition is None:
            errors.append(f"sequence_setup: no {previous}/{setting} transition on {rid}")
        seconds = (transition or {}).get("seconds", 0)
        price = (transition or {}).get("cost", 0)
        if (row.get("setup_s", 0), row.get("setup_cost", 0)) != (seconds, price) or not locked and start < finish + seconds:
            errors.append(f"sequence_setup: invalid transition on {rid}")
        if table and (row.get("setup_from"), row.get("setup_to")) != (previous, setting):
            errors.append(f"sequence_setup: incorrect settings on {rid}")
        slots[key] = SimpleNamespace(start_s=start, end_s=end, resource_ids=(rid,), operation_id=stage, unit_id=uid)
        previous, finish, cost = setting, end, cost + price
    check_runs(settings, rid, rows, units, stage, scene, progress[0], errors)
    return cost


def _held_by_slot(scene, rid, units, locks, declared):
    held = defaultdict(set)
    for uid in _held(units, "station", rid):
        pos = units[uid]["current_position"]
        sid = pos.get("slot_id") or scene.get("station_slots", {}).get(uid)
        if sid not in declared:
            raise ValueError(f"Unknown station slot for {uid}")
        held[sid].add(uid)
    for lock in locks.values():
        if lock.line != rid or lock.state != "running":
            continue
        uid = lock.unit_id
        if units[uid].get("status") in ("hold", "scrapped"):
            if any(uid in occupants and sid != lock.slot_id for sid, occupants in held.items()):
                raise ValueError(f"Conflicting running and held positions for {uid}")
            held[lock.slot_id].add(uid)
    return held


def _parent(scene, rid, rows, units, slots, progress, horizon, errors):
    declared = scene.get("resource_slots", {}).get(rid)
    line = scene["lines"][rid]
    if not declared:
        if any("slot_id" in r or "segment_id" in r for r in rows):
            raise ValueError(f"Undeclared assembly slot or segment on {rid}")
        if scene.get("resource_slots") and line["capacity"] != 1:
            raise ValueError(f"Missing physical slot definitions on {rid}")
        return _line(scene, rid, rows, units, slots, progress, horizon, errors)
    if len(declared) != line["capacity"] or not scene.get("segment_id"):
        raise ValueError(f"Invalid assembly slot topology on {rid}")
    quota = line.get("shift_quota")
    if quota is not None and len(rows) + scene.get("reserved_units", {}).get(rid, 0) > quota:
        errors.append(f"shift_quota exceeded on {rid}")
    stage = line["stage"]
    table = scene["setup"].get(stage, {})
    held = _held_by_slot(scene, rid, units, progress[0], declared)
    grouped = defaultdict(list)
    for row in rows:
        sid = row.get("slot_id")
        if sid not in declared or row.get("segment_id") != scene["segment_id"]:
            raise ValueError(f"Invalid assembly slot or segment on {rid}")
        unit = units[row["unit"]]
        if stage not in unit["route"] or stage not in unit["attributes"]:
            raise ValueError(f"Missing physical stage or setting for {unit['id']}")
        if stage == scene["stages"][0] and unit["attributes"][stage] not in line["capabilities"]:
            errors.append(f"resource_qualified: ineligible setup attribute on {rid}")
        grouped[sid].append(row)
    cost = 0
    for sid, setup in declared.items():
        if not setup or setup not in table:
            raise ValueError(f"Missing initial setup on {rid}/{sid}")
        local = dict(line, initial_setup=setup, capacity=1, shift_quota=None, slot_id=sid)
        context = dict(scene, held_slots=held, lines={**scene["lines"], rid: local})
        sequence = sorted(grouped[sid], key=lambda r: (r["start_s"], r["unit"], r["operation_instance_id"]))
        audit_slot_rows(context, rid, sid, sequence, units, progress, errors)
        cost += _line(context, rid, sequence, units, slots, progress, horizon, errors)
    return cost


def _validate_marriages(kits, routes):
    targets = set()
    for kit in kits:
        uid, ref = kit["parent_unit_id"], kit["operation_id"]
        choices = [v for v in routes[uid] if ref in (v.operation_id, v.operation_instance_id)]
        if len(choices) != 1 or (uid, choices[0].operation_instance_id) in targets:
            raise ValueError(f"Ambiguous or repeated assembly target {uid}/{ref}")
        targets.add((uid, choices[0].operation_instance_id))


def assembly_flow_report(scene, plan, executions):
    errors = []
    materials = {}
    try:
        if changes := plan.get("assembly_rebindings"):
            audit_changes(scene["units"], scene["assemblies"], changes, executions)
            units, kits = project_bindings(scene["units"], scene["assemblies"], changes)
            scene = dict(scene, units=units, assemblies=kits)
        units = {u["id"]: dict(u, unit_id=u["id"]) for u in scene["units"]}
        if len(units) != len(scene["units"]):
            raise ValueError("Duplicate physical unit ID")
        kits = scene.get("assemblies", ())
        errors.extend(str(info) for valid, info in ownership_checks(units, kits) if not valid)
        routes = _routes(units, kits)
        if scene.get("resource_slots"):
            _validate_marriages(kits, routes)
        horizon = plan.get("horizon_s", scene["horizon_s"])
        if type(horizon) is not int or not 0 < horizon <= scene["horizon_s"]:
            raise ValueError("Invalid flow assembly horizon")
        stages = plan["stages"]
        if set(stages) != scene["lines"].keys():
            errors.append("flow schedule line names differ from the source")
        progress = shift_progress(scene, executions, plan.get("as_of"))
        slots = {}
        cost = sum(_parent(scene, rid, rows, units, slots, progress, horizon, errors) for rid, rows in stages.items())
        locked = progress[0]
        for uid, route in routes.items():
            if units[uid].get("status") in REPAIR_STATES and (not units[uid].get("operation_instances") or
                    all((fact := locked.get((units[uid]["order"], v.operation_instance_id))) and fact.state == "completed" for v in route)):
                errors.append(f"missing_rework_route: {uid} has no declared remaining visit")
            for visit in route:
                key = uid, visit.operation_instance_id
                expected = units[uid].get("status") not in ("hold", "scrapped") or (units[uid]["order"], key[1]) in locked
                if expected != (key in slots):
                    errors.append(f"subassembly_routing: missing or isolated visit {key}")
        expected_keys = {(uid, v.operation_instance_id) for uid, path in routes.items() for v in path}
        if set(slots) - expected_keys:
            errors.append("subassembly_routing: scheduled a delegated visit")
        children = {uid for uid, unit in units.items() if unit.get("unit_kind") == "subassembly"}
        checks = transfer_checks(None, kits, routes, slots, _zones(scene, units), True, children, shift_anchor(scene))
        errors.extend(str(info) for valid, info in checks if not valid)
        times = {(units[uid]["order"], ident): (op.start_s, op.end_s) for (uid, ident), op in slots.items()}
        materials = flow_stock_report(scene, times, plan, errors, progress, routes)
        materials.update(_summary_checks(scene, plan, slots, units, routes, cost, errors))
    except (KeyError, ValueError, IndexError, TypeError, AttributeError, OverflowError) as exc:
        errors.append(f"Invalid assembly flow projection: {exc}")
    return dict(ok=not errors, violations=errors, **materials)


def _summary_checks(scene, plan, slots, units, routes, cost, errors):
    ends = Counter()
    for (uid, _), op in slots.items():
        order = units[uid]["order"]
        ends[order] = max(ends[order], op.end_s)
    if (plan.get("makespan_s"), plan.get("total_cost", 0)) != (max(ends.values(), default=0), cost):
        errors.append("assembly flow makespan or transition cost differs from visits")
    late = {o["id"]: max(0, ends[o["id"]] - o["due_s"]) for o in scene["orders"]}
    if not plan.get("allow_tardiness"):
        if any(late.values()):
            errors.append("hard_deadline: assembly order misses its deadline")
        late = {}
    if late != plan.get("tardiness_s", {}) or plan.get("total_tardiness_s", 0) != weighted_lateness(scene, late):
        errors.append("tardiness: assembly lateness differs from visits")
    if scene.get("resource_slots"):
        sequence = sorted((op.start_s, uid, vid) for (uid, vid), op in slots.items()
                          if units[uid].get("unit_kind", "primary") == "primary" and op.operation_id == scene["stages"][-1])
    else:
        sequence = sorted((slots[uid, route[-1].operation_instance_id].start_s, uid, route[-1].operation_instance_id)
                          for uid, route in routes.items() if units[uid].get("unit_kind", "primary") == "primary"
                          and route and (uid, route[-1].operation_instance_id) in slots)
    for cap in scene["sliding_window_caps"]:
        for i in range(len(sequence) - cap["window"] + 1):
            if sum(cap["option"] in units[uid]["options"] for _, uid, _ in sequence[i:i+cap["window"]]) > cap["limit"]:
                errors.append("sliding_window_caps: option window exceeds limit")
    return dict(makespan_s=max(ends.values(), default=0), total_cost=cost, total_tardiness_s=weighted_lateness(scene, late))
