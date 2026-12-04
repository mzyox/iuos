"""Exhaustive integer-time oracle for tiny closed batches and a unary downstream station."""
from dataclasses import dataclass
from itertools import permutations, product


@dataclass(frozen=True)
class Batch:
    machine: str
    quantity: int
    load: int = 3
    duration: int = 10
    unload: int = 2
    handler: str = "handler"
    loading: tuple = ((0, 100),)
    unloading: tuple = ((0, 100),)
    deadline: int = 100
    actual: tuple = ()


def _free(windows, a, b):
    return any(x <= a and b <= y for x, y in windows)


def _options(batch, horizon, cutoff):
    first = batch.actual[0] if batch.actual else cutoff
    for load in range(first, horizon-batch.load-batch.duration-batch.unload+1):
        start = load + batch.load
        finish = start + batch.duration
        if not _free(batch.loading, load, start):
            continue
        for unload in range(finish, horizon-batch.unload+1):
            release = unload + batch.unload
            events = load, start, start, finish, unload, release
            if events[:len(batch.actual)] != batch.actual:
                continue
            if any(t > cutoff for t in batch.actual):
                continue
            if len(batch.actual) < 5 and unload < cutoff:
                continue
            if _free(batch.unloading, unload, release) and release <= batch.deadline:
                yield events


def _clear(intervals, outages):
    used = list(outages)
    for rid, begin, end in intervals:
        if any(rid == key and begin < b and a < end for key, a, b in used):
            return False
        used.append((rid, begin, end))
    return True


def _downstream(jobs, horizon, cutoff, duration, outages):
    # For any fixed sequence the earliest admissible starts dominate later starts.
    for order in set(permutations(jobs)):
        free = cutoff
        for earliest, latest, due in order:
            start = max(free, earliest)
            while start <= latest and not _clear([("suffix", start, start+duration)], outages):
                start += 1
            free = start + duration
            if start > latest or free > min(horizon, due):
                break
        else:
            yield free


def optimum(batches, horizon, *, cutoff=0, outages=(), suffix=0, lag=0, maximum=None):
    if not 1 <= len(batches) <= 2 or horizon > 48 or sum(b.quantity for b in batches) > 5:
        raise ValueError("Oracle only supports small integer horizons and up to two batches")
    best = None
    for choices in product(*(_options(b, horizon, cutoff) for b in batches)):
        intervals, jobs = [], []
        for batch, (a, b, _, end, unload, release) in zip(batches, choices, strict=True):
            intervals.extend(((batch.machine, a, release), (batch.handler, a, b), (batch.handler, unload, release)))
            if suffix:
                latest = end + maximum if maximum is not None else horizon
                jobs.extend([(max(release, end+lag), latest, batch.deadline)]*batch.quantity)
        if not _clear(intervals, outages):
            continue
        finish = max(e[-1] for e in choices)
        if jobs:
            finish = min(_downstream(jobs, horizon, cutoff, suffix, outages), default=None)
            if finish is None:
                continue
        span = max(0, finish-cutoff)
        best = span if best is None else min(best, span)
    return best
