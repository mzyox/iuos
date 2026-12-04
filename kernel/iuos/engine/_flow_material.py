"""Prove stock shortfalls at the latest feasible issue times."""

from bisect import bisect_right
from collections import defaultdict
from itertools import accumulate

from iuos.domain.flow import model_input
from iuos.domain.flow_instances import flow_key
from iuos.domain.instances import instance_key
from ._flow_stock import _quantity, _rows, _supplies, _text
from ._lot_shortages import flow_shortages, needs_lot_diagnosis


def _demands(requirements, units, stage):
    by_option = defaultdict(dict)
    demands = {}
    for row in requirements:
        option, item = _text(row, "option"), _text(row, "item")
        if row.get("stage") != stage:
            raise ValueError(f"Material stage must be {stage}")
        if row.get("consume_at") != "start":
            raise ValueError("Material consume_at must be start")
        if item in by_option[option]:
            raise ValueError(f"Duplicate material requirement for option {option} and item {item}")
        by_option[option][item] = _quantity(row)
        demands.setdefault(item, {})
    if not by_option:
        return demands
    for unit in units:
        for option in dict.fromkeys(unit["options"]):
            for item, quantity in by_option.get(option, {}).items():
                use = demands[item]
                uid = unit["id"]
                use[uid] = use.get(uid, 0) + quantity
    return demands


def _material_inputs(scene):
    if "materials" not in scene:
        return {}, {}
    materials = scene["materials"]
    if not isinstance(materials, dict):
        raise ValueError("materials must be an object")
    return (_demands(_rows(materials, "requirements"), scene["units"], scene["stages"][-1]),
            _supplies(_rows(materials, "supplies"), scene))


def _deadline_shortage(units, demand, receipts, deadline, cycle):
    times = [row["available_s"] for row in receipts]
    stock = [0, *accumulate(row["quantity"] for row in receipts)]
    # Any m units could occupy the first m starts, so only the m smallest demands are guaranteed.
    required = list(accumulate(sorted(demand[uid] for uid in units)))
    strongest = None
    largest_deficit = 0
    for slots_after, quantity in enumerate(reversed(required), start=1):
        cutoff = deadline - slots_after * cycle
        # A start before the shift would be impossible regardless of material stock.
        if cutoff < 0:
            break
        next_index = bisect_right(times, cutoff)
        available = stock[next_index]
        deficit = quantity - available
        # The scan starts at the latest cutoff, so keep the first equal deficit.
        if deficit > largest_deficit:
            largest_deficit = deficit
            strongest = cutoff, quantity, available, next_index
    if strongest is None:
        return None
    cutoff, quantity, available, next_index = strongest
    next_supply = None
    if next_index < len(receipts):
        batch = receipts[next_index]
        next_supply = {field: batch[field]
                       for field in ("id", "available_at", "available_s", "quantity", "source_doc")}
    return dict(latest_consume_s=cutoff, required_qty=quantity, available_qty=available,
                shortage_qty=largest_deficit, next_supply=next_supply)


def _remaining_stock(receipts, issued):
    for receipt in receipts:
        used = min(receipt["quantity"], issued)
        issued -= used
        if used < receipt["quantity"]:
            yield {**receipt, "quantity": receipt["quantity"] - used}


def diagnose_material_shortages(scene, horizon_s=None, *, executions=(), soft=False) -> list[dict]:
    """Return the strongest deficit proven for each material by deadlines and final-stage cycle time."""
    scene = model_input(scene)
    horizon = scene["horizon_s"]
    if horizon_s is not None:
        if type(horizon_s) is not int or horizon_s <= 0:
            raise ValueError("Requested horizon_s must be a positive integer")
        horizon = min(horizon, horizon_s)
    if soft:
        scene = dict(scene, orders=[dict(o, due_s=horizon) for o in scene["orders"]])
    if needs_lot_diagnosis(scene):
        return flow_shortages(scene, horizon, executions)
    demands, supplies = _material_inputs(scene)
    if not any(demands.values()):
        return []
    cycle = next(line["cycle_s"] for line in scene["lines"].values() if line["stage"] == scene["stages"][-1])
    deadlines = {order["id"]: min(horizon, order["due_s"]) for order in scene["orders"]}
    order_ids = {unit["id"]: unit["order"] for unit in scene["units"]}
    final_keys = {flow_key(unit, scene["stages"][-1]) for unit in scene["units"]}
    issued = {row.unit_id for row in executions if row.assignment_locked() and instance_key(row) in final_keys}
    shortages = []
    for item, demand in sorted(demands.items()):
        deadline_groups = defaultdict(list)
        used = sum(demand.get(uid, 0) for uid in issued)
        receipts = list(_remaining_stock(supplies.get(item, ()), used))
        for uid in demand.keys() - issued:
            deadline_groups[deadlines[order_ids[uid]]].append(uid)
        affected = []
        strongest = None
        strongest_key = (0, 0)
        for deadline, units in sorted(deadline_groups.items()):
            affected.extend(units)
            shortage = _deadline_shortage(affected, demand, receipts, deadline, cycle)
            if shortage is None:
                continue
            key = shortage["shortage_qty"], shortage["latest_consume_s"]
            if key > strongest_key:
                strongest_key = key
                strongest = dict(item=item, orders=sorted({order_ids[uid] for uid in affected}),
                                 deadline_s=deadline, units=sorted(affected), **shortage)
        if strongest is not None:
            shortages.append(strongest)
    return shortages
