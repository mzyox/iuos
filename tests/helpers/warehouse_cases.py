"""Build complete one-machine protocol snapshots and independently encode stock issues in SMT."""

from copy import deepcopy
from datetime import datetime

import z3

from tests.fakes.coverage_cases import cut, materials, stamp
from tests.helpers.exhaustive_oracle import MaterialNeed, Problem, Station, StockLot, Task


def warehouse_view(model, quantities, lots, *, phase="start", cycle=2, horizon=12, due=None, opens=0):
    """Each quantity is an order demand (units, warehouses); lots are (id, warehouse, stock, arrival, earmarks)."""
    view = cut(model, 1)
    materials(view, by_order=True)
    demand, = view["materials"]["requirements"]
    supply, = view["materials"]["supplies"]
    order, unit = view["orders"][0], view["units"][0]
    view.update(orders=[], units=[], buffers=[], control=[c for c in view["control"] if c["resource_id"] == "machine-finish"])
    view["plant"]["horizon_s"] = horizon
    view["resources"].pop(0)
    machine = view["resources"][0]
    machine["layout"].update(upstream_ids=[], stage_order=0)
    if opens:
        machine["unavailable_windows"] = [[stamp(view, 0), stamp(view, opens)]]
    view["processes"]["operations"].pop(0)
    view["processes"]["operations"][0].update(predecessor_ids=[], duration_s=cycle)
    view["processes"]["sequence_setup"].pop("form", None)
    view["revisions"].pop("control:machine-form", None)
    needs = []
    for n, (qty, sources) in enumerate(quantities, 1):
        oid, uid = f"ORD-{n}", f"UNIT-{n}"
        deadline = horizon if due is None else due
        view["orders"].append(dict(order, order_id=oid, due_s=deadline, due_at=stamp(view, deadline)))
        view["units"].append(dict(deepcopy(unit), unit_id=uid, order_id=oid, route=["finish"]))
        needs.append(dict(demand, order_id=oid, demand_id=f"need-{n}", quantity=qty, gross_quantity=qty,
                          allowed_warehouse_ids=list(sources), consume_at=phase))
    for prefix in ("order", "schedule", "execution"):
        token = view["revisions"].pop(prefix + ":ORDER-A")
        view["revisions"].update({prefix + ":" + o["order_id"]: token for o in view["orders"]})
    stocks = [dict(supply, supply_id=key, warehouse_id=warehouse, available=count, on_hand=count,
                   available_s=at, available_at=stamp(view, at), **earmarks)
              for key, warehouse, count, at, earmarks in lots]
    view["materials"].update(requirements=needs, supplies=stocks)
    return view


def oracle_problem(view):
    origin = datetime.fromisoformat(view["plant"]["shift_start"])

    def seconds(value):
        return int((datetime.fromisoformat(value) - origin).total_seconds())

    machine, = view["resources"]
    stage, = view["processes"]["operations"]
    line = machine["resource_id"]
    closures = tuple((seconds(lo), seconds(hi)) for lo, hi in machine.get("unavailable_windows", ()))
    tasks = tuple(Task(o["order_id"], o["order_id"], stage["duration_s"], (line,)) for o in view["orders"])
    due = {o["order_id"]: o["due_s"] for o in view["orders"]}
    needs = tuple(MaterialNeed(r["order_id"], r["operation_id"], r["item_id"], r["quantity"],
                               tuple(r["allowed_warehouse_ids"]), r["consume_at"]) for r in view["materials"]["requirements"])
    lots = tuple(StockLot(s["supply_id"], s["item_id"], s["warehouse_id"], s["available"], seconds(s["available_at"]),
                          s.get("order_id", ""), s.get("operation_id", "")) for s in view["materials"]["supplies"])
    return Problem(tasks, (), {line: Station(unavailable=closures)}, view["plant"]["horizon_s"],
                   deadlines=due, hard_deadlines=True, material_needs=needs, stock_lots=lots)


def z3_optimum(view):
    """Choose a specific lot for each individual stock unit consumed and check machine occupancy."""
    solver = z3.Optimize()
    start = {o["order_id"]: z3.Int(o["order_id"]) for o in view["orders"]}
    cycle = view["processes"]["operations"][0]["duration_s"]
    finish = z3.Int("completion")
    machine, = view["resources"]
    anchor = datetime.fromisoformat(view["plant"]["shift_start"])
    for i, order in enumerate(view["orders"]):
        begins = start[order["order_id"]]
        solver.add(begins >= 0, begins + cycle <= min(order["due_s"], view["plant"]["horizon_s"]), finish >= begins + cycle)
        for prior in view["orders"][:i]:
            other = start[prior["order_id"]]
            solver.add(z3.Or(begins >= other + cycle, other >= begins + cycle))
        for lo, hi in machine.get("unavailable_windows", ()):
            lo, hi = ((datetime.fromisoformat(x) - anchor).total_seconds() for x in (lo, hi))
            solver.add(z3.Or(begins + cycle <= lo, begins >= hi))
    claims = []
    supplies = view["materials"]["supplies"]
    for row in view["materials"]["requirements"]:
        when = start[row["order_id"]] + (cycle if row["consume_at"] == "end" else 0)
        for n in range(row["quantity"]):
            source = z3.Int(f"{row['demand_id']}_{n}")
            allowed = []
            for i, lot in enumerate(supplies):
                compatible = (lot["item_id"] == row["item_id"] and lot["warehouse_id"] in row["allowed_warehouse_ids"]
                              and lot.get("order_id", row["order_id"]) == row["order_id"]
                              and lot.get("operation_id", row["operation_id"]) == row["operation_id"])
                if compatible:
                    receipt = int((datetime.fromisoformat(lot["available_at"]) - anchor).total_seconds())
                    allowed.append(z3.And(source == i, when >= receipt))
            solver.add(z3.Or(allowed))
            claims.append(source)
    for i, lot in enumerate(supplies):
        solver.add(z3.Sum([z3.If(c == i, 1, 0) for c in claims]) <= lot["available"])
    solver.minimize(finish)
    status = solver.check()
    if status == z3.unsat:
        return None
    if status != z3.sat:
        raise AssertionError(f"Unexpected SMT status {status}")
    return solver.model().eval(finish).as_long()
