"""Assumed precedence and thermal transfer windows between discrete visits."""

from iuos.domain.instances import instance_reference
from ._job_isolation import buffer_transfers


def _buffer_edges(schedule, order_id, process):
    edges = {}
    for buf in schedule.graph.planning.inter_stage_buffers:
        for before, after in buffer_transfers(schedule.graph, order_id, buf):
            if (order_id, before) in schedule.tasks and (order_id, after) in schedule.tasks:
                edges[before, after] = max(edges.get((before, after), 0), buf.min_lag_s)
    return edges


def add_precedence(schedule, completed):
    for order_id in schedule.plan.order_ids:
        process = schedule.graph.processes[schedule.graph.orders[order_id].process_key]
        buffers = _buffer_edges(schedule, order_id, process)
        outgoing_waits = set()
        for spec in process.operations:
            successor = schedule.tasks[order_id, spec.operation_instance_id]
            incoming = {instance_reference(process.operations, ref) for ref in spec.predecessor_ids}
            if "max_wait_s" in spec.parameters:
                incoming.update(before for before, after in buffers if after == spec.operation_instance_id)
            for ref in sorted(incoming):
                key = order_id, ref
                if key not in schedule.tasks or successor.locked and key not in completed:
                    raise ValueError(f"Missing or unfinished predecessor {key}")
                source = schedule.tasks[key]
                _edge(schedule, source, successor, buffers.get((ref, spec.operation_instance_id), 0))
                if "max_wait_s" in spec.parameters:
                    outgoing_waits.add(ref)
        for spec in process.operations:
            buffer_bound = ("max_wait_s" in spec.parameters and
                            any(after == spec.operation_instance_id for before, after in buffers))
            if spec.min_lag_s and not spec.predecessor_ids and spec.operation_instance_id not in outgoing_waits and not buffer_bound:
                raise ValueError(f"Missing transfer edge for lag: {order_id}/{spec.operation_instance_id}")


def _edge(schedule, source, successor, buffer_lag):
    before, after = source.spec, successor.spec
    lower = after.min_lag_s
    object_id = f"{source.order_id}/{before.operation_instance_id}->{after.operation_instance_id}"
    details = dict(order_id=source.order_id, predecessor_id=before.operation_instance_id,
                   operation_id=after.operation_instance_id)
    maximum = after.parameters.get("max_wait_s")
    if maximum is not None:
        # Buffer lag and operation lag are concurrent bounds on the same elapsed time.
        lower = max(before.min_lag_s, lower, buffer_lag)
        upper = schedule.assume("max_wait_s", object_id, min_lag_s=lower, max_wait_s=maximum, **details)
        latest = successor.start if successor.locked else tuple(successor.start.proto.domain)[-1]
        earliest = source.end if source.locked else source.end.proto.domain[0]
        # JSON integers can exceed CP-SAT's integer range. A limit above the largest possible gap is vacuous.
        if maximum < latest - earliest:
            schedule.model.add(successor.start - source.end <= maximum).only_enforce_if(upper)
    bound = schedule.model.add(source.end + lower <= successor.start)
    if lower:
        bound.only_enforce_if(schedule.assume("min_lag", object_id, min_lag_s=lower, **details))
