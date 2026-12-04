"""Enumerate integer schedules, minimizing freeze breaks, weighted tardiness, then makespan."""

from collections import Counter, defaultdict
from dataclasses import replace
from functools import cache
from graphlib import TopologicalSorter
from itertools import accumulate, combinations, product

from tests.helpers.oracle_model import MaterialNeed, Problem, Result, Slot, Station, StockLot, Task, Transfer, Unit


__all__ = ["MaterialNeed", "Problem", "Result", "Slot", "Station", "StockLot", "Task", "Transfer", "Unit",
           "feasible", "solve"]


def _available_work(problem, admitted):
    """Reserve held slots, check delivery demand and select the units eligible for future work."""
    if not problem.units:
        return problem
    units = {u.id: u for u in problem.units}
    if len(units) != len(problem.units):
        raise ValueError("Physical unit IDs must be unique")
    if any(u.status not in ("normal", "scrapped", "hold", "rework", "repair") for u in units.values()):
        raise ValueError("Unsupported unit disposition")
    for unit in units.values():
        if unit.status in ("rework", "repair") and (not unit.remaining_rework or
                not set(unit.remaining_rework) <= {task.id for task in problem.tasks if task.unit == unit.id}):
            return None
    if any(t.unit and t.unit not in units for t in problem.tasks):
        raise ValueError("Unknown task unit")
    normal = Counter(u.order for u in units.values() if u.status not in ("hold", "scrapped") and u.primary)
    losses = {u.order for u in units.values() if u.status == "scrapped" and u.primary}
    if any(normal[order] < problem.quantities.get(order, 0) for order in losses):
        return None
    stations, buffers = dict(problem.stations), dict(problem.buffers)
    isolated = tuple(u for u in units.values() if u.status in ("hold", "scrapped"))
    for u in isolated:
        if u.station is not None:
            station = stations[u.station]
            stations[u.station] = replace(station, capacity=station.capacity - 1)
        if u.buffer is not None:
            buffers[u.buffer] -= 1
    if any(s.capacity < 0 for s in stations.values()) or any(c < 0 for c in buffers.values()):
        return None
    tasks = tuple(t for t in problem.tasks if not t.unit or t.unit in admitted)
    active = {t.id for t in tasks}
    transfers = tuple(e for e in problem.transfers if e.successor in active)
    held_buffers = {u.buffer for u in isolated if u.buffer is not None}
    if any(e.predecessor not in active or e.buffer in held_buffers and buffers[e.buffer] == 0 for e in transfers):
        return None
    return replace(problem, tasks=tasks, transfers=transfers, stations=stations, buffers=buffers, units=())


def _admissions(problem):
    """Enumerate the alternatives when more normal replacement units exist than the required quantity."""
    if problem.kitting:
        for units, edges, ready in problem.kitting(problem.units, problem.tasks):
            yield from _admissions(replace(problem, units=units, kitting=None, checks=(*problem.checks, ready),
                                           transfers=(*problem.transfers, *(Transfer(*e) for e in edges))))
        return
    tasks = {task.id for task in problem.tasks}
    if any(n.task not in tasks or n.consume_at not in ("start", "end")
           or type(n.quantity) is not int or n.quantity < 0 for n in problem.material_needs):
        raise ValueError("Invalid material requirement or consumption instant")
    if (len({s.id for s in problem.stock_lots}) != len(problem.stock_lots)
            or any(type(s.available) is not int or s.available < 0 for s in problem.stock_lots)):
        raise ValueError("Invalid or duplicate supply lot")
    pools = defaultdict(list)
    affected = {u.order for u in problem.units if u.primary and u.status in ("hold", "scrapped")}
    for unit in problem.units:
        if unit.status not in ("hold", "scrapped") and unit.primary:
            pools[unit.order].append(unit.id)
    choices = []
    for order, ids in pools.items():
        count = min(len(ids), problem.quantities.get(order, len(ids))) if order in affected else len(ids)
        choices.append(combinations(ids, count))
    for selected in product(*choices):
        active = {uid for group in selected for uid in group} | {
            u.id for u in problem.units if not u.primary and u.status not in ("hold", "scrapped")}
        if (net := _available_work(problem, active)) is not None:
            yield net


def _incoming(problem):
    incoming = {task.id: [] for task in problem.tasks}
    if len(incoming) != len(problem.tasks):
        raise ValueError("Task IDs must be unique")
    for edge in problem.transfers:
        if edge.predecessor not in incoming or edge.successor not in incoming:
            raise ValueError("Unknown transfer endpoint")
        if edge.min_lag_s < 0 or (edge.max_wait_s is not None and edge.max_wait_s < 0):
            raise ValueError("Wait bounds must be nonnegative")
        if edge.buffer is not None and edge.buffer not in problem.buffers:
            raise ValueError("Unknown buffer")
        incoming[edge.successor].append(edge)
    return incoming


def _load_fits(intervals, capacity):
    changes = defaultdict(int)
    for start, end in intervals:
        changes[start] += 1
        changes[end] -= 1
    return all(level <= capacity for level in accumulate(changes[at] for at in sorted(changes)))


def _valid_slot(problem, task, slot):
    if task.id in problem.locked_visits and slot != problem.locked_visits[task.id]:
        return False
    if slot.station not in task.stations or slot.station not in problem.stations:
        return False
    if type(slot.start) is not int or type(slot.end) is not int:
        return False
    if task.id not in problem.locked_visits and slot.start < problem.earliest_s:
        return False
    if not 0 <= slot.start < slot.end <= problem.horizon or slot.end - slot.start != task.duration:
        return False
    if any(slot.start < end and start < slot.end for start, end in problem.stations[slot.station].unavailable):
        return False
    return not problem.hard_deadlines or slot.end <= problem.deadlines.get(task.job, problem.horizon)


def _transfers_fit(problem, schedule):
    buffers = defaultdict(list)
    for edge in problem.transfers:
        if edge.predecessor not in schedule or edge.successor not in schedule:
            continue
        end = schedule[edge.predecessor].end
        start = schedule[edge.successor].start
        if start - end < edge.min_lag_s or edge.max_wait_s is not None and start - end > edge.max_wait_s:
            return False
        if edge.buffer is not None:
            buffers[edge.buffer].append((end, start))
    return all(_load_fits(intervals, problem.buffers[key]) for key, intervals in buffers.items())


def _station_fits(problem, schedule, station):
    intervals = ((slot.start, slot.end) for slot in schedule.values() if slot.station == station)
    return _load_fits(intervals, problem.stations[station].capacity)


def _stock_covers(problem, schedule):
    """Enumerate integer splits between eligible physical lots at each scheduled material issue."""
    if not problem.material_needs:
        return True
    orders = {task.id: task.job for task in problem.tasks}
    demands = []
    for need in problem.material_needs:
        if need.task not in schedule or not need.quantity:
            continue
        when = getattr(schedule[need.task], need.consume_at)
        lots = tuple(i for i, lot in enumerate(problem.stock_lots)
                     if lot.item == need.item and lot.warehouse in need.warehouses and lot.arrival_s <= when
                     and (not lot.order or lot.order == orders[need.task])
                     and (not lot.operation or lot.operation == need.operation))
        demands.append((need.quantity, lots))

    @cache
    def cover(index, balances):
        if index == len(demands):
            return True
        quantity, eligible = demands[index]

        def split(position, remaining, balance):
            if not remaining:
                return cover(index + 1, balance)
            if sum(balance[i] for i in eligible[position:]) < remaining:
                return False
            source = eligible[position]
            for take in range(min(remaining, balance[source]), -1, -1):
                updated = balance[:source] + (balance[source] - take,) + balance[source + 1:]
                if split(position + 1, remaining - take, updated):
                    return True
            return False

        return split(0, quantity, balances)

    return cover(0, tuple(s.available for s in problem.stock_lots))


def feasible(problem, schedule):
    """Independently check every assignment, resource interval and inter-operation transfer."""
    return any(_check_schedule(net, schedule) for net in _admissions(problem))


def _check_schedule(problem, schedule):
    tasks = {task.id: task for task in problem.tasks}
    return (schedule.keys() == tasks.keys()
            and all(_valid_slot(problem, tasks[key], slot) for key, slot in schedule.items())
            and all(_station_fits(problem, schedule, station) for station in problem.stations)
            and _transfers_fit(problem, schedule) and _stock_covers(problem, schedule)
            and all(check(schedule) for check in problem.checks))


def _score(problem, tasks, schedule, frozen, objective):
    finish = defaultdict(int)
    for key, slot in schedule.items():
        finish[tasks[key].job] = max(finish[tasks[key].job], slot.end)
    tardiness = sum(max(0, end - problem.deadlines[job]) * problem.weights.get(job, 1)
                    for job, end in finish.items() if job in problem.deadlines)
    broken = sum((schedule[k].station, schedule[k].start) != (frozen[k].station, frozen[k].start)
                 for k in frozen.keys() & schedule.keys())
    prefix = (broken + len(frozen.keys() - tasks.keys()), tardiness)
    if objective:
        return prefix + objective(problem, schedule) if len(schedule) == len(tasks) else prefix
    return (*prefix, max(finish.values(), default=0))


def solve(problem, *, objective=None):
    """Return one exact optimum by backtracking, or None if the bounded instance is infeasible."""
    completed = {t.id for t in problem.tasks if t.completed}
    frozen = {k: v for k, v in problem.baseline.items() if k not in completed
              and problem.earliest_s <= v.start < problem.earliest_s + problem.freeze_horizon_s}
    solutions = (_solve_one(net, frozen, objective) for net in _admissions(problem))
    return min((s for s in solutions if s is not None), key=lambda r: r.stage_values, default=None)


def _solve_one(problem, frozen, objective):
    tasks = {task.id: task for task in problem.tasks}
    if problem.horizon < 0 or any(task.duration <= 0 for task in problem.tasks):
        raise ValueError("Invalid horizon or duration")
    if any(w < 0 for w in problem.weights.values()):
        raise ValueError("Tardiness weights must be nonnegative")
    incoming = _incoming(problem)
    sequence = tuple(TopologicalSorter({k: [e.predecessor for e in incoming[k]]
                                        for k in sorted(tasks, key=lambda k: (tasks[k].job, k))}).static_order())
    best, chosen = None, {}

    def search(index):
        nonlocal best
        score = _score(problem, tasks, chosen, frozen, objective)
        if best is not None and score >= best.stage_values:
            return
        if index == len(sequence):
            if _stock_covers(problem, chosen) and all(check(chosen) for check in problem.checks):
                best = Result(dict(chosen), score[1], max((s.end for s in chosen.values()), default=0), score[0], score)
            return
        key = sequence[index]
        task = tasks[key]
        first, last = 0, problem.horizon - task.duration
        for edge in incoming[key]:
            end = chosen[edge.predecessor].end
            first = max(first, end + edge.min_lag_s)
            if edge.max_wait_s is not None:
                last = min(last, end + edge.max_wait_s)
        for start, station in product(range(first, last + 1), task.stations):
            slot = Slot(station, start, start + task.duration)
            if _valid_slot(problem, task, slot):
                chosen[key] = slot
                if _station_fits(problem, chosen, station) and _transfers_fit(problem, chosen):
                    search(index + 1)
                del chosen[key]

    search(0)
    return best
