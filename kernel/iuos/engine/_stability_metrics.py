"""Concrete schedule comparison on a common shift clock, independent of CP variables and search."""

from collections import defaultdict
from dataclasses import dataclass

from iuos.domain.instances import instance_key
from ._execution_windows import shift_second
from ._freeze_window import stage_for


@dataclass(frozen=True)
class _Visit:
    resource_ids: tuple
    start_s: int
    stage: str


def _ranks(rows, members):
    return {key: rank for rank, key in enumerate(sorted(members, key=lambda k: (rows[k].start_s, k)))}


def _displacements(before, after, common, unchanged, flow):
    groups = defaultdict(list)
    for key in common if flow else unchanged:
        labels = (before[key].stage,) if flow else before[key].resource_ids
        for label in labels:
            groups[label].append(key)
    displacement = dict.fromkeys(common, 0)
    for members in groups.values():
        old, new = _ranks(before, members), _ranks(after, members)
        for key in members:
            displacement[key] += abs(old[key] - new[key])
    return displacement


def concrete_metrics(ctx, plan, graph, tolerance):
    completed = {instance_key(r) for r in graph.executions.values() if r.state == "completed"}
    after = {instance_key(op): _Visit(tuple(sorted(op.resource_ids)), shift_second(op.starts_at, ctx.origin), stage_for(op, graph))
             for op in plan.operations if instance_key(op) not in completed}
    before = ctx.baseline
    common = before.keys() & after.keys()
    unchanged = {k for k in common if before[k].resource_ids == after[k].resource_ids}
    delta = {k: abs(after[k].start_s - before[k].start_s) for k in common}
    ranks = _displacements(before, after, common, unchanged, bool(graph.planning.flow))
    retained = sum((ranks[k] == 0 if graph.planning.flow else delta[k] <= tolerance) for k in unchanged)
    compare = ctx.has_baseline and plan.feasible
    broken = sum(k not in after or after[k].resource_ids != a.resource_ids or after[k].start_s != a.start_s
                 for k, a in ctx.anchors.items()) if plan.feasible else 0
    return dict(frozen_violations_count=broken, resource_reassignments_count=len(common - unchanged),
                sequence_displacement_l1=sum(ranks.values()), start_time_shift_l1_s=sum(delta.values()),
                max_start_time_shift_s=max(delta.values(), default=0), comparable_instances_count=len(common),
                added_instances_count=len(after.keys() - before.keys()) if compare else 0,
                removed_instances_count=len(before.keys() - after.keys()) if compare else 0,
                plan_retention_rate=retained / len(common) if common else None)


def perturbation(metrics, weights):
    return sum(w * metrics[name] for w, name in zip(weights, (
        "resource_reassignments_count", "sequence_displacement_l1", "start_time_shift_l1_s"), strict=True))
