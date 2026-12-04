"""Four sequential rescheduling objectives with an incumbent and bound for each search."""

from math import ceil, inf, nextafter
from time import monotonic
from ._rolling_search import SEARCH_SEED, keep_incumbent, search_pass


STAGES = ("frozen_violations", "weighted_tardiness", "plan_perturbation", "efficiency")


def stage_row(name, status="NOT_RUN", value=None, bound=None):
    gap = None if value is None or bound is None else 100.0 * abs(value - bound) / max(1, abs(value))
    return dict(stage_name=name, status=status, objective_value=value, best_bound=bound, gap_pct=gap)


def _run_stage(cp_model, model, remaining):
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    if (seed := SEARCH_SEED.get()) is not None:
        solver.parameters.random_seed = seed
    solver.parameters.max_time_in_seconds = max(0.0, remaining)
    return solver, solver.solve(model)


def _integer_bound(bound):
    if abs(bound) >= 2**53:
        bound = nextafter(bound, -inf)
    return max(0, ceil(bound))


def _hint(model, solver):
    model.clear_hints()
    count = min(len(model.proto.variables), len(solver.response_proto.solution))
    for index, value in zip(range(count), solver.response_proto.solution):
        model.add_hint(model.get_int_var_from_proto_index(index), value)


def stable_search(cp_model, model, goals, deadline, frame=None):
    ledger = [stage_row(name) for name in STAGES]
    incumbent = None
    complete = True
    for index, (name, goal) in enumerate(zip(STAGES, goals, strict=True)):
        remaining = deadline - monotonic()
        if incumbent is not None and remaining <= 0:
            return incumbent, cp_model.FEASIBLE, tuple(ledger)
        model.minimize(goal)
        solver, status, lower, seconds = search_pass(_run_stage, cp_model, model, remaining, goals, frame, first=index == 0)
        if frame and frame.refine:
            solver, status = keep_incumbent(cp_model, incumbent, solver, status, goals, goal)
        if status == cp_model.UNKNOWN and incumbent is not None:
            value = incumbent.value(goal)
            ledger[index] = stage_row(name, "FEASIBLE", value, min(value, _integer_bound(lower)))
            return incumbent, cp_model.FEASIBLE, tuple(ledger)
        if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            ledger[index] = stage_row(name, solver.status_name(status))
            return solver, status, tuple(ledger)
        value = solver.value(goal)
        bound = value if status == cp_model.OPTIMAL else _integer_bound(lower)
        ledger[index] = stage_row(name, solver.status_name(status), value, bound)
        for previous in range(index):
            row = ledger[previous]
            if row["status"] == "FEASIBLE":
                improved = solver.value(goals[previous])
                if improved < row["objective_value"]:
                    model.add(goals[previous] <= improved)
                ledger[previous] = stage_row(row["stage_name"], "FEASIBLE",
                                             improved, row["best_bound"])
        complete &= status == cp_model.OPTIMAL
        if status == cp_model.FEASIBLE and (seconds >= remaining or monotonic() >= deadline):
            return solver, status, tuple(ledger)
        incumbent = solver
        if index + 1 < len(STAGES):
            model.add(goal <= value)
            _hint(model, solver)
    return solver, cp_model.OPTIMAL if complete else cp_model.FEASIBLE, tuple(ledger)
