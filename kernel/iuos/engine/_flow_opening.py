"""Evidence for completed upstream work outside an opening unit's remaining route."""

from iuos.domain.flow_requirements import visit_requirements

from ._execution_windows import shift_anchor, shift_second


def opening_scene(scene, executions):
    buffers = {name: {k: v for k, v in zone.items() if k != "opening_completed_s"} for name, zone in scene["buffers"].items()}
    upstream = {(zone["upstream"], uid): name for name, zone in buffers.items() for uid in zone.get("opening_entries_s", {})}
    if not upstream:
        return dict(scene, buffers=buffers), tuple(executions), set()
    anchor = shift_anchor(scene)
    units = {u["id"]: u for u in scene["units"]}
    retained, historical = [], set()
    for row in executions:
        uid = row.unit_id
        unit = units.get(uid)
        stage = scene["lines"].get(row.resource_id, {}).get("stage")
        target = upstream.get((stage, uid))
        if (not target or not unit or row.state != "completed" or row.order_id != unit["order"]
                or stage in unit["route"] or unit["route"][0] != buffers[target]["downstream"]
                or row.operation_id not in (stage, f"{stage}/{uid}") or row.visit_index != 1):
            retained.append(row)
            continue
        begin = shift_second(row.actual_starts_at, anchor)
        finish = shift_second(row.actual_ends_at, anchor)
        entered = buffers[target]["opening_entries_s"][uid]
        if not begin < finish <= 0 or (entered is not None and finish > entered):
            raise ValueError(f"Upstream completion conflicts with opening buffer evidence for {uid}")
        facts = buffers[target].setdefault("opening_completed_s", {})
        if uid in facts:
            raise ValueError(f"Duplicate upstream completion for opening unit {uid}")
        facts[uid] = finish
        historical.add(row.execution_id)
    return dict(scene, buffers=buffers), tuple(retained), historical


def audited_opening_bound(zone, uid, operation_lag):
    """Independently reconstruct earliest consumption from reported buffer and MES times."""
    entries = zone.get("opening_entries_s", {})
    if uid not in entries:
        return 0  # Native aggregate stock has no physical entry clock to audit.
    completion = zone.get("opening_completed_s", {}).get(uid)
    entry = entries[uid]
    if entry is None:
        entry = completion if completion is not None else 0
    operation_end = completion if completion is not None else entry
    return max(0, entry + zone["min_lag_s"], operation_end + operation_lag)


def missing_wait_clocks(scene):
    """Confirm a modeled transfer or an actual upstream completion for every bounded visit."""
    issues = []
    for unit in scene["units"]:
        route = unit["route"]
        for i, stage in enumerate(route):
            rules = visit_requirements(unit, stage)
            if "max_wait_s" not in rules:
                continue
            subject = f"{unit['id']}/{stage}"
            if type(rules["max_wait_s"]) is not int or rules["max_wait_s"] < 0:
                issues.append(f"{subject}: invalid max_wait_s")
                continue
            incoming = [z for z in scene["buffers"].values() if z["downstream"] == stage]
            if not incoming or i and not any(z["upstream"] == route[i - 1] for z in incoming):
                issues.append(f"{subject}: missing predecessor transfer for max_wait_s")
            for zone in incoming:
                if zone["upstream"] not in route and unit["id"] not in zone.get("opening_completed_s", {}):
                    issues.append(f"{subject}: missing upstream completion for max_wait_s")
    return issues
