"""Reconstruct isolated unit evidence from reported operations and original physical stock."""

from ._flow_isolation import Isolation


def audited_scene(scene, stages, records, as_of, violations):
    policy = Isolation(scene, tuple(records), as_of)
    if not policy.excluded:
        return policy.project(policy.units.keys()), policy
    seen = {row["unit"] for rows in stages.values() for row in rows}
    policy = policy.admit(seen)
    violations.extend(policy.check_selection(seen))
    occupied_lines, occupied_zones = policy.slot_reservations(seen)
    times = {}
    for name, rows in stages.items():
        for row in rows:
            uid, begin, end = row["unit"], row.get("start_s"), row.get("end_s")
            if (name not in scene.get("resource_slots", {}) and
                    len(occupied_lines.get(name, ())) >= scene["lines"][name]["capacity"]):
                violations.append(f"unit_hold_scrapped: {name} is occupied by {occupied_lines[name]}")
            if type(begin) is not int or type(end) is not int:
                continue
            times[uid, scene["lines"][name]["stage"]] = (begin, end)
            for rid, a, b in policy.windows:
                if name == rid and name not in scene.get("resource_slots", {}) and begin < b and a < end:
                    violations.append(f"execution_progress: {uid} overlaps isolated MES history on {rid}")
        quota = scene["lines"][name].get("shift_quota")
        if quota is not None and len(rows) + policy.quota[name] > quota:
            violations.append(f"shift_quota: {name} also processed {policy.quota[name]} isolated visits")
    for rid, occupants in occupied_lines.items():
        if len(occupants) > scene["lines"][rid]["capacity"]:
            violations.append(f"unit_hold_scrapped: {rid} over capacity with {occupants}")
    for name, occupants in occupied_zones.items():
        buf = scene["buffers"][name]
        remaining = buf["capacity"] - len(occupants)
        moves = [(times.get((uid, buf["upstream"]), (0, 0))[1], times[uid, buf["downstream"]][0])
                 for uid in seen if (uid, buf["downstream"]) in times]
        if remaining < 0 or (remaining == 0 and moves) or any(
                sum(begin <= t < end for begin, end in moves) > remaining for t, _ in moves):
            violations.append(f"unit_hold_scrapped: {name} capacity reduced to {remaining} by {occupants}")
    return policy.project(seen - policy.excluded), policy


def smt_isolation(z3, plan, scene, policy):
    seen = {op.unit_id for op in plan.operations}
    occupied_lines, occupied_zones = policy.slot_reservations(seen)
    for issue in policy.check_selection(seen):
        yield False, {"reason": issue}
    for rid, occupants in occupied_lines.items():
        quantity = len(occupants)
        yield quantity <= scene["lines"][rid]["capacity"], {"line": rid, "unit_ids": occupants}
        if rid in scene.get("resource_slots", {}) or quantity < scene["lines"][rid]["capacity"]:
            continue
        for op in plan.operations:
            if rid in op.resource_ids:
                yield False, {"line": rid, "unit_id": op.unit_id, "held": occupants}
    times = {(op.unit_id, scene["lines"][rid]["stage"]): (op.start_s, op.end_s)
             for op in plan.operations for rid in op.resource_ids if rid in scene["lines"]}
    for name, ids in occupied_zones.items():
        zone = scene["buffers"][name]
        net = zone["capacity"] - len(ids)
        moves = [(times.get((uid, zone["upstream"]), (0, 0))[1], times[uid, zone["downstream"]][0])
                 for uid in seen if (uid, zone["downstream"]) in times]
        evidence = dict(buffer=name, unit_ids=ids, remaining=net)
        yield net >= int(bool(moves)), evidence
        for checked, _ in moves:
            count = z3.Sum([z3.If(z3.And(a <= checked, checked < b), 1, 0) for a, b in moves])
            yield count <= net, {**evidence, "time_s": checked}
