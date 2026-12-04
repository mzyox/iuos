"""Reconstruct expected discrete visits and material issues from physical unit routes."""

from collections import defaultdict
from dataclasses import replace

from iuos.domain import MaterialDemand, sha256_hex
from iuos.domain.instances import instance_key
from ._marriage_audit import audit_routes


def job_visits(graph):
    routes = audit_routes(graph)
    fixed = {instance_key(row) for row in graph.executions.values() if row.assignment_locked()}
    by_order = defaultdict(list)
    for unit in graph.units:
        oid = unit["order_id"]
        for spec in routes[unit["unit_id"]]:
            if unit["status"] not in ("hold", "scrapped") or (oid, spec.operation_instance_id) in fixed:
                by_order[oid].append(spec)
    return by_order


def _demands(graph):
    if graph.material_requirements:
        for row in graph.material_requirements:
            if type(row["quantity"]) is not int or row["quantity"] < 0:
                raise ValueError(f"Invalid material quantity for demand {row['demand_id']}")
            if row["quantity"]:
                yield MaterialDemand(row.get("order_id", ""), row["operation_id"], row["item_id"], row["quantity"],
                                     consume_at=row.get("consume_at", "start"), option_code=row.get("option_code", ""),
                                     allowed_warehouse_ids=row["allowed_warehouse_ids"], demand_id=row["demand_id"])
    else:
        yield from graph.planning.time_phased_materials.requirements


def job_material_requirements(graph, by_order):
    options = {row["unit_id"]: row.get("options", ()) for row in graph.units}
    for demand in _demands(graph):
        if type(demand.quantity) is not int or demand.quantity <= 0:
            raise ValueError(f"Invalid material quantity for demand {demand.demand_id}")
        matches = [(oid, op) for oid, path in by_order.items() if not demand.order_id or oid == demand.order_id
                   for op in path if demand.operation_id in (op.operation_id, op.operation_instance_id)
                   and (not demand.option_code or demand.option_code in options[op.unit_id])]
        # Visit order within each unit is authoritative when distributing an order-level remainder.
        matches.sort(key=lambda match: match[1].unit_id)
        for index, (oid, op) in enumerate(matches):
            quantity = demand.quantity
            if demand.order_id and not demand.option_code:
                count = max(len(matches), graph.orders[oid].quantity)
                share, remainder = divmod(quantity, count)
                quantity = share + int(index < remainder)
            if quantity:
                yield replace(demand, order_id=oid, operation_id=op.operation_instance_id, quantity=quantity,
                              demand_id=demand.demand_id or "demand-" + sha256_hex(demand))
