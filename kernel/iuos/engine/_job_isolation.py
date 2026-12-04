"""Bind active discrete order operations to physical units when a disposition splits the batch."""
from collections import defaultdict
from dataclasses import replace

from iuos.domain import OperationSpec, sha256_hex
from iuos.domain.instances import default_instance_id, instance_reference
from iuos.domain.unit_isolation import isolation_rows
from ._strategy import CoverageError


def _rows_by_unit(graph, oid, units):
    result = defaultdict(list)
    for row in graph.executions.values():
        if row.order_id != oid or not row.assignment_locked():
            continue
        uid = row.unit_id or (units[0]["unit_id"] if len(units) == 1 else "")
        if not uid:
            raise CoverageError("discrete_job_shop", {"ambiguous_operation_instance": [row.execution_id]})
        result[uid].append(row)
    return result


def _unit_ops(process, unit, locked):
    uid = unit["unit_id"]
    bindings = unit.get("operation_instances") or ()
    instances, result = {}, []
    for n, spec in enumerate(process.operations):
        binding = bindings[n] if n < len(bindings) else {}
        fixed = next((r for r in locked if r.operation_id == spec.operation_id and r.visit_index == spec.visit_index), None)
        ident = (fixed.operation_instance_id if fixed else binding.get("operation_instance_id") or
                 (spec.operation_instance_id if spec.unit_id == uid else default_instance_id(spec.operation_id, uid, spec.visit_index)))
        instances[spec.operation_instance_id] = ident
        result.append(replace(spec, unit_id=uid, operation_instance_id=str(ident),
                              route_version=binding.get("route_version", unit.get("route_version", spec.route_version))))
    return tuple(replace(op, predecessor_ids=tuple(instances[instance_reference(process.operations, ref)]
                                                   for ref in op.predecessor_ids)) for op in result)


def _histories(process, records):
    for row in records:
        spec = next((op for op in process.operations if op.operation_id == row.operation_id
                     and op.visit_index == row.visit_index), None)
        if spec is None:
            spec = OperationSpec(row.operation_id, row.operation_id, duration_s=1)
        yield replace(spec, operation_instance_id=str(row.operation_instance_id), unit_id=row.unit_id,
                      route_version=row.route_version, visit_index=row.visit_index, predecessor_ids=(), min_lag_s=0,
                      parameters={k: v for k, v in spec.parameters.items() if k != "max_wait_s"})


def _selected(units, records, quantity, preferred):
    return sorted((u for u in units if u["status"] == "normal"),
                  key=lambda u: (u["unit_id"] not in preferred, -len(records[u["unit_id"]]), u["unit_id"]))[:quantity]


def _split_order(graph, order, units, preferred):
    process = graph.processes[order.process_key]
    records = _rows_by_unit(graph, order.order_id, units)
    normal = _selected(units, records, order.quantity, preferred)
    selected = {u["unit_id"] for u in normal}
    groups = [_unit_ops(process, u, records[u["unit_id"]]) for u in normal]
    history = tuple(op for uid, facts in records.items() if uid not in selected for op in _histories(process, facts))
    return replace(process, operations=tuple(op for group in groups for op in group) + history), selected


def _demands(demand, order, process, expanded, units, original):
    ref = instance_reference(process.operations, demand.operation_id)
    spec = next((op for op in process.operations if op.operation_instance_id == ref), None)
    if spec is None:
        raise ValueError(f"Missing material issue operation {ref}")
    visits = sorted((op for op in expanded.operations if op.operation_id == spec.operation_id
                     and op.visit_index == spec.visit_index), key=lambda op: op.unit_id)
    if demand.option_code:
        visits = [op for op in visits if demand.option_code in units[op.unit_id].get("options", ())]
        quantity = original.get(demand.demand_id, {}).get("quantity")
        if quantity is None:
            matches = sum(demand.option_code in u.get("options", ()) for u in units.values())
            quantity, remainder = divmod(demand.quantity, matches or 1)
            if remainder:
                raise ValueError(f"Material demand cannot be split across matching units: {demand.demand_id}")
        amount, extra = quantity, 0
    else:
        amount, extra = divmod(demand.quantity, max(order.quantity, len(visits)))
    demand_id = demand.demand_id or "demand-" + sha256_hex(demand)
    for i, visit in enumerate(visits):
        if count := amount + int(i < extra):
            yield replace(demand, demand_id=demand_id, operation_id=str(visit.operation_instance_id), quantity=count)


def _check_ownership(graph, affected):
    owners = {unit["unit_id"]: unit["order_id"] for unit in graph.units}
    for row in (*graph.executions.values(), *graph.schedules.values(), *graph.shared_executions):
        owner = owners.get(row.unit_id)
        if row.unit_id and (owner in affected or row.order_id in affected) and owner != row.order_id:
            raise CoverageError("discrete_job_shop", {
                "ambiguous_operation_instance": [f"{row.order_id}/{row.operation_instance_id}: unit {row.unit_id} belongs to {owner}"]})


def job_graph(graph, preferences=None):
    by_order = defaultdict(list)
    for unit in isolation_rows(graph):
        if unit.get("unit_kind", "primary") == "primary":
            by_order[unit["order_id"]].append(unit)
    changed = {k for k, units in by_order.items() if any(u["status"] in ("hold", "scrapped") for u in units)}
    if not changed:
        return graph
    _check_ownership(graph, changed)
    processes, orders = dict(graph.processes), dict(graph.orders)
    selected = {}
    for oid in changed:
        order = orders[oid]
        process, selected[oid] = _split_order(graph, order, by_order[oid], (preferences or {}).get(oid, ()))
        key = "unit-routes-" + sha256_hex((oid, process))
        orders[oid] = replace(order, process_instance_id=key)
        processes[key] = process
    stock = graph.planning.time_phased_materials
    demands = []
    original = {r["demand_id"]: r for r in graph.material_requirements}
    for row in stock.requirements:
        if row.order_id in changed:
            order = graph.orders[row.order_id]
            expanded = processes[orders[row.order_id].process_key]
            units = {u["unit_id"]: u for u in by_order[row.order_id]}
            demands.extend(_demands(row, order, graph.processes[order.process_key], expanded, units, original))
        else:
            demands.append(row)
    units = tuple(u for u in graph.units if u["order_id"] not in changed or u["status"] != "normal"
                  or u["unit_id"] in selected[u["order_id"]])
    return replace(graph, orders=orders, processes=processes, units=units,
                   planning=replace(graph.planning, time_phased_materials=replace(stock, requirements=tuple(demands))))


def split_order(graph, order_id):
    return any(u["order_id"] == order_id and u.get("unit_kind", "primary") == "primary"
               and u["status"] in ("hold", "scrapped") for u in graph.units)


def active_groups(graph, order_id):
    order = graph.orders[order_id]
    process = graph.processes[order.process_key]
    if not split_order(graph, order_id):
        return (process.operations,)
    selected = {u["unit_id"] for u in graph.units if u["order_id"] == order_id and u["status"] == "normal"}
    groups = defaultdict(list)
    for op in process.operations:
        if op.unit_id in selected:
            groups[op.unit_id].append(op)
    return tuple(groups.values())


def buffer_transfers(graph, order, zone):
    for operations in active_groups(graph, order):
        yield tuple(instance_reference(operations, ref) for ref in (zone.upstream, zone.downstream))
