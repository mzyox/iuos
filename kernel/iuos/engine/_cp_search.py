"""Solve objective tiers in order under one deadline and preserve the best certified incumbent."""

from time import monotonic, perf_counter

from ._baseline_hints import job_frame
from ._cp_freeze import job_assignments
from ._cp_perturbation import perturbation
from ._rolling_search import SEARCH_SEED, keep_incumbent, search_pass
from ._stable_search import _hint, stable_search


def solve_tiers(cp_model, model, objectives, deadline, freeze, *, workers, frame=None):
    tiers = [(False, goal) for goal in objectives]
    if freeze:
        tiers.insert(0, (True, sum(freeze)))
    incumbent = None
    def run(cp, current, seconds):
        solver = cp.CpSolver()
        solver.parameters.num_search_workers = workers
        seed = SEARCH_SEED.get()
        if seed is not None or workers > 1:
            solver.parameters.random_seed = 42 if seed is None else seed
        solver.parameters.stop_after_first_solution = workers > 1 and not tiers
        solver.parameters.max_time_in_seconds = max(0.0, seconds)
        return solver, solver.solve(current)
    if frame:
        frame.options.workers = workers
    goals = tuple(goal for _, goal in tiers)
    for index, (primary, goal) in enumerate(tiers or [(False, None)]):
        if goal is not None:
            model.minimize(goal)
        solver, status, bound, _ = search_pass(run, cp_model, model, deadline-monotonic(), goals, frame, first=index == 0)
        if frame and frame.refine and goal is not None:
            solver, status = keep_incumbent(cp_model, incumbent, solver, status, goals, goal)
        if status == cp_model.UNKNOWN and incumbent is not None:
            return incumbent, cp_model.FEASIBLE, None
        if status == cp_model.FEASIBLE:
            if not primary:
                return solver, status, bound
            # A zero count proves the physical lower bound even at a time limit.
            if solver.value(goal) > 0:
                return solver, cp_model.UNKNOWN, None
        elif status != cp_model.OPTIMAL:
            return solver, status, None
        incumbent = solver
        if goal is not None:
            model.add(goal == solver.value(goal))
            if frame and frame.refine and index + 1 < len(goals):
                _hint(model, solver)
    return solver, cp_model.OPTIMAL, bound if objectives else None


def optimize_job(cp_model, schedule, deadline, feasibility_only, stability=None, search=None):
    schedule.ledger, schedule.stable_goals = (), ()
    frame = job_frame(schedule, search)
    if schedule.plan.objective == "reschedule_stable":
        keys = stability.baseline.keys() if stability else set()
        penalty = perturbation(schedule.model, stability, job_assignments(schedule, keys),
                               flow=schedule.graph.planning.flow is not None, frame=frame)
        schedule.stable_goals = sum(schedule.freeze), schedule.weighted, penalty, schedule.score
        if search:
            search.build_s += perf_counter() - schedule.build_started
        solver, status, schedule.ledger = stable_search(cp_model, schedule.model, schedule.stable_goals, deadline, frame)
    else:
        if search:
            search.build_s += perf_counter() - schedule.build_started
        solver, status = _legacy_job(cp_model, schedule, deadline, feasibility_only, frame)
    core = ()
    if status == cp_model.INFEASIBLE:
        core = solver.sufficient_assumptions_for_infeasibility()
        if schedule.model.has_objective() and monotonic() < deadline:
            schedule.model.clear_objective()
            solver.parameters.max_time_in_seconds = max(0.0, deadline - monotonic())
            if solver.solve(schedule.model) == cp_model.INFEASIBLE:
                core = solver.sufficient_assumptions_for_infeasibility()
    return solver, solver.status_name(status), core


def _legacy_job(cp_model, schedule, deadline, feasibility_only, frame):
    goals = []
    if not feasibility_only:
        if schedule.tardiness:
            goals.append(schedule.weighted)
        if schedule.review is not None and not schedule.tardiness:
            goals.append(-schedule.review)
        goals.append(schedule.score)
        if schedule.review is not None and schedule.tardiness:
            goals.append(-schedule.review)
    solver, status, _ = solve_tiers(cp_model, schedule.model, goals, deadline, schedule.freeze, workers=1, frame=frame)
    return solver, status


def stable_quality(schedule, solver):
    return {"incumbent_objectives": tuple(solver.value(g) for g in schedule.stable_goals)} if schedule.ledger else {}
