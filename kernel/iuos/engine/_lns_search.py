"""Seeded local searches on restricted copies. Local bounds never certify global optimality."""

from collections import Counter
from random import Random
from time import perf_counter


def _vector(solver, goals):
    return tuple(solver.value(goal) for goal in goals)


def _neighborhood(frame, solver, iteration):
    states, changed, busy = {}, [], Counter()
    movable = []
    for key in sorted(frame.assignments):
        start, choices = frame.assignments[key]
        resources = tuple(sorted(r for r, var in choices.items() if solver.value(var)))
        second = solver.value(start)
        states[key] = second, resources
        if isinstance(start, int):
            continue
        movable.append(key)
        busy.update(resources)
        anchor = frame.options.baseline.get(key)
        if anchor is None or anchor.start_s != second or anchor.resource_ids != resources:
            changed.append(key)
    if len(movable) < 2:
        return (), ()
    rng = Random(frame.options.random_seed + iteration)
    bottleneck = busy.most_common(1)[0][0] if busy else None
    pivots = changed or [k for k in movable if bottleneck in states[k][1]] or movable
    pivot = rng.choice(pivots)
    time, resources = states[pivot]
    def distance(key):
        second, stations = states[key]
        return key != pivot, not set(stations).intersection(resources), abs(time-second), rng.random()
    size = min(frame.options.lns_neighborhood_size, max(1, len(movable)//2))
    free = tuple(sorted(sorted(movable, key=distance)[:size]))
    return free, tuple(sorted(states.keys() - set(free)))


def _local_model(model, assignments, fixed, incumbent):
    clone = model.clone()
    clone.clear_hints()
    for key in fixed:
        start, choices = assignments[key]
        for var in (start, *choices.values()):
            if not isinstance(var, int):
                clone.add(var == incumbent.value(var))
    for index, value in zip(range(len(clone.proto.variables)), incumbent.response_proto.solution):
        clone.add_hint(clone.get_int_var_from_proto_index(index), value)
    return clone


def _local_run(cp, model, remaining):
    from ._rolling_search import SEARCH_SEED
    solver = cp.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = SEARCH_SEED.get() or 0
    solver.parameters.max_time_in_seconds = max(0.0, remaining)
    solver.parameters.max_deterministic_time = 0.2
    return solver, solver.solve(model)


def _improve(cp, model, frame, goals, incumbent, first, deadline):
    best = incumbent
    status = "NOT_RUN"
    for goal in goals[first:]:
        if isinstance(goal, int):
            continue
        remaining = deadline - perf_counter()
        if remaining <= 0:
            break
        model.minimize(goal)
        trial, code = frame.options.run(_local_run, cp, model, remaining)
        status = trial.status_name(code)
        if code not in (cp.FEASIBLE, cp.OPTIMAL):
            break
        if _vector(trial, goals) < _vector(best, goals):
            best = trial
        # The retained incumbent is a witness to feasibility of each successive upper bound.
        model.add(goal <= best.value(goal))
    return best, status


def refine(cp, model, frame, goals, incumbent, first_certified, budget):
    deadline = perf_counter() + budget
    first = int(first_certified)
    if first >= len(goals):
        return incumbent
    for iteration in range(2):
        now = perf_counter()
        if now >= deadline:
            break
        free, fixed = _neighborhood(frame, incumbent, iteration)
        if not free:
            break
        before = _vector(incumbent, goals)
        build = perf_counter()
        local = _local_model(model, frame.assignments, fixed, incumbent)
        if first_certified and not isinstance(goals[0], int):
            local.add(goals[0] <= before[0])
        frame.options.build_s += perf_counter() - build
        incumbent, status = _improve(cp, local, frame, goals, incumbent, first, now + (deadline-now)/(2-iteration))
        after = _vector(incumbent, goals)
        frame.options.neighborhoods.append(dict(iteration=iteration, before=before, after=after, status=status,
                                               free_instances=free, fixed_instances=fixed, accepted=after < before))
    return incumbent
