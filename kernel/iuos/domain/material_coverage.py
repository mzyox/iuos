"""Identify material timing, warehouse eligibility and earmarks in planning inputs."""

from collections import defaultdict


def _check_pool(sources, pools, item, locations, name):
    allowed = frozenset(locations)
    if len(allowed) > 1:
        sources["multi_warehouse_overlap"].add(name)
    for location in allowed:
        group, other = pools[item].setdefault(location, (allowed, name))
        if group != allowed:
            sources["multi_warehouse_overlap"].update((name, other))


def _discrete_demands(graph, sources, pools):
    stock = graph.planning.time_phased_materials
    for demand in stock.requirements:
        sources["time_phased_material"].add(demand.item)
        if demand.consume_at == "end":
            sources["material_consume_at_end"].add(demand.item)
        if demand.order_id and not demand.option_code:
            sources["order_scoped_material"].add(demand.order_id)
        order = graph.orders.get(demand.order_id)
        process = graph.processes.get(order.process_key) if order else None
        if process and any(demand.operation_id in op.predecessor_ids for op in process.operations):
            sources["intermediate_material_issue"].add(demand.operation_id)
        _check_pool(sources, pools, demand.item, demand.allowed_warehouse_ids, demand.item)
    for supply in stock.supplies:
        if supply.quantity and (supply.order_id or supply.operation_id):
            sources["earmarked_supply"].add(supply.id)


def material_sources(graph, sources):
    pools = defaultdict(dict)
    for row in graph.material_requirements:
        if not row["quantity"]:
            continue
        name = row["demand_id"]
        sources["time_phased_material"].add(name)
        if row.get("consume_at") == "end":
            sources["material_consume_at_end"].add(name)
        if row.get("order_id"):
            sources["order_scoped_material"].add(name)
        _check_pool(sources, pools, row["item_id"], row["allowed_warehouse_ids"], name)
    for row in graph.material_supplies:
        if row["available"] and (row.get("order_id") or row.get("operation_id")):
            sources["earmarked_supply"].add(row["supply_id"])
    if not graph.planning.flow:
        _discrete_demands(graph, sources, pools)
    elif stock := graph.planning.flow.time_phased_materials:
        for row in stock.requirements:
            _check_pool(sources, pools, row.get("item_id", row["item"]), row.get("allowed_warehouse_ids", ()), row["item"])
        for row in stock.supplies:
            if row["quantity"] and (row.get("order_id") or row.get("operation_id")):
                sources["earmarked_supply"].add(row["id"])
