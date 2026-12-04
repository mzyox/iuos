"""Sequence strategy and a separate assumption-based feasibility replay for conflicts."""

from time import monotonic, perf_counter

from iuos.domain.flow import model_input, weighted_lateness
from iuos.domain.solver_status import sufficient_conflict

from ._flow_material import diagnose_material_shortages
from ._baseline_hints import flow_frame
from ._cp_search import solve_tiers
from ._cp_perturbation import perturbation
from ._stable_search import stable_search
from ._flow_model import FLOW_GOALS, build_flow_model, materialize_stages
from ._flow_opening import missing_wait_clocks, opening_scene
from ._flow_isolation import Isolation, isolated_schedule, empty_result
from ._strategy import CoverageError
from ._lot_model import materialize_lots


def _explain(cp_model, inputs, remaining):
    model = cp_model.CpModel()
    names = {}

    def guard(constraint, object_id, **details):
        lit = model.new_bool_var(f"{constraint}:{object_id}:{len(names)}")
        model.add_assumption(lit)
        names[lit.index] = dict(constraint=constraint, object_id=object_id, **details)
        return lit

    build_flow_model(model, *inputs, guard)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = max(0.0, min(remaining, 5.0))
    if inputs[0].get("resource_slots"):
        # Presolve may return a representative slot literal outside the original assumptions.
        solver.parameters.cp_model_presolve = False
    status = solver.solve(model)
    if status == cp_model.INFEASIBLE and all(i in names for i in solver.sufficient_assumptions_for_infeasibility()):
        core = [names[i] for i in solver.sufficient_assumptions_for_infeasibility()]
        method = "cp_sat_assumptions"
    else:
        core = list(names.values())
        method = "all_active_constraints"
    if not core:
        scene = inputs[0]
        core = [dict(constraint="flow_structure", object_id=scene["plant_namespace"],
                     horizon_s=scene["horizon_s"], lines=list(scene["lines"]))]
    return sufficient_conflict(core, method), solver.wall_time


def solve_flow(cp_model, version, scene, *, objective="changeover", horizon_min=None, executions=(), reservations=(),
               as_of=None, allow_tardiness=False, max_solve_seconds=30.0, feasibility_only=False, anchors=None,
               stability=None, search=None):
    scene = model_input(scene)
    policy = Isolation(scene, tuple(executions), as_of)
    def solve(selected, limit, branch):
        return _solve_admitted(cp_model, version, selected, objective=objective, horizon_min=horizon_min,
                               executions=branch.executions, reservations=(*reservations, *branch.windows), as_of=as_of,
                               allow_tardiness=allow_tardiness, max_solve_seconds=limit,
                               feasibility_only=feasibility_only, anchors=anchors, stability=stability, search=search)
    if not policy.excluded:
        plan = solve(policy.project(policy.units.keys()), max_solve_seconds, policy)
        plan.pop("_incumbent_objectives", None)
        return plan
    horizon = min(scene["horizon_s"], horizon_min * 60) if horizon_min else scene["horizon_s"]
    if policy.shortfall:
        reason = sufficient_conflict(policy.shortfall, "deliverable_unit_count")
        return empty_result(policy, as_of, objective, horizon, allow_tardiness, "INFEASIBLE", reason)
    plan = isolated_schedule(solve, policy, as_of, objective, horizon, allow_tardiness, max_solve_seconds, feasibility_only)
    plan.pop("_incumbent_objectives", None)
    return plan


def _search(cp, model, scene, data, freeze, objective, stability, deadline, probe, frame, build_started):
    horizon = scene["horizon_s"]
    weighted = weighted_lateness(scene, data.tardiness)
    if objective == "reschedule_stable":
        keys = stability.baseline.keys() if stability else set()
        penalty = perturbation(model, stability, data.assignments(scene, keys), flow=True, frame=frame)
        score = data.finish + data.cost
        goals = sum(freeze), weighted, penalty, score
        if frame:
            frame.options.build_s += perf_counter() - build_started
        solver, status, ledger = stable_search(cp, model, goals, deadline, frame)
        vector = tuple(solver.value(g) for g in goals) if status in (cp.OPTIMAL, cp.FEASIBLE) else ()
        bound = ledger[-1]["best_bound"]
        return solver, status, score, bound, dict(lexicographic_stages=ledger, _incumbent_objectives=vector)
    if objective == "changeover":
        score = data.cost * (horizon + 1) + data.finish
    else:
        score = data.finish * (data.max_cost + 1) + data.cost
    if data.tardiness:
        score += weighted * ((horizon + 1) * (data.max_cost + 1))
    if frame:
        frame.options.build_s += perf_counter() - build_started
    workers = 1 if frame and frame.options.use_lns else 8
    solver, status, bound = solve_tiers(cp, model, () if probe else (score,), deadline, freeze, workers=workers, frame=frame)
    return solver, status, score, bound, {}


def _solve_admitted(
    cp_model, version, scene, *, objective: str = "changeover", horizon_min: int | None = None, executions=(), reservations=(),
    as_of=None, allow_tardiness=False, max_solve_seconds=30.0, feasibility_only=False, anchors=None, stability=None, search=None,
) -> dict:
    """Sequence the stage flow in integer shift seconds."""
    build_started = perf_counter()
    scene, executions, _ = opening_scene(model_input(scene), executions)
    if missing := missing_wait_clocks(scene):
        raise CoverageError("flow_sequence", {"max_wait_s": missing})
    if objective not in FLOW_GOALS:
        raise ValueError(f"Unsupported flow scheduling objective: {objective}")
    horizon = scene["horizon_s"]
    if type(horizon) is not int or horizon <= 0:
        raise ValueError("Flow shift horizon must be a positive integer in seconds")
    if horizon_min is not None:
        if type(horizon_min) is not int or horizon_min <= 0:
            raise ValueError("Requested horizon must be a positive integer in minutes")
        horizon = min(horizon, horizon_min * 60)
        scene = {**scene, "horizon_s": horizon}

    model = cp_model.CpModel()
    inputs = scene, tuple(executions), tuple(reservations), as_of, allow_tardiness
    data = build_flow_model(model, *inputs, lambda *_, **kw: True)
    freeze = data.freeze(model, scene, anchors)
    frame = flow_frame(model, data, scene, reservations, as_of, search)
    started = monotonic()
    solver, status, score, bound, ledger = _search(cp_model, model, scene, data, freeze, objective, stability,
                                                   started + max_solve_seconds, feasibility_only, frame, build_started)
    seconds = monotonic() - started

    plan = {**ledger,
        "allow_tardiness": allow_tardiness, "tardiness_s": {}, "total_tardiness_s": 0,
        "infeasibility_explanation": {}, "goal": FLOW_GOALS[objective], "status": solver.status_name(status),
        "objective_value": None, "objective_bound": None,
        "solver_seconds": round(seconds, 3), "solver": f"OR-Tools {version} CP-SAT",
        "horizon_s": horizon, "as_of": as_of, "makespan_s": None, "total_cost": None, "stages": {},
    }
    if status == cp_model.MODEL_INVALID:
        plan["model_error"] = model.validate() or "CP-SAT rejected the flow scheduling model"
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        late = {order: solver.value(var) for order, var in data.tardiness.items()}
        plan.update(
            tardiness_s=late, total_tardiness_s=weighted_lateness(scene, late),
            objective_value=solver.value(score) if ledger or not feasibility_only else 0,
            objective_bound=bound,
            makespan_s=solver.value(data.finish),
            total_cost=solver.value(data.cost),
            stages=materialize_stages(scene, data, solver),
            material_lot_allocations=materialize_lots(data.lots, solver),
        )
        if freeze:
            plan["frozen_violations_count"] = solver.value(sum(freeze))
    elif status == cp_model.INFEASIBLE and not feasibility_only:
        conflict, explanation_seconds = _explain(cp_model, inputs, max_solve_seconds - seconds)
        shortages = diagnose_material_shortages(scene, horizon, executions=executions, soft=allow_tardiness)
        plan.update(infeasibility_explanation=conflict, solver_seconds=round(seconds + explanation_seconds, 3),
                    material_shortages=shortages)
    return plan
