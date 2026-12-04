"""Report expired inter-operation wait windows against actual and simulated task clocks."""

from collections import defaultdict


def bind_buffer_transfers(tasks, buffers):
    bounded = [task for task in tasks.values() if "max_wait_s" in task.spec.get("parameters", {})]
    if not bounded:
        return
    by_unit = defaultdict(list)
    for task in tasks.values():
        by_unit[task.unit["unit_id"]].append(task)
    for task in bounded:
        for zone in buffers:
            if task.endpoints.isdisjoint(zone["downstream_ids"]):
                continue
            sources = [p for p in by_unit[task.unit["unit_id"]] if p is not task
                       and not p.endpoints.isdisjoint(zone["upstream_ids"])]
            if any(p.key in task.predecessors for p in sources):
                continue
            if len(sources) == 1:
                source, = sources
                source.successors.add(task.key)
                task.predecessors.add(source.key)
            elif sources:
                raise ValueError("Ambiguous predecessor instance for a bounded buffer transfer")


def wait_violations(tasks, observed_until, kits):
    violations = []
    for task in tasks.values():
        limit = task.spec.get("parameters", {}).get("max_wait_s")
        if limit is None:
            continue
        if (not task.predecessors and not kits.children(*task.location)) or task.unobserved_wait_predecessors:
            violations.append(dict(rule="max_wait_s", invariant="max_wait", unit_id=task.unit["unit_id"],
                                   order_id=task.unit["order_id"], operation_id=task.spec["operation_id"],
                                   operation_instance_id=task.key[1], max_wait_s=limit,
                                   missing_predecessors=sorted(task.unobserved_wait_predecessors),
                                   reason="missing_predecessor_completion"))
        for key in sorted(task.predecessors):
            pred = tasks[key]
            end = pred.end
            entered = task.start if task.start is not None else observed_until
            if end is None or entered - end <= limit:
                continue
            violations.append(dict(rule="max_wait_s", invariant="max_wait", unit_id=task.unit["unit_id"],
                                   order_id=task.unit["order_id"], operation_id=task.spec["operation_id"],
                                   operation_instance_id=task.key[1], predecessor_instance_id=key[1],
                                   expired_at_s=end + limit + 1, predecessor_end_s=end, start_s=task.start,
                                   max_wait_s=limit, wait_s=entered - end))
    return violations
