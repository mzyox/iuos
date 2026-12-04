"""Bind material demand and job-shop variables to physical visits in a static assembly tree."""

from collections import defaultdict
from dataclasses import replace

from iuos.domain import MaterialDemand, MaterialSupply, TimePhasedMaterials, sha256_hex
from iuos.domain.assembly import assembly_routes
from iuos.domain.instances import instance_key


def active_routes(graph, admitted=None):
    routes = assembly_routes(graph)
    facts = {instance_key(r) for r in graph.executions.values() if r.assignment_locked()}
    units = {u["unit_id"]: u for u in graph.units}
    inactive = {uid for uid, u in units.items() if u["status"] in ("hold", "scrapped")}
    if admitted is not None:
        inactive.update(uid for uid, u in units.items() if u["unit_kind"] == "primary" and uid not in admitted)
    return {uid: tuple(op for op in route if uid not in inactive or (units[uid]["order_id"], op.operation_instance_id) in facts)
            for uid, route in routes.items()}


def _material_rows(graph):
    if graph.material_requirements or graph.material_supplies:
        lots = [MaterialSupply(s["supply_id"], s["item_id"], s["available_s"], s["available"], s["source_doc"],
                               s["warehouse_id"], s["warehouse_id"], s.get("order_id"), s.get("operation_id"),
                               s.get("requires_warehouse_lock", False)) for s in graph.material_supplies
                if s["available"] and s["warehouse_kind"] == "source"]
        return graph.material_requirements, lots
    if flow := graph.planning.flow:
        source = flow.time_phased_materials
        if source is None:
            return (), ()
        demands = [dict(r, demand_id=r.get("demand_id") or "demand-" + sha256_hex(r), item_id=r.get("item_id", r["item"]),
                        operation_id=r["stage"], option_code=r.get("option")) for r in source.requirements]
        lots = [MaterialSupply(s["id"], s.get("item_id", s["item"]), s["available_s"], s["quantity"], s["source_doc"],
                               s.get("warehouse_id", ""), s.get("warehouse_id", ""), s.get("order_id"), s.get("operation_id"),
                               s.get("requires_warehouse_lock", False)) for s in source.supplies]
        return demands, lots
    source = graph.planning.time_phased_materials
    return [dict(order_id=r.order_id, operation_id=r.operation_id, item_id=r.item, quantity=r.quantity,
                 demand_id=r.demand_id or "demand-" + sha256_hex(r), consume_at=r.consume_at, option_code=r.option_code,
                 requires_warehouse_lock=r.requires_warehouse_lock, allowed_warehouse_ids=r.allowed_warehouse_ids or (r.warehouse,))
            for r in source.requirements], source.supplies


def _inventory(graph, routes):
    materials, lots = _material_rows(graph)
    units = {u["unit_id"]: u for u in graph.units}
    demands = []
    for row in materials:
        if not row["quantity"]:
            continue
        option, order = row.get("option_code"), row.get("order_id")
        visits = [(units[uid]["order_id"], uid, op.operation_instance_id) for uid, route in sorted(routes.items())
                  if (not order or units[uid]["order_id"] == order) and (not option or option in units[uid]["options"])
                  for op in route if row["operation_id"] in (op.operation_id, op.operation_instance_id)]
        if not visits:
            continue
        denom = max(len(visits), graph.orders[order].quantity) if order and not option else 1
        amount, extra = divmod(row["quantity"], denom)
        allowed = tuple(row.get("allowed_warehouse_ids", ("",)))
        for index, (oid, _, ident) in enumerate(visits):
            if qty := amount + int(index < extra):
                demands.append(MaterialDemand(oid, ident, row["item_id"], qty, allowed[0] if len(allowed) == 1 else "",
                                              row.get("consume_at", "start"), allowed, option or "", row["demand_id"],
                                              row.get("requires_warehouse_lock", False)))
    return TimePhasedMaterials(demands, lots)


def project_assembly(graph, routes):
    by_order = defaultdict(list)
    for unit in graph.units:
        by_order[unit["order_id"]].extend(routes.get(unit["unit_id"], ()))
    orders, processes = dict(graph.orders), dict(graph.processes)
    for oid, order in orders.items():
        process = processes[order.process_key]
        pid = "assembly-" + sha256_hex((oid, by_order[oid]))
        processes[pid] = replace(process, operations=tuple(by_order[oid]))
        orders[oid] = replace(order, process_instance_id=pid)
    planning = replace(graph.planning, inter_stage_buffers=(), time_phased_materials=_inventory(graph, routes))
    return replace(graph, orders=orders, processes=processes, planning=planning)
