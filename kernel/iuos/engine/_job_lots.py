"""Bind discrete operation-instance clocks to net material requirements."""

from collections import defaultdict

from iuos.domain import sha256_hex
from iuos.domain.instances import instance_key, order_reference
from ._allocations import allocations_by_operation
from ._execution_windows import locked_window, rolling_window, shift_second
from ._lot_model import Issue, Lot, constrain_lots


def job_lots(materials):
    for row in materials.supplies:
        if type(row.quantity) is not int or row.quantity <= 0 or type(row.available_s) is not int:
            raise ValueError(f"Invalid receipt {row.id}")
        yield Lot(row.id, row.item, row.warehouse_id or row.warehouse, row.available_s, row.quantity,
                  row.order_id, row.operation_id, row.source_doc)


def job_issues(graph, bounds, origin, as_of):
    stock = graph.planning.time_phased_materials
    actuals = {instance_key(r): r for r in (*graph.executions.values(), *graph.shared_executions) if r.assignment_locked()}
    allocations = allocations_by_operation(graph.schedules)
    selected = {key[0] for key in bounds}
    units = defaultdict(set)
    for unit in graph.units:
        if unit.get("unit_kind", "primary") == "primary":
            units[unit["order_id"]].add(unit["unit_id"])
    for row in stock.requirements:
        key = order_reference(graph, row.order_id, row.operation_id)
        if key in bounds:
            op, uid, start, end = bounds[key]
            instant = end if row.consume_at == "end" else start
        elif fact := actuals.get(key):
            op, uid = fact.operation_id, fact.unit_id
            if row.consume_at == "end":
                allocation = allocations.get(key)
                _, finish = rolling_window(fact, as_of, allocation) if as_of else locked_window(fact, allocation)
                instant = shift_second(finish.isoformat(), origin)
            else:
                instant = shift_second(fact.actual_starts_at, origin)
        elif row.order_id in selected:
            raise ValueError(f"Missing material issue operation {key}")
        else:
            continue
        if not uid and len(units[key[0]]) == 1:
            uid, = units[key[0]]
        yield Issue(row.demand_id or "demand-" + sha256_hex(row), key[0], op, key[1], uid, row.item,
                    row.allowed_warehouse_ids or (row.warehouse,), row.quantity, row.consume_at, instant)


def add_job_lots(model, graph, tasks, origin, as_of, assume):
    bounds = {key: (t.spec.operation_id, (t.locked or t.spec).unit_id, t.start, t.end) for key, t in tasks.items()}
    return constrain_lots(model, job_issues(graph, bounds, origin, as_of), job_lots(graph.planning.time_phased_materials),
                          assume, "time_phased_material")
