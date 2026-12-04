"""Bound automotive assemblies with independent integer and SMT reference formulations."""

from copy import deepcopy
from datetime import datetime

import z3

from tests.fakes.automotive_emitter.model import example
from tests.fakes.coverage_cases import stamp
from tests.helpers.exhaustive_oracle import Problem, Station, Task, Unit
from tests.helpers.oracle_kitting import MarriageSlot, StaticKit


def _unit(template, uid, stage, item, parent=None):
    return dict(deepcopy(template), unit_id=uid, route=[stage], parent_unit_id=parent,
                unit_kind="subassembly" if parent else "primary", attributes={stage: "standard", "item_id": item})


def _slot(item, uid, **fields):
    return dict(slot_id=item, quantity=1, compatible_types=[item], bound_unit_ids=[uid], **fields)


def marriage_view(model, *, lag=0, wait=None, due=14, delay=0, deep=False, fast_line=False):
    view = example("assembly")
    view["plant"].update(planning_model=model, horizon_s=20)
    order, = view["orders"]
    order.update(due_s=due, due_at=stamp(view, due))
    cell = [("cell", "CELL", 1, "cell-01", "cell", "battery-01")] if deep else []
    routes = [*cell, ("battery", "BAT", 3, "battery-01", "battery", "VIN"),
              ("chassis", "CHS", 2, "chassis-01", "chassis", "VIN"), ("marriage", "JOIN", 2, "VIN", "vehicle", None)]
    specs, machines, units = [], [], []
    for stage, rid, duration, uid, item, parent in routes:
        unit = _unit(view["units"][0], uid, stage, item, parent)
        units.append(unit)
        line = dict(deepcopy(view["resources"][0]), resource_id=rid, role=stage, capabilities=[stage])
        line.update(telemetry_required=False, layout=dict(zone=stage, stage_order=int(not parent), lane_index=0,
                                                       upstream_ids=[], downstream_ids=[]))
        if stage == "battery" and delay:
            line["unavailable_windows"] = [[stamp(view, 0), stamp(view, delay)]]
        machines.append(line)
        spec = dict(deepcopy(view["processes"]["operations"][0]), operation_id=stage,
                    required_roles=[stage], required_capabilities=[stage], duration_s=duration)
        if stage == "battery" and fast_line:
            spec["parameters"]["resource_cycle_s"] = {rid: 1}
        specs.append(spec)
    view.update(resources=machines, buffers=[], units=units, telemetry=[], materials={"requirements": [], "supplies": []})
    view.pop("conformance", None)
    view["processes"].update(operations=specs)
    battery = _slot("battery", "battery-01", transfer_lag_s=lag)
    if wait is not None:
        battery["max_wait_s"] = wait
    view["assemblies"] = [dict(parent_unit_id="VIN", operation_id="marriage", kitting_ready=True, binding_policy="locked",
                               slots=[battery, _slot("chassis", "chassis-01")])]
    if deep:
        view["assemblies"].append(dict(parent_unit_id="battery-01", operation_id="battery", kitting_ready=True,
                                       slots=[_slot("cell", "cell-01", transfer_lag_s=1)]))
    return view


def two_pack_rack(model, capacity):
    view = marriage_view(model)
    kit, = view["assemblies"]
    view["units"].append(dict(deepcopy(view["units"][0]), unit_id="battery-02"))
    kit["slots"][0].update(quantity=2, bound_unit_ids=["battery-01", "battery-02"])
    rack = example("assembly")["buffers"][0]
    rack.update(buffer_id="conditioning", upstream_ids=["BAT"], downstream_ids=["JOIN"], capacity=capacity, min_lag_s=1)
    rack["lanes"][0]["capacity"] = capacity
    view["buffers"] = [rack]
    for line in view["resources"]:
        if line["resource_id"] == "BAT":
            line["layout"]["downstream_ids"] = ["conditioning"]
        if line["resource_id"] == "JOIN":
            line["layout"]["upstream_ids"] = ["conditioning"]
    return view


def opening_component(model):
    view = two_pack_rack(model, 1)
    view["units"].pop()  # Only the prebuilt battery feeds this slot.
    kit, = view["assemblies"]
    kit["slots"][0].update(quantity=1, bound_unit_ids=["battery-01"], max_wait_s=8)
    rack, = view["buffers"]
    rack.update(initial_occupancy=1, occupants=["battery-01"], min_lag_s=6)
    lane, = rack["lanes"]
    lane["units"] = [dict(unit_id="battery-01", position_index=0, entered_at=stamp(view, -1))]
    view["units"][0].update(route=[], current_position=dict(kind="buffer", ref_id=rack["buffer_id"],
                                                            lane_id=lane["lane_id"], position_index=0))
    return view


def staged_child(model):
    view = marriage_view(model, lag=1)
    first = view["processes"]["operations"][0]
    prep = dict(deepcopy(first), operation_id="prep", required_roles=["prep"], required_capabilities=["prep"], duration_s=2)
    view["processes"]["operations"].insert(0, prep)
    first.update(predecessor_ids=["prep"], min_lag_s=1, parameters={"max_wait_s": 1})
    view["units"][0]["route"].insert(0, "prep")
    view["units"][0]["attributes"]["prep"] = "standard"
    station = dict(deepcopy(view["resources"][0]), resource_id="PREP", role="prep", capabilities=["prep"])
    view["resources"].insert(0, station)
    ledger = example("assembly")["materials"]
    ledger["requirements"][0].update(operation_id="prep", consume_at="end")
    ledger["supplies"][0].update(available_s=3, available_at=stamp(view, 3))
    view["materials"] = ledger
    return view


def assembly_problem(view):
    definitions = {op["operation_id"]: op for op in view["processes"]["operations"]}
    lines = {r["role"]: r for r in view["resources"]}
    order = view["orders"][0]
    units, tasks, stations, finishes = [], [], {}, {}
    origin = datetime.fromisoformat(view["plant"]["shift_start"])

    def elapsed(t):
        return int((datetime.fromisoformat(t) - origin).total_seconds())

    for raw in view["units"]:
        uid, oid, route = raw["unit_id"], raw["order_id"], raw["route"]
        units.append(Unit(uid, oid, raw["status"], parent=raw["parent_unit_id"] or "", item=raw["attributes"]["item_id"]))
        for stage in route:
            op, r = definitions[stage], lines[stage]
            rid = r["resource_id"]
            cycle = op["parameters"].get("resource_cycle_s", {}).get(rid, op["duration_s"])
            tasks.append(Task(uid + "/" + stage, oid, cycle, (rid,), uid))
            stations[rid] = Station(unavailable=tuple((elapsed(a), elapsed(b)) for a, b in r.get("unavailable_windows", ())))
        if route:
            finishes[uid] = uid + "/" + route[-1]
    slots = []
    for binding in view["assemblies"]:
        parent = binding["parent_unit_id"]
        for s in binding["slots"]:
            slots.append(MarriageSlot(parent, parent + "/" + binding["operation_id"], s["quantity"], tuple(s["compatible_types"]),
                                      tuple(s["bound_unit_ids"]), s.get("transfer_lag_s", 0), s.get("max_wait_s")))
    return Problem(tuple(tasks), (), stations, view["plant"]["horizon_s"],
                   deadlines={order["order_id"]: order["due_s"]}, hard_deadlines=True,
                   units=tuple(units), quantities={order["order_id"]: order["quantity"]}, kitting=StaticKit(tuple(slots), finishes))


def z3_optimum(view):
    """Independently encode the micro fixtures' station intervals and physical child arrivals."""
    problem = assembly_problem(view)
    solver = z3.Optimize()
    finish = z3.Int("shift_finish")
    starts, ends = {}, {}
    for task in problem.tasks:
        start = starts[task.unit] = z3.Int("start/" + task.unit)
        end = ends[task.unit] = start + task.duration
        solver.add(start >= 0, end <= problem.deadlines[task.job], end <= finish, finish <= problem.horizon)
        for a, b in problem.stations[task.stations[0]].unavailable:
            solver.add(z3.Or(end <= a, start >= b))
    for i, first in enumerate(problem.tasks):
        for second in problem.tasks[i + 1:]:
            if first.stations == second.stations:
                solver.add(z3.Or(ends[first.unit] <= starts[second.unit], ends[second.unit] <= starts[first.unit]))
    for binding in view["assemblies"]:
        for slot in binding["slots"]:
            for child in slot["bound_unit_ids"]:
                delta = starts[binding["parent_unit_id"]] - ends.get(child, 0)
                solver.add(delta >= slot.get("transfer_lag_s", 0))
                if "max_wait_s" in slot:
                    solver.add(delta <= slot["max_wait_s"])
    solver.minimize(finish)
    return solver.model()[finish].as_long() if solver.check() == z3.sat else None
