"""Independent scoring of complete integer schedules enumerated by the bounded oracle."""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Mapping


def group_ranks(slots, groups):
    ranks = {}
    for keys in groups.values():
        for rank, key in enumerate(sorted(keys, key=lambda k: (slots[k].start, k))):
            ranks[key] = rank
    return ranks


@dataclass(frozen=True)
class StableObjective:
    flow: bool
    stages: Mapping[str, str]
    alpha: int = 1
    beta: int = 1
    gamma: int = 1
    tolerance: int = 0
    cost: Callable = field(default=lambda schedule: 0)

    def metrics(self, problem, schedule):
        completed = {t.id for t in problem.tasks if t.completed}
        old, new = problem.baseline.keys() - completed, schedule.keys() - completed
        common = old & new
        same_station = {k for k in common if problem.baseline[k].station == schedule[k].station}
        groups = defaultdict(list)
        for k in common if self.flow else same_station:
            groups[self.stages[k] if self.flow else schedule[k].station].append(k)
        before, after = group_ranks(problem.baseline, groups), group_ranks(schedule, groups)
        shifts = {k: abs(schedule[k].start - problem.baseline[k].start) for k in common}
        retained = {k for k in same_station if (before[k] == after[k] if self.flow else shifts[k] <= self.tolerance)}
        window_end = problem.earliest_s + problem.freeze_horizon_s
        frozen = {k for k in old if problem.earliest_s <= problem.baseline[k].start < window_end}
        unchanged = {k for k in same_station if shifts[k] == 0}
        return dict(frozen_violations_count=len(frozen - unchanged), comparable_instances_count=len(common),
                    added_instances_count=len(new - old) if problem.baseline else 0, removed_instances_count=len(old-new),
                    resource_reassignments_count=len(common - same_station),
                    sequence_displacement_l1=sum(abs(before[k] - after[k]) for k in before),
                    start_time_shift_l1_s=sum(shifts.values()), max_start_time_shift_s=max(shifts.values(), default=0),
                    plan_retention_rate=len(retained)/len(common) if common else None)

    def __call__(self, problem, schedule):
        metrics = self.metrics(problem, schedule)
        perturbation = (self.alpha * metrics["resource_reassignments_count"]
                        + self.beta * metrics["sequence_displacement_l1"] + self.gamma * metrics["start_time_shift_l1_s"])
        finish = max((slot.end for slot in schedule.values()), default=0)
        span = finish if self.flow else max(0, finish-problem.earliest_s)
        return perturbation, self.cost(schedule) + span
