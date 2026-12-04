"""Physical visits and static component bindings in a frozen assembly tree."""

from collections import Counter, defaultdict
from dataclasses import replace
from graphlib import CycleError, TopologicalSorter

from .assembly_rebinding import binding_gaps
from .instances import default_instance_id
from .rework import routed_units


def assembly_mode(graph):
    """Select physical-unit scheduling for assembly trees and repair routes."""
    flow = graph.planning.flow
    return bool(graph.assemblies or routed_units(graph.units, flow is not None)
                or flow and graph.units and any(len(set(u.route)) < len(u.route) for u in flow.units))


def missing_assembly_orders(graph, scope):
    """Find routed handoffs whose two operation clocks straddle the selected orders."""
    units = {u["unit_id"]: u for u in graph.units}
    missing = set()
    for kit in graph.assemblies:
        parent = units.get(kit["parent_unit_id"])
        if parent is None:
            continue
        for slot in kit["slots"]:
            for uid in slot["bound_unit_ids"]:
                child = units.get(uid)
                if child and child["route"]:
                    orders = {parent["order_id"], child["order_id"]}
                    if orders & scope:
                        missing.update(orders - scope)
    return sorted(missing)


def _visits(unit, operations):
    uid, occurrences, latest = unit["unit_id"], Counter(), {}
    prior = None
    catalog = {r.operation_instance_id: r for r in operations}
    bindings = unit.get("operation_instances", ())
    if bindings and len(bindings) != len(unit["route"]):
        raise ValueError(f"Incomplete operation bindings for {uid}")
    for i, ref in enumerate(unit["route"]):
        declared = bindings[i] if bindings else {}
        op = catalog.get(ref)
        stage = declared.get("operation_id", op.operation_id if op else ref)
        occurrences[stage] += 1
        visit = declared.get("visit_index", op.visit_index if op and ref != stage else occurrences[stage])
        choices = [v for v in operations if v.operation_id == stage and v.unit_id in ("", uid)]
        if not op or op.operation_id != stage or op.unit_id not in ("", uid) or ref == stage:
            choices = [v for v in choices if v.visit_index == visit] or choices
            choices = [v for v in choices if v.unit_id == uid] or choices
            if len(choices) != 1:
                raise ValueError(f"Unresolved route visit {uid}/{ref}")
            op = choices[0]
        if declared.get("unit_id", uid) != uid:
            raise ValueError(f"Conflicting unit on {uid}/{ref}")
        base = default_instance_id(stage, op.unit_id, op.visit_index)
        ident = declared.get("operation_instance_id") or (str(op.operation_instance_id) if op.operation_instance_id != base
                                                          else default_instance_id(stage, uid, visit))
        predecessors = [latest.get(p, p) for p in op.predecessor_ids]
        if i and (unit.get("status") in ("repair", "rework") or occurrences[stage] > 1) and prior not in predecessors:
            predecessors.append(prior)
        yield replace(op, unit_id=uid, operation_instance_id=ident, visit_index=visit, predecessor_ids=predecessors,
                      route_version=declared.get("route_version", unit.get("route_version", op.route_version)))
        latest[stage] = ident
        prior = ident


def unit_visits(graph):
    routes = {}
    for unit in graph.units:
        order = graph.orders[unit["order_id"]]
        routes[unit["unit_id"]] = tuple(_visits(unit, graph.processes[order.process_key].operations))
    return routes


def assembly_routes(graph):
    """Only an implicit predecessor of the bound marriage can stand for child work."""
    routes = unit_visits(graph)
    units = {u["unit_id"]: u for u in graph.units}
    aliases = defaultdict(set)
    for binding in graph.assemblies:
        uid, marriage = binding["parent_unit_id"], binding["operation_id"]
        unit = units.get(uid)
        if not unit or unit.get("operation_instances"):
            continue
        stages = {op.operation_id for slot in binding["slots"] for child in slot["bound_unit_ids"]
                  for op in routes.get(child, ())}
        for i, target in enumerate(routes[uid]):
            if marriage not in (target.operation_id, target.operation_instance_id):
                continue
            for j, op in enumerate(routes[uid][:i]):
                stage, ident = op.operation_id, op.operation_instance_id
                if (stage in stages and stage != target.operation_id and unit["route"][j] == stage
                        and ident == default_instance_id(stage, uid) and {stage, ident}.intersection(target.predecessor_ids)):
                    aliases[uid].add(ident)
    return {uid: tuple(op for op in visits if op.operation_instance_id not in aliases[uid]) for uid, visits in routes.items()}


def _problem(kind, subject, reason, **details):
    return dict(constraint=kind, object_id=subject, reason=reason, **details)


def _trees(units):
    vertices = {}
    for uid, row in units.items():
        parent = row.get("parent_unit_id")
        if parent is not None and (parent not in units or row["unit_kind"] != "subassembly"):
            yield _problem("subassembly_routing", uid, "invalid parent unit", parent_unit_id=parent)
        vertices[uid] = (parent,) if parent else ()
    try:
        TopologicalSorter(vertices).prepare()
    except CycleError as exc:
        yield _problem("assembly_kitting", exc.args[1][0], "cyclic parent-child tree", cycle=exc.args[1])


def _slot_checks(units, binding, slot, owners):
    parent, sid = binding["parent_unit_id"], slot["slot_id"]
    ids = slot["bound_unit_ids"]
    if type(slot["quantity"]) is not int or slot["quantity"] < 1 or len(ids) > slot["quantity"]:
        yield _problem("assembly_kitting", parent, "invalid slot cardinality", slot_id=sid)
    for uid in ids:
        child = units.get(uid)
        if (not child or child["unit_kind"] != "subassembly" or child.get("parent_unit_id") != parent
                or child.get("attributes", {}).get("item_id") not in slot["compatible_types"]):
            yield _problem("assembly_kitting", parent, "incompatible bound child", slot_id=sid, child_unit_id=uid)
        elif owners[uid] != 1:
            yield _problem("assembly_kitting", parent, "child is bound more than once", slot_id=sid, child_unit_id=uid)
        elif child["status"] != "normal" and slot.get("binding_policy", binding.get("binding_policy", "locked")) == "locked":
            yield _problem("component_shortage", parent, "bound child unavailable", slot_id=sid, child_unit_id=uid,
                           status=child["status"])


def _unfillable(missing):
    # Maximum bipartite matching distinguishes an actual shortage from an available substitution.
    owner = {}
    def claim(index, seen):
        for uid in missing[index][3]:
            if uid in seen:
                continue
            seen.add(uid)
            if uid not in owner or claim(owner[uid], seen):
                owner[uid] = index
                return True
        return False
    for i, (binding, slot, gap, choices) in enumerate(missing):
        matched = 0
        while matched < gap and claim(i, set()):
            matched += 1
        if matched < gap:
            yield _problem("component_shortage", binding["parent_unit_id"], "unfilled slot", slot_id=slot["slot_id"],
                           required=slot["quantity"], missing=gap - matched, available_substitutes=choices)


def binding_failures(graph, orders=None):
    units = {r["unit_id"]: r for r in graph.units}
    owners = Counter(uid for b in graph.assemblies for s in b["slots"] for uid in s["bound_unit_ids"])
    problems = list(_trees(units))
    marriages = set()
    for b in graph.assemblies:
        parent, marriage = b["parent_unit_id"], b["operation_id"]
        key = (parent, marriage)
        unit = units.get(parent, {})
        if orders is not None and unit and unit["order_id"] not in orders:
            continue
        aliases = {r.get("operation_id") for r in unit.get("operation_instances", ())}
        if key in marriages or marriage not in {*unit.get("route", ()), *aliases}:
            problems.append(_problem("assembly_kitting", parent, "invalid marriage operation", operation_id=marriage))
        marriages.add(key)
        ids = [slot["slot_id"] for slot in b["slots"]]
        if not ids or len(set(ids)) != len(ids):
            problems.append(_problem("assembly_kitting", parent, "invalid slot identifiers", operation_id=marriage))
        for slot in b["slots"]:
            problems.extend(_slot_checks(units, b, slot, owners))
        if not b["kitting_ready"] and all(len(s["bound_unit_ids"]) == s["quantity"] and all(
                units.get(uid, {}).get("status") == "normal" for uid in s["bound_unit_ids"]) for s in b["slots"]):
            problems.append(_problem("assembly_kitting", parent, "source reports kitting is incomplete"))
    problems.extend(_unfillable(list(binding_gaps(graph, orders))))
    return tuple(problems)


def dynamic_bindings(graph):
    return tuple(kit["parent_unit_id"] for kit, _, _, choices in binding_gaps(graph) if choices)


def _handoffs(graph):
    for kit in graph.assemblies:
        for slot in kit["slots"]:
            for uid in slot["bound_unit_ids"]:
                yield uid, kit["operation_id"]
    for kit, _, _, choices in binding_gaps(graph):
        for uid in choices:
            yield uid, kit["operation_id"]


def opening_marriage(graph, uid, downstream):
    """An opening component can feed a static or eligible prospective marriage."""
    return (uid, downstream) in _handoffs(graph)


def marriage_buffers(graph):
    """Single ordered lanes carrying a terminal child operation into its bound marriage."""
    if not graph.assemblies:
        return set()
    flow = graph.planning.flow
    zones = flow.inter_stage_buffers if flow else {b.buffer_id: b for b in graph.planning.inter_stage_buffers}
    routes = assembly_routes(graph)
    handoffs = set(_handoffs(graph))
    transfers = {(routes[uid][-1].operation_id, target) for uid, target in handoffs if routes.get(uid)}
    return {b["buffer_id"] for b in graph.buffers if b["buffer_id"] in zones and b["kind"] in ("fifo_lane", "soak_rack")
            and len(b["lanes"]) == 1 and b["resequence_policy"].get("allow_resequence") is False
            and b["resequence_policy"].get("max_swap_window") == 0
            and ((zones[b["buffer_id"]].upstream, zones[b["buffer_id"]].downstream) in transfers or any(
                not routes.get(uid) and (uid, zones[b["buffer_id"]].downstream) in handoffs
                for uid in b.get("opening_occupants", b["occupants"])))}
