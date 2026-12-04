"""Protocol fixtures and mathematical inputs for unit isolation in a two-stage cell."""

from copy import deepcopy

import z3

from tests.fakes.coverage_cases import cut, parallel, stamp
from tests.helpers.exhaustive_oracle import Problem, Station, Task, Transfer, Unit


def isolation_view(model, status="hold", position="station", *, parallel_line=True, capacity=2,
                   count=1, replacement=True, lag=0):
    view = cut(model, 1)
    view["plant"]["horizon_s"] = 12
    order, unit = view["orders"][0], view["units"][0]
    orders, units = [], []
    for n in range(count):
        oid = f"work-{n}"
        orders.append(dict(order, order_id=oid, due_s=12, due_at=stamp(view, 12)))
        if n or replacement:
            units.append(dict(deepcopy(unit), unit_id=oid, order_id=oid))
    isolated = dict(deepcopy(unit), unit_id="quarantined", order_id="work-0", status=status)
    view.update(orders=orders, units=units + [isolated])
    for prefix in ("order", "schedule", "execution"):
        revision = view["revisions"].pop(prefix + ":ORDER-A")
        view["revisions"].update({f"{prefix}:{row['order_id']}": revision for row in orders})
    for op in view["processes"]["operations"]:
        op.update(duration_s=1, min_lag_s=lag if op["operation_id"] == "finish" else 0)
    zone = view["buffers"][0]
    zone.update(capacity=capacity, kind="random_access",
                resequence_policy={"allow_resequence": True, "max_swap_window": count + 1})
    zone["lanes"][0]["capacity"] = capacity
    if position == "station":
        isolated["current_position"] = dict(kind="station", ref_id="machine-form", lane_id=None, position_index=None)
    elif position == "buffer":
        isolated.update(route=["finish"], current_position=dict(kind="buffer", ref_id="queue", lane_id="L1", position_index=0))
        zone.update(initial_occupancy=1, occupants=["quarantined"])
        zone["lanes"][0]["units"] = [dict(unit_id="quarantined", position_index=0, entered_at=stamp(view, -2))]
    if parallel_line:
        parallel(view)
    return view


def problem_for(view):
    units, tasks, transfers = [], [], []
    ops = {op["operation_id"]: op for op in view["processes"]["operations"]}
    for row in view["units"]:
        uid, oid = row["unit_id"], row["order_id"]
        position = row["current_position"] or {}
        place = {position["kind"]: position["ref_id"]} if position else {}
        units.append(Unit(uid, oid, row["status"], **place))
        for stage in row["route"]:
            choices = tuple(r["resource_id"] for r in view["resources"] if r["role"] == stage)
            tasks.append(Task(uid + "/" + stage, oid, ops[stage]["duration_s"], choices, unit=uid))
        for left, right in zip(row["route"], row["route"][1:]):
            transfers.append(Transfer(uid + "/" + left, uid + "/" + right, ops[right]["min_lag_s"], buffer="queue"))
    stations = {r["resource_id"]: Station(r["capacity"]) for r in view["resources"]}
    buffers = {b["buffer_id"]: b["capacity"] for b in view["buffers"]}
    return Problem(tuple(tasks), tuple(transfers), stations, view["plant"]["horizon_s"], buffers,
                   units=tuple(units), quantities={r["order_id"]: r["quantity"] for r in view["orders"]})


def z3_makespan(view):
    """Time-indexed SMT encoding with physical held units present in every shift slot."""
    model = z3.Optimize()
    normal = [u for u in view["units"] if u["status"] == "normal"]
    admitted = {u["unit_id"]: z3.Bool("admitted_" + u["unit_id"]) for u in normal}
    losses = {u["order_id"] for u in view["units"] if u["status"] == "scrapped"}
    affected = losses | {u["order_id"] for u in view["units"] if u["status"] == "hold"}
    for order in view["orders"]:
        oid = order["order_id"]
        eligible = [admitted[u["unit_id"]] for u in normal if u["order_id"] == oid]
        needed = min(len(eligible), order["quantity"]) if oid in affected else len(eligible)
        model.add(z3.Sum([z3.If(var, 1, 0) for var in eligible]) == (order["quantity"] if oid in losses else needed))
    held = [(u["current_position"] or {}).get("ref_id") for u in view["units"] if u["status"] in ("hold", "scrapped")]
    horizon = view["plant"]["horizon_s"]
    resources = view["resources"]
    upstream = [i for i, r in enumerate(resources) if r["role"] == "form"]
    end_line = next(i for i, r in enumerate(resources) if r["role"] == "finish")
    makespan = z3.Int("end")
    model.add(makespan >= 0)
    lag = view["processes"]["operations"][1]["min_lag_s"]
    rows = []
    for unit in normal:
        uid = unit["unit_id"]
        a, b, line = z3.Ints(" ".join(f"{uid}_{suffix}" for suffix in ("form", "finish", "line")))
        model.add(z3.Implies(admitted[uid], z3.And(a >= 0, b >= a + 1 + lag, b + 1 <= horizon, makespan >= b + 1)))
        model.add(z3.Or(*[line == i for i in upstream]))
        rows.append((a, b, line, admitted[uid]))
    zone, = view["buffers"]
    for t in range(horizon):
        for i, resource in enumerate(resources):
            load = z3.Sum([z3.If(z3.And(on, b == t if i == end_line else z3.And(line == i, a == t)), 1, 0)
                           for a, b, line, on in rows])
            model.add(load + held.count(resource["resource_id"]) <= resource["capacity"])
        storage = z3.Sum([z3.If(z3.And(on, a + 1 <= t, t < b), 1, 0) for a, b, line, on in rows])
        model.add(storage + held.count(zone["buffer_id"]) <= zone["capacity"])
    if rows:
        model.add(z3.Implies(z3.Or(*admitted.values()), held.count(zone["buffer_id"]) < zone["capacity"]))
    model.minimize(makespan)
    status = model.check()
    if status == z3.unsat:
        return None
    assert status == z3.sat
    return model.model().eval(makespan).as_long()
