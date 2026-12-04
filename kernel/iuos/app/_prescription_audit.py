"""Recompute domain cardinality, integer charges and ordered proof scope."""

from itertools import product
from math import prod

from iuos.domain import sha256_hex


def _rank(changes, rules):
    if not changes or list(changes) != sorted(set(changes)) or len({i for i, _ in changes}) != len(changes):
        raise ValueError("Repeated or unordered prescription action")
    cost = 0
    for i, amount in changes:
        rule = rules[i]
        if (type(amount) is not int or not rule["min_delta_s"] <= amount <= rule["max_delta_s"]
                or (amount - rule["min_delta_s"]) % rule["step_s"]):
            raise ValueError("Attempt outside authorized grid")
        cost += rule["weight"] * amount
    return len(changes), cost, changes


def _enumerated(axes, rules):
    possibilities = []
    for vector in product(*[(0, *axis) for axis in axes]):
        actions = tuple((i, n) for i, n in enumerate(vector) if n)
        if actions:
            possibilities.append(_rank(actions, rules))
    return sorted(possibilities)


def _closed_prefix(axes, prefix, rules):
    """Every nonzero vector has a cheaper neighbor reached by decreasing any one coordinate.

    Therefore a missing vector below the reported bound would have a first missing
    step adjacent to the zero vector or a member of the checked prefix.
    """
    if not prefix:
        return
    limit = prefix[-1]
    visited = {rank[2] for rank in prefix}
    for n, charge, changes in [(0, 0, ()), *prefix]:
        points = dict(changes)
        for i, axis in enumerate(axes):
            old = points.get(i, 0)
            new = old + axis.step if old else axis.start
            if new not in axis:
                continue
            count = n + int(not old)
            total = charge + (new-old) * rules[i]["weight"]
            if (count, total) > limit[:2]:
                continue
            neighbor = tuple(sorted((points | {i: new}).items()))
            if (count, total, neighbor) <= limit and neighbor not in visited:
                raise ValueError("Unproved gap below the reported intervention bound")


def audit(rules, size, trials):
    axes = [range(r["min_delta_s"], r["max_delta_s"]+1, r["step_s"]) for r in rules]
    if size != prod(1 + len(axis) for axis in axes) - 1 or len(trials) > size:
        raise ValueError("Domain size disagrees with the authorization registry")
    prefix = []
    for row in trials:
        rank = _rank(row["changes"], rules)
        if rank[1] != row["weighted_delta"] or prefix and prefix[-1] >= rank:
            raise ValueError("Out-of-order or incorrectly charged prescription")
        prefix.append(rank)
    small = size <= 4096
    if small and prefix != _enumerated(axes, rules)[:len(prefix)]:
        raise ValueError("Missing lower-ranked action combination")
    if not small:
        _closed_prefix(axes, prefix, rules)
    return dict(order_check="independent_product" if small else "closed_prefix",
                domain_digest=sha256_hex(rules), evaluated_digest=sha256_hex(trials))


def conclusions(original_status, size, trials, prescriptions, k):
    if original_status != "INFEASIBLE":
        return ("NOT_REQUIRED" if original_status in ("OPTIMAL", "FEASIBLE") else "UNDETERMINED"), False
    unresolved = False
    for row in trials:
        if row["outcome"] not in ("VERIFIED", "INFEASIBLE"):
            unresolved = True
    if not prescriptions:
        if not unresolved and len(trials) == size:
            return "NO_LEGAL_PRESCRIPTION", True
        return "UNDETERMINED", False
    top_k = not unresolved and (len(prescriptions) == k or len(trials) == size)
    return ("PROVEN_MINIMUM" if prescriptions[0]["rank_proven"] else "VERIFIED_FEASIBLE"), top_k
