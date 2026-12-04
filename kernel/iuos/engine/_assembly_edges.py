"""Resolve operation dependencies across physical units and static marriage slots."""

from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Transfer:
    source: tuple | None
    sink: tuple
    unit_id: str
    lag: int
    wait: int | None
    marriage: bool


def _limits(before, after, *rows):
    waits = [r["max_wait_s"] for r in (*rows, after.parameters) if r.get("max_wait_s") is not None]
    lag = max([after.min_lag_s, *((before.min_lag_s,) if before and waits else ()),
               *(r.get(k, 0) for r in rows for k in ("transfer_lag_s", "min_lag_s"))])
    return lag, min(waits, default=None)


def _matches(ref, op):
    return ref in (op.operation_id, op.operation_instance_id)


def transfers(graph, routes):
    units = {u["unit_id"]: u for u in graph.units}
    slots = defaultdict(list)
    delegated = defaultdict(list)
    for kit in graph.assemblies:
        for slot in kit["slots"]:
            for child in slot["bound_unit_ids"]:
                slots[kit["parent_unit_id"], kit["operation_id"]].append((child, kit, slot))
                for op in routes.get(child, ()):
                    delegated[kit["parent_unit_id"], op.operation_id].append((child, op))
    for uid, path in routes.items():
        for i, after in enumerate(path):
            sink = units[uid]["order_id"], after.operation_instance_id
            links = []
            bound = slots.get((uid, after.operation_id), ()) or slots.get((uid, after.operation_instance_id), ())
            for child, kit, slot in bound:
                last = routes[child][-1] if routes.get(child) else None
                source = (units[child]["order_id"], last.operation_instance_id) if last else None
                links.append(Transfer(source, sink, child, *_limits(last, after, kit, slot), True))
            terminal = {edge.source for edge in links}
            refs = list(after.predecessor_ids)
            if i and (graph.planning.flow or not refs and (units[uid]["unit_kind"] == "subassembly"
                      or (uid, path[i - 1].operation_id) in slots)):
                refs.append(path[i - 1].operation_instance_id)
            for ref in set(refs):
                local = [op for op in path[:i] if _matches(ref, op)]
                if not local and not delegated[uid, ref]:
                    local = [op for op in path if _matches(ref, op)]
                predecessors = [(uid, local[-1])] if local else delegated[uid, ref]
                for owner, before in predecessors:
                    source = units[owner]["order_id"], before.operation_instance_id
                    if source not in terminal:
                        links.append(Transfer(source, sink, owner, *_limits(before, after), False))
            yield from links


def add_edges(schedule, edges):
    for edge in edges:
        sink = schedule.tasks.get(edge.sink)
        if sink is None:
            continue
        source = schedule.tasks[edge.source] if edge.source else None
        end = source.end if source else 0
        name = "assembly_kitting" if edge.marriage else "precedence"
        info = dict(unit_id=edge.unit_id, predecessor=edge.source, min_lag_s=edge.lag)
        active = schedule.assume(name, "/".join(edge.sink), **info)
        gap = sink.start - end
        schedule.model.add(gap >= edge.lag).only_enforce_if(active)
        if edge.wait is not None:
            limit = schedule.assume("max_wait_s", "/".join(edge.sink), **info, max_wait_s=edge.wait)
            schedule.model.add(gap <= min(2**60, edge.wait)).only_enforce_if(active, limit)
