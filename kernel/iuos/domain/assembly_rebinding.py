"""Source slot policies and immutable projections for prospective component ownership."""

from dataclasses import replace

from .canonical import _normalize


def slot_key(binding, slot):
    return binding["parent_unit_id"], binding["operation_id"], slot["slot_id"]


def marriage_locks(units, bindings, executions):
    """An MES actual or an immutable assignment locks its exact parent visit."""
    physical = {u.get("unit_id", u.get("id")): u for u in units}
    result = set()
    for binding in bindings:
        parent, target = binding["parent_unit_id"], binding["operation_id"]
        unit = physical.get(parent, {})
        order = unit.get("order_id", unit.get("order"))
        for fact in executions:
            if fact.order_id != order or fact.unit_id and fact.unit_id != parent:
                continue
            if not (fact.assignment_locked() or fact.actual_starts_at or fact.actual_ends_at):
                continue
            if target in (fact.operation_id, fact.operation_instance_id) or fact.operation_id == f"{target}/{parent}":
                result.add((parent, target))
    return result


def binding_gaps(graph, orders=None):
    units = {u["unit_id"]: u for u in graph.units}
    owned = {uid for kit in graph.assemblies for slot in kit["slots"] for uid in slot["bound_unit_ids"]}
    locks = marriage_locks(graph.units, graph.assemblies, (*graph.executions.values(), *graph.shared_executions))
    pool = [u for uid, u in sorted(units.items()) if uid not in owned and u["unit_kind"] == "subassembly"
            and u.get("parent_unit_id") is None and u["status"] == "normal"]
    for kit in graph.assemblies:
        if orders is not None and units.get(kit["parent_unit_id"], {}).get("order_id") not in orders:
            continue
        for slot in kit["slots"]:
            old = slot["bound_unit_ids"]
            keep = tuple(uid for uid in old if units.get(uid, {}).get("status") == "normal")
            missing = slot["quantity"] - len(keep)
            if missing <= 0:
                continue
            policy = slot.get("binding_policy", kit.get("binding_policy", "locked" if old else "rebindable"))
            eligible = ()
            replaceable = all(units.get(uid, {}).get("status") in ("normal", "hold", "scrapped") for uid in old)
            if replaceable and policy == "rebindable" and slot_key(kit, slot)[:2] not in locks:
                eligible = tuple(u["unit_id"] for u in pool if u["attributes"].get("item_id") in slot["compatible_types"])
            yield kit, slot, missing, eligible


def project_bindings(units, assemblies, changes):
    """Return an isolated JSON projection; callers validate changes against source facts first."""
    units, assemblies = _normalize(units), _normalize(assemblies)
    records = {u.get("unit_id", u.get("id")): u for u in units}
    slots = {slot_key(kit, slot): (kit, slot) for kit in assemblies for slot in kit["slots"]}
    updated = set()
    for change in changes:
        key = change["parent_unit_id"], change["operation_id"], change["slot_id"]
        kit, slot = slots[key]
        old, new = set(slot["bound_unit_ids"]), list(change["proposed_bound_unit_ids"])
        for uid in old - set(new):
            records[uid]["parent_unit_id"] = None
        for uid in new:
            records[uid]["parent_unit_id"] = key[0]
        slot["bound_unit_ids"] = new
        updated.add(key[:2])
    for kit in assemblies:
        if (kit["parent_unit_id"], kit["operation_id"]) in updated:
            kit["kitting_ready"] = all(len(s["bound_unit_ids"]) == s["quantity"] and
                                       all(records[uid]["status"] == "normal" for uid in s["bound_unit_ids"])
                                       for s in kit["slots"])
    return units, assemblies


def proposed_graph(graph, changes):
    if not changes:
        return graph
    units, kits = project_bindings(graph.units, graph.assemblies, changes)
    planning = graph.planning
    if flow := planning.flow:
        parents = {u["unit_id"]: u["parent_unit_id"] for u in units}
        flow = replace(flow, units=tuple(replace(u, parent_unit_id=parents[u.id]) for u in flow.units), assemblies=kits)
        planning = replace(planning, flow=flow)
    return replace(graph, units=units, assemblies=kits, planning=planning)
