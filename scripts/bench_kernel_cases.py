"""Seeded single-shift flow-shop instances for local CP-SAT and Z3 benchmarks."""

from datetime import datetime, timedelta
from random import Random

from iuos.domain import CandidatePlan, ScheduledOperation, sha256_hex
from tests.fakes.coverage_cases import FLOW, cut, materials, stamp
from tests.fakes.k0_snapshots import translate

PIECES = 10

def _layout(view, count, rng):
    resource, operation = view["resources"][0], view["processes"]["operations"][0]
    buffer = view["buffers"][0]
    stages = [f"route-{i:03}" for i in range(count)]
    operations, resources, buffers, setups, cycles = [], [], [], {}, []
    def lanes(index):
        return [f"{stages[index]}-A", f"{stages[index]}-B"] if index == 0 else [f"{stages[index]}-A"]
    for i, stage in enumerate(stages):
        cycle = rng.randint(30, 55)
        cycles.append(cycle)
        operations.append(dict(operation, operation_id=stage, duration_s=cycle, required_roles=[stage],
                               required_capabilities=[], predecessor_ids=stages[i-1:i],
                               min_lag_s=2, parameters={"max_wait_s": 2} if i else {}))
        if i == 0 or i == count//2:
            setups[stage] = {a: {b: dict(duration_s=2*int(a != b), cost=3*int(a != b)) for b in "AB"} for a in "AB"}
        for lane, rid in enumerate(lanes(i)):
            layout = dict(zone=stage, stage_order=i, lane_index=lane, upstream_ids=[f"queue-{i}"] if i else [],
                          downstream_ids=[f"queue-{i+1}"] if i < count-1 else [])
            resources.append(dict(resource, role=stage, resource_id=rid, initial_setup="A", capabilities=["A", "B"],
                                  layout=layout))
        if i:
            buffers.append(dict(buffer, buffer_id=f"queue-{i}", capacity=10, min_lag_s=2,
                                lanes=[dict(lane_id=f"lane-{i}", capacity=10, units=[])], kind="random_access",
                                resequence_policy={"allow_resequence": True, "max_swap_window": 12},
                                upstream_ids=lanes(i-1), downstream_ids=lanes(i)))
    view["processes"].update(operations=operations, sequence_setup=setups)
    view.update(resources=resources, buffers=buffers, control=[])
    return stages, cycles


def _lots(view, stages, first):
    materials(view)
    req, stock = view["materials"]["requirements"][0], view["materials"]["supplies"][0]
    needs, supplies = [], []
    for i in range(0, len(stages), 5):
        stage, item = stages[i], f"kit-{i}"
        if not i:
            for j in range(PIECES):
                tag, name = f"serial-{j}", f"order-{j:02}"
                needs.append(dict(req, operation_id=stage, item_id=tag, demand_id=tag, order_id=name,
                                  allowed_warehouse_ids=["east", "west"]))
                for warehouse, delay in (("east", 0), ("west", 30)):
                    at = max(0, 190*j-12) + delay
                    supplies.append(dict(stock, item_id=tag, warehouse_id=warehouse, supply_id=tag + warehouse,
                                         on_hand=1, available=1, available_s=at, available_at=stamp(view, at)))
            continue
        needs.append(dict(req, operation_id=stage, item_id=item, demand_id=item, allowed_warehouse_ids=["east", "west"]))
        for warehouse, quantity, offset in (("east", 4, 0), ("west", PIECES-4, 35)):
            at = max(0, first[i]-12+offset)
            supplies.append(dict(stock, item_id=item, warehouse_id=warehouse, supply_id=item + warehouse,
                                 on_hand=quantity, available=quantity, available_s=at, available_at=stamp(view, at)))
    view["materials"] = dict(requirements=needs, supplies=supplies)


def _orders(view, stages, cycles, first, rng):
    unit, order = view["units"][0], view["orders"][0]
    ops, units, orders, revisions = [], [], [], {"inventory:stock": "stock-v1"}
    origin = datetime.fromisoformat(view["plant"]["shift_start"])
    old, rush = rng.sample(range(PIECES), 2)
    for j in range(PIECES):
        uid, oid = f"piece-{j:02}", f"order-{j:02}"
        kind = rng.choice("AB")
        attrs = dict.fromkeys(stages, kind)
        units.append(dict(unit, unit_id=uid, order_id=oid, route=stages, attributes=attrs, options=["coat"]))
        baseline_end = first[-1] + 190*j + cycles[-1]
        due = baseline_end + (-rng.randint(5, 20) if j == rush else 65)
        orders.append(dict(order, order_id=oid, quantity=1, due_s=due, due_at=stamp(view, due),
                           tardiness_weight=8 if j == rush else 1))
        for key in ("order", "schedule", "execution"):
            revisions[f"{key}:{oid}"] = "v1"
        for i, stage in enumerate(stages):
            start, end = first[i] + 190*j, first[i] + 190*j + cycles[i]
            rid = stage + ("-B" if i == 0 and j == old else "-A")
            ops.append(ScheduledOperation(oid, stage + "/" + uid, (rid,),
                       (origin+timedelta(seconds=start)).isoformat(), (origin+timedelta(seconds=end)).isoformat(),
                       duration_s=cycles[i], start_s=start, end_s=end, unit_id=uid, quantity=1))
    # This extra quarantined unit occupies its first-stage station throughout the new shift.
    units.append(dict(units[old], unit_id="quarantine", status="hold", current_position=dict(
        kind="station", ref_id=stages[0]+"-B", lane_id=None, position_index=None)))
    parent = units[rush]
    units.append(dict(parent, unit_id="component", unit_kind="subassembly", parent_unit_id=parent["unit_id"],
                      attributes={"item_id": "insert"}, route=[]))
    view["assemblies"] = [dict(parent_unit_id=parent["unit_id"], operation_id=stages[0], kitting_ready=True,
                        slots=[dict(slot_id="mount", quantity=1, compatible_types=["insert"], bound_unit_ids=["component"])])]
    view.update(units=units, orders=orders, revisions=revisions)
    return ops, rush


def make_case(operations, seed):
    """Build one coupled manufacturing flow and its pre-disturbance APS allocations."""
    if operations < 50 or operations % 50:
        raise ValueError("Workload size must be a positive multiple of 50")
    rng = Random(seed)
    view = cut(FLOW, 1)
    stages, cycles = _layout(view, operations // PIECES, rng)
    first = [10]
    for cycle in cycles[:-1]:
        first.append(first[-1] + cycle + 2)
    _lots(view, stages, first)
    ops, rush = _orders(view, stages, cycles, first, rng)
    affected = rng.sample(range(1, len(stages)), max(1, len(stages)//10))
    for i in affected:
        station = next(r for r in view["resources"] if r["role"] == stages[i])
        start = first[i] + 190*rush - 3
        station["unavailable_windows"] = [[stamp(view, start), stamp(view, start + cycles[i]+6)]]
    view["plant"]["horizon_s"] = first[-1] + 3000
    view["snapshot_id"] = f"benchmark-{operations}-{seed}"
    graph = translate(view)
    baseline = CandidatePlan("aps-" + sha256_hex(ops), graph.plant_namespace, tuple(ops), {}, "makespan",
                             created_at=graph.synced_at, shift_started_at=graph.planning.shift_started_at)
    meta = dict(active_operations=operations, stages=len(stages), active_units=PIECES, material_operations=operations//5,
                warehouses=2, outage_windows=len(affected), held_units=1, rush_orders=1, rush_scope_operations=len(stages),
                baseline_outage_conflicts=len(affected), baseline_held_lane_conflicts=1,
                disturbed_operations=len(stages)+1, baseline_operations=len(ops))
    return graph, baseline, meta
