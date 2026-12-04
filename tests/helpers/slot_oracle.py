"""Independent exhaustive oracle for tiny one-stage, one-parent flow instances.

Every visit chooses a named slot and integer start. All intervals are half-open
shift seconds. A negative start is possible only for locked opening work. Historical
prefixes are per slot, outside the current quota; prior in-shift quota use is
explicit. Setup immediately precedes new processing and uses that same slot.
A global per-option cap applies to final-stage starts. The objective is the
lexicographic pair (new setup cost, completion time), without deadlines.
"""

from dataclasses import dataclass, field
from itertools import groupby, product


@dataclass(frozen=True)
class Slot:
    slot_id: str
    initial_setup: str
    prefix: tuple[str, ...] = ()


@dataclass(frozen=True, order=True)
class Placement:
    resource_id: str
    slot_id: str
    start: int
    end: int


@dataclass(frozen=True)
class Visit:
    instance: str
    unit: str
    family: str
    duration: int
    allowed: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    lock: Placement | None = None
    release: int = 0


@dataclass(frozen=True)
class Block:
    """A hold or reservation has one slot. None means a whole-parent blackout."""
    identity: str
    slot_id: str | None
    start: int
    end: int


@dataclass(frozen=True)
class Machine:
    resource_id: str
    horizon: int
    slots: tuple[Slot, ...]
    visits: tuple[Visit, ...]
    quota: int | None = None
    used: int = 0
    changes: dict[tuple[str, str], tuple[int, int]] = field(default_factory=dict)
    blocks: tuple[Block, ...] = ()
    minimum: int = 1
    maximum: int | None = None
    caps: tuple[tuple[str, int, int], ...] = ()
    shared_setup: bool = False


@dataclass(frozen=True)
class Result:
    objective: tuple[int, int]
    assignments: dict[str, Placement]


def _count(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid integer parameter")


def _validate(p):
    names = {s.slot_id for s in p.slots}
    if not names or not all(names) or len(names) != len(p.slots) or p.shared_setup:
        raise ValueError("Named, independently prepared slots required")
    _count(p.horizon, 1)
    _count(p.used)
    _count(p.minimum, 1)
    if p.maximum is not None:
        _count(p.maximum, p.minimum)
    if p.quota is not None:
        _count(p.quota)
    if len({v.instance for v in p.visits}) != len(p.visits):
        raise ValueError("Duplicate visit")
    for v in p.visits:
        _count(v.duration, 1)
        _count(v.release)
        if not v.instance or not v.unit or not set(v.allowed) <= names or (v.lock and v.lock.slot_id not in names):
            raise ValueError("Bad visit identity or slot")
    seen = {}
    for b in p.blocks:
        if (b.slot_id is not None and b.slot_id not in names or type(b.start) is not int
                or type(b.end) is not int or b.start >= b.end or seen.setdefault(b.identity, b) != b):
            raise ValueError("Bad or inconsistent reservation")
    for duration, cost in p.changes.values():
        _count(duration)
        _count(cost)
    for _, size, cap in p.caps:
        _count(size, 1)
        _count(cap)


def _local_cost(p, slot, rows):
    if not rows:
        return 0
    families = slot.prefix + tuple(v.family for _, v in rows)
    consumed = 0
    for _, group in groupby(families):
        size = len(list(group))
        consumed += size
        if consumed > len(slot.prefix) and (size < p.minimum or p.maximum is not None and size > p.maximum):
            return None
    previous = slot.prefix[-1] if slot.prefix else slot.initial_setup
    free, cost = None, 0
    for a, v in rows:
        change = p.changes.get((previous, v.family), (0, 0) if previous == v.family else None)
        if a.start < 0:
            change = (0, 0)  # Already running before the cut.
        if change is None:
            return None
        duration, price = change
        setup = a.start - duration
        if (a.start >= 0 and setup < 0) or (free is not None and setup < free):
            return None
        if any(b.slot_id in (None, slot.slot_id) and setup < b.end and b.start < a.end for b in p.blocks):
            return None
        previous, free = v.family, a.end
        cost += price
    return cost


def _score(p, assigned):
    if assigned.keys() != {v.instance for v in p.visits}:
        return None
    if p.quota is not None and len(assigned) + p.used > p.quota:
        return None
    by_slot = {s.slot_id: [] for s in p.slots}
    for v in p.visits:
        a = assigned[v.instance]
        if (not isinstance(a, Placement) or a.resource_id != p.resource_id or a.slot_id not in by_slot
                or type(a.start) is not int or type(a.end) is not int or a.end - a.start != v.duration
                or not 0 < a.end <= p.horizon or v.allowed and a.slot_id not in v.allowed
                or v.lock is not None and a != v.lock or v.lock is None and a.start < v.release):
            return None
        by_slot[a.slot_id].append((a, v))
    total = 0
    for s in p.slots:
        rows = sorted(by_slot[s.slot_id], key=lambda pair: pair[0].start)
        cost = _local_cost(p, s, rows)
        if cost is None:
            return None
        total += cost
    ordered = sorted(p.visits, key=lambda v: (assigned[v.instance].start, v.unit, v.instance))
    for option, size, cap in p.caps:
        for start in range(len(ordered) - size + 1):
            if sum(option in v.options for v in ordered[start:start + size]) > cap:
                return None
    return total, max((a.end for a in assigned.values()), default=0)


def feasible(problem, assignments):
    _validate(problem)
    return _score(problem, assignments) is not None


def _candidates(p, visit):
    if visit.lock:
        yield visit.lock
        return
    for slot in sorted(visit.allowed or tuple(s.slot_id for s in p.slots)):
        for start in range(visit.release, p.horizon - visit.duration + 1):
            yield Placement(p.resource_id, slot, start, start + visit.duration)


def solve(problem):
    """Enumerate the entire bounded product, breaking equal objectives by stable IDs."""
    _validate(problem)
    ordered = sorted(problem.visits, key=lambda v: v.instance)
    best = None
    for combo in product(*(_candidates(problem, v) for v in ordered)):
        assignment = {v.instance: row for v, row in zip(ordered, combo)}
        score = _score(problem, assignment)
        if score is not None and (best is None or score < best.objective):
            best = Result(score, assignment)
    return best
