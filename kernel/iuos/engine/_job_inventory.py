"""Material issues and finite intermediate storage for the discrete strategy."""

from collections import defaultdict
from dataclasses import asdict
from graphlib import CycleError, TopologicalSorter
from itertools import groupby

from iuos.domain.discrete_extensions import discrete_active
from iuos.domain.instances import instance_key, instance_reference, order_reference
from iuos.domain.unit_isolation import held_slots
from ._assembly_job_audit import job_material_requirements
from ._fifo_verify import fifo_violations
from ._job_extensions import intake_limits
from ._job_isolation import buffer_transfers
from ._job_lots import job_issues, job_lots
from ._lot_audit import balances, lot_checks
from ._lot_expectations import job_evidence
from ._lot_shortages import lot_shortages
from ._schedule_time import effective_due_seconds, job_clock


def inventory_checks(z3, graph, plan, windows, origin, earliest, materials, visits):
    demands = None
    if visits is None:
        for invariant, details in buffer_violations(graph, windows):
            yield False, dict(invariant=invariant, **details)
        for invariant, details in fifo_violations(graph, plan, windows, origin):
            yield False, dict(invariant=invariant, **details)
    else:
        demands = job_material_requirements(graph, visits)
    try:
        issues, receipts = job_evidence(graph, plan, windows, origin, instance_requirements=demands)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        yield False, dict(invariant="time_phased_material", reason=str(exc))
        return
    rows, errors = plan.material_lot_allocations, []
    materials.update(balances(issues, receipts, rows, plan.horizon_s, earliest, errors))
    for valid, info in lot_checks(issues, receipts, rows, z3):
        yield valid, dict(invariant="material_lot_allocation", **info)
    for message in errors:
        yield False, dict(invariant="time_phased_material", reason=message)


def buffer_pairs(graph, buffer, keys):
    """Match transfer endpoints by order and unit, excluding isolated histories."""
    if not 0 <= buffer.initial_occupancy <= buffer.capacity:
        raise ValueError(f"Invalid opening occupancy of {buffer.buffer_id}")
    held = held_slots(graph, "buffer").get(buffer.buffer_id, ())
    row = next((r for r in graph.buffers if r["buffer_id"] == buffer.buffer_id), {})
    frozen = row.get("opening_occupants", row.get("occupants", held))
    initial = buffer.initial_occupancy - min(buffer.initial_occupancy, len(set(held).intersection(frozen)))
    opening, pairs = initial, []
    for order in sorted({key[0] for key in keys}):
        for src, dst in buffer_transfers(graph, order, buffer):
            before, after = (order, src), (order, dst)
            if before in keys and after in keys:
                pairs.append((before, after))
            elif after in keys and opening:
                pairs.append((None, after))
                opening -= 1
            elif before in keys or after in keys:
                raise ValueError(f"Unpaired operation for buffer {buffer.buffer_id}: {order}")
    if not pairs and not any(u["status"] in ("hold", "scrapped") for u in graph.units):
        raise ValueError(f"Missing operations for buffer {buffer.buffer_id}")
    return pairs, initial, opening, held


def add_buffers(model, graph, tasks, assume):
    for buffer in graph.planning.inter_stage_buffers:
        pairs, _, opening, held = buffer_pairs(graph, buffer, tasks)
        active = assume("finite_buffer", buffer.buffer_id, capacity=buffer.capacity)
        intervals = []
        for source, sink in pairs:
            begin = tasks[source].end if source else 0
            finish = tasks[sink].start
            model.add(begin + buffer.min_lag_s <= finish).only_enforce_if(active)
            # An interval size must be a one-variable affine expression in CP-SAT.
            elapsed = model.new_int_var(0, 2**40, f"{buffer.buffer_id}/{sink[0]}/wait")
            intervals.append(model.new_optional_interval_var(begin, elapsed, finish, active,
                                                              f"{buffer.buffer_id}/{sink[0]}"))
        capacity = buffer.capacity - opening
        if held:
            isolation = assume("held_buffer_capacity", buffer.buffer_id, held_units=held, capacity=buffer.capacity)
            capacity -= len(held) * isolation
            # Even an immediate handoff must be able to enter one physical slot.
            if pairs:
                model.add(capacity >= 1).only_enforce_if(active)
            model.add(capacity >= 0)
        demands = intake_limits(model, graph, buffer, pairs, tasks, assume)
        model.add_cumulative(intervals, demands, capacity)


def buffer_violations(graph, operations):
    """Reconstruct balance events independently of the CP interval and reservoir model."""
    for buffer in graph.planning.inter_stage_buffers:
        pairs, initial, opening, held = buffer_pairs(graph, buffer, operations)
        if held and (opening + len(held) > buffer.capacity or pairs and opening + len(held) >= buffer.capacity):
            yield "held_buffer_capacity", {"buffer_id": buffer.buffer_id, "held_units": held, "capacity": buffer.capacity}
        events = defaultdict(int)
        for source, sink in pairs:
            end = operations[sink][0]
            if source:
                begin = operations[source][1]
                events[begin] += 1
            else:
                begin = 0
            if begin + buffer.min_lag_s > end:
                yield "finite_buffer", {"buffer_id": buffer.buffer_id, "order_id": sink[0], "start_s": begin,
                                        "min_lag_s": buffer.min_lag_s}
            events[end] -= 1
        level = initial + len(held)
        for second in sorted(events):
            level += events[second]
            if not 0 <= level <= buffer.capacity:
                yield "held_buffer_capacity" if held else "finite_buffer", {"buffer_id": buffer.buffer_id, "time_s": second,
                                                                                "occupancy": level, "held_units": held}


def _shortest(op, extended):
    # A shortage requires proof even with the fastest eligible primary.
    cycles = op.parameters.get("resource_cycle_s", {}) if extended else {}
    return min(cycles.values(), default=op.processing_s)


def _latest_starts(process, deadline, extended=False):
    # Work backwards from completion through every branch of the precedence DAG.
    ops = {op.operation_instance_id: op for op in process.operations}
    parents = {k: [instance_reference(process.operations, ref) for ref in op.predecessor_ids] for k, op in ops.items()}
    reverse = reversed(tuple(TopologicalSorter(parents).static_order()))
    latest = {}
    for key in reverse:
        op = ops[key]
        latest[key] = latest.get(key, deadline) - _shortest(op, extended)
        for parent in parents[key]:
            latest[parent] = min(latest.get(parent, deadline), latest[key] - op.min_lag_s)
    return latest


def _shortage(item, issues, batches, spent):
    required, orders, strongest = 0, set(), None
    available, index = -spent, 0
    for cutoff, group in groupby(sorted(issues), key=lambda entry: entry[0]):
        for _, quantity, order in group:
            required += quantity
            orders.add(order)
        while index < len(batches) and batches[index].available_s <= cutoff:
            available += batches[index].quantity
            index += 1
        if cutoff < 0 or required <= max(0, available):
            continue
        deficit = required - max(0, available)
        if strongest is None or deficit > strongest["shortage_qty"]:
            receipt = asdict(batches[index]) if index < len(batches) else None
            strongest = dict(item=item, required_qty=required, available_qty=max(0, available), shortage_qty=deficit,
                             latest_consume_s=cutoff, next_supply=receipt, consumed=spent, orders=sorted(orders))
    return strongest


def job_shortages(graph, horizon_s, *, order_ids=None, allow_tardiness=False, origin=None, zone=None):
    spec = graph.planning
    materials = spec.time_phased_materials
    if not materials.requirements:
        return []
    horizon = horizon_s or spec.horizon_s or 28800
    zone = zone or spec.plant_timezone
    if origin is None:
        origin, _ = job_clock(graph, "08:00", zone)
    locked = {instance_key(r) for r in (*graph.executions.values(), *graph.shared_executions)
              if r.assignment_locked()}
    latest = {}
    for oid in graph.orders if order_ids is None else order_ids:
        order = graph.orders.get(oid)
        if not order or order.process_key not in graph.processes:
            continue
        try:
            due = None if allow_tardiness else effective_due_seconds(order, origin, zone)
            limit = min(horizon, due) if due is not None else horizon
            latest[oid] = _latest_starts(graph.processes[order.process_key], limit, discrete_active(graph))
        except (CycleError, KeyError, TypeError, ValueError):
            continue  # Invalid routes or deadlines cannot prove a material shortfall.
    physical = any(r.allowed_warehouse_ids and r.allowed_warehouse_ids != (r.warehouse,) for r in materials.requirements)
    if physical or any(r.consume_at == "end" for r in materials.requirements) or any(
            s.order_id or s.operation_id or s.warehouse_id and s.warehouse != s.warehouse_id for s in materials.supplies):
        bounds = {(oid, op.operation_instance_id): (op.operation_id, op.unit_id, starts[op.operation_instance_id],
                                                   starts[op.operation_instance_id] + _shortest(op, discrete_active(graph)))
                  for oid, starts in latest.items() for op in graph.processes[graph.orders[oid].process_key].operations}
        for key in locked:
            bounds.pop(key, None)
        issues = job_issues(graph, bounds, origin, None)
        return lot_shortages(issues, list(job_lots(materials)))
    spent, pending, batches = defaultdict(int), defaultdict(list), defaultdict(list)
    for row in materials.requirements:
        key = order_reference(graph, row.order_id, row.operation_id)
        if key in locked:
            spent[row.item, row.warehouse] += row.quantity
        elif key[1] in latest.get(row.order_id, {}):
            pending[row.item, row.warehouse].append((latest[row.order_id][key[1]], row.quantity, row.order_id))
    for receipt in materials.supplies:
        batches[receipt.item, receipt.warehouse].append(receipt)
    result = []
    for account, issues in sorted(pending.items()):
        item, warehouse = account
        receipts = sorted(batches[account], key=lambda row: (row.available_s, row.id))
        if shortage := _shortage(item, issues, receipts, spent[account]):
            if warehouse:
                shortage["warehouse"] = warehouse
            result.append(shortage)
    return result
