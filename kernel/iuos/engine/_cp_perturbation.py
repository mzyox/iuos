"""Integer rank displacement, assignment changes, and start-time shifts over comparable visits."""

from collections import defaultdict
from itertools import combinations

from ._cp_freeze import conjunction, resource_match


def _moves_before(model, first, second, assignments):
    left, right = assignments[first][0], assignments[second][0]
    # At equal seconds, instance keys determine the order on pooled resources and parallel lines.
    earlier = right <= left if second < first else right < left
    if isinstance(earlier, bool):
        return int(earlier)
    flag = model.new_bool_var(f"inversion/{first}/{second}")
    model.add(earlier).only_enforce_if(flag)
    model.add(right > left if second < first else right >= left).only_enforce_if(~flag)
    return flag


def _displacement(model, group, assignments, retained, baseline, frame):
    diffs = defaultdict(list)
    ordered = sorted(group, key=lambda k: (baseline[k].start_s, k))
    for first, second in combinations(ordered, 2):
        invert = _moves_before(model, first, second, assignments)
        if frame and first in frame.valid and second in frame.valid:
            frame.hint(invert, 0, "sequence")
        moved = conjunction(model, f"retained_inversion/{first}/{second}",
                            (retained[first], retained[second], invert))
        diffs[first].append(moved)
        diffs[second].append(-moved)
    terms = []
    for key, changes in diffs.items():
        amount = model.new_int_var(0, len(changes), f"rank_shift/{key}")
        model.add_abs_equality(amount, sum(changes))
        terms.append(amount)
    return sum(terms)


def _time_shift(model, key, start, second):
    if isinstance(start, int):
        return abs(start - second)
    domain = tuple(start.proto.domain)
    maximum = max(abs(domain[0] - second), abs(domain[-1] - second))
    shift = model.new_int_var(0, maximum, f"time_shift/{key}")
    model.add_abs_equality(shift, start - second)
    return shift


def perturbation(model, stability, assignments, *, flow, frame=None):
    if stability is None:
        return 0
    baseline = stability.baseline
    resources, shifts, preserved = [], [], {}
    groups = defaultdict(list)
    for key in sorted(assignments.keys() & baseline.keys()):
        anchor = baseline[key]
        start, choices = assignments[key]
        same = resource_match(model, key, anchor.resource_ids, choices)
        resources.append(1 - same)
        shifts.append(_time_shift(model, key, start, anchor.start_s))
        preserved[key] = 1 if flow else same
        for group in (anchor.stage,) if flow else anchor.resource_ids:
            groups[group].append(key)
    ranks = sum(_displacement(model, keys, assignments, preserved, baseline, frame) for keys in groups.values())
    alpha, beta, gamma = stability.weights
    return alpha * sum(resources) + beta * ranks + gamma * sum(shifts)
