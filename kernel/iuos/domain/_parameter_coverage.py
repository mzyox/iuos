"""Verify machine cycle and BOM parameters against typed planning inputs."""

from collections import defaultdict
from fractions import Fraction
from typing import Mapping


def _matching_cycles(op, flow):
    cycles = op.parameters["resource_cycle_s"]
    return isinstance(cycles, Mapping) and flow is not None and all(
        type(duration) is int and duration > 0 and rid in flow.lines
        and flow.lines[rid].stage == op.operation_id and flow.lines[rid].cycle_s == duration
        for rid, duration in cycles.items())


def _projected_components(process, graph):
    components = process.parameters["component_requirements"]
    if not isinstance(components, tuple):
        return False
    if not components:
        return True
    if graph.snapshot_id is None:
        # Native inventory has already netted posted issues and WIP against the
        # gross BOM. It publishes its own authoritative inventory revision.
        return any(key.startswith("inventory:") for key in graph.version_tokens)
    rates = defaultdict(Fraction)
    try:
        for row in components:
            quantity, output = (Fraction(str(row[key])) for key in ("quantity", "output_qty"))
            if quantity <= 0 or output <= 0:
                return False
            rates[row["operation_id"], row["item"]] += quantity / output
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        return False
    gross = defaultdict(int)
    for row in graph.material_requirements:
        gross[row.get("order_id"), row["operation_id"], row["item_id"]] += row["gross_quantity"]
    orders = [order for order in graph.orders.values() if graph.processes.get(order.process_key) == process]
    return bool(orders) and all(gross[order.order_id, op, item] == order.quantity * rate
                                for order in orders for (op, item), rate in rates.items())
