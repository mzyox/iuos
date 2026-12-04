"""Tiny finite examples. No imports from the scheduler, verifier or planning model."""

from itertools import permutations, product


def cycles(horizon, choices, people, count, goal):
    """Enumerate every resource assignment and processing start with unit capacities."""
    if count not in (1, 2) or horizon > 100:
        raise ValueError("Only bounded one- or two-order examples are supported")
    possibilities = []
    for rid, (seconds, kw) in choices.items():
        power = [kw, *people.values()]
        cents = sum(round(p * seconds / 36) for p in power)
        for start in range(horizon - seconds + 1):
            possibilities.append((start, start + seconds, {rid, *people}, cents))
    best = None
    for visits in product(possibilities, repeat=count):
        if count == 2:
            (a, b, first, _), (c, d, second, _) = visits
            if first & second and a < d and c < b:
                continue
        span = max(row[1] for row in visits)
        price = sum(row[3] for row in visits)
        score = {"makespan": span, "energy": price, "makespan_energy": span*100 + price*60}[goal]
        best = score if best is None else min(best, score)
    return best


def setup(horizon, initial, families, duration, matrix, outages=(), release=0):
    """Every possible unit permutation and integer start on a single machine."""
    if len(families) > 3 or horizon > 100:
        raise ValueError("Only tiny three-visit setup horizons are supported")
    def schedules(remaining, previous, free, price):
        if not remaining:
            yield (free, price)
            return
        current = remaining[0]
        gap, cost = matrix[previous, current]
        for start in range(free + gap, horizon - duration + 1):
            if any(start-gap < b and a < start+duration for a, b in outages):
                continue
            yield from schedules(remaining[1:], current, start+duration, price+cost)
    return min((pair for order in permutations(families)
                for pair in schedules(order, initial, release, 0)), default=None)


def intake(horizon, width, limit, pieces, upstream=10, downstream=10, history=(), lag=0):
    """Parallel processors and ample storage. Earliest departures minimize the makespan."""
    if len(pieces) > 3 or horizon > 100 or width <= 0:
        raise ValueError("Only tiny two-stage intake horizons are supported")
    best = None
    times = range(upstream, horizon-downstream-lag+1)
    for arrivals in product(times, repeat=len(pieces)):
        events = (*history, *zip(arrivals, pieces))
        if any(sum(q for at, q in events if left <= at < left+width) > limit
               for left in range(min(t for t, _ in events)-width+1, max(arrivals)+1)):
            continue
        end = max(arrivals)+lag+downstream
        best = end if best is None else min(end, best)
    return best
