"""Common scheduling entry point and the sole CP-SAT import boundary."""

from dataclasses import replace
from math import ceil, isfinite

from ortools import __version__ as ORTOOLS_VERSION
from ortools.sat.python import cp_model

from iuos.domain.discrete_extensions import discrete_active
from iuos.domain.batch_contract import batch_active
from iuos.domain import CandidatePlan
from iuos.domain.plan_identity import candidate_id
from iuos.domain.assembly import assembly_mode
from iuos.domain.fidelity import fidelity_fields, require_fidelity
from iuos.domain.warehouse_reservations import reservation_actions
from ._freeze_window import freeze_context, freeze_fields
from ._stability_report import stability_fields, validate_preferences
from ._schedule_time import APPROVAL_WINDOW_SECONDS, flow_as_of, interval_window
from ._strategy import STRATEGIES, CoverageError, active_constraints, select_strategy, with_windows
from ._thresholds import search_thresholds, wait_thresholds
from ._unit_disposition import terminal_plan


def solve_flow_schedule(scene, **options):
    """Compatibility entry for native shift import and replay tools."""
    from ._flow_solver import solve_flow
    return solve_flow(cp_model, ORTOOLS_VERSION, scene, **options)


def diagnose_material_shortages(graph, horizon_s=None):
    from ._stock_diagnosis import diagnose_snapshot
    return diagnose_snapshot(graph, horizon_s)


def _search_options(context, warm, lns, size, seed):
    from ._rolling_search import SearchOptions
    for name, value in (("use_warm_start", warm), ("use_lns", lns)):
        if type(value) is not bool:
            raise ValueError(f"{name} must be a boolean")
    if type(size) is not int or size < 1:
        raise ValueError("lns_neighborhood_size must be a positive integer")
    if type(seed) is not int or not 0 <= seed <= 2**31-1:
        raise ValueError("random_seed must be a nonnegative signed 32-bit integer")
    return SearchOptions(baseline=context.baseline, use_warm_start=warm, use_lns=lns,
                         random_seed=seed, lns_neighborhood_size=size)


def _reservations(graph, flow, as_of):
    from .flow_dispatch import shift_reservations
    from ._execution_windows import shift_anchor, shift_second

    from iuos.domain.flow_instances import flow_task_index
    planned = set(flow_task_index(flow.to_model()["units"]))
    anchor = shift_anchor(flow)
    yield from shift_reservations(graph, planned, anchor, as_of=as_of)
    for rid, resource in graph.resources.items():
        if not resource.is_available():
            yield rid, max(0, shift_second(as_of, anchor)) if as_of else 0, flow.horizon_s
        for left, right in resource.unavailable_windows:
            start, end = interval_window(left, right, anchor, flow.timezone)
            if end <= start:
                raise ValueError(f"Invalid calendar interval on {rid}")
            yield rid, start, end


def _flow_candidate(graph, order_ids, horizon_min, objective, horizon_s, **options):
    from .flow_dispatch import scheduled_flow_operations
    from ._execution_windows import shift_anchor
    from ._shift_quota import external_usage
    from iuos.domain.flow_instances import flow_task_index
    from iuos.domain.flow_requirements import model_for_graph

    flow = graph.planning.flow
    if order_ids is not None and set(order_ids) != graph.orders.keys():
        raise ValueError("订单共用产线、缓冲区和换型约束，请对整班订单一起排程。")
    if horizon_s is not None:
        flow = replace(flow, horizon_s=min(flow.horizon_s, horizon_s))
    locked = tuple(row for row in graph.executions.values() if row.assignment_locked())
    reservations = tuple(_reservations(graph, flow, options["as_of"]))
    model = model_for_graph(flow, graph)
    model["reserved_units"] = external_usage(graph, flow_task_index(model["units"]), shift_anchor(flow),
                                             options["as_of"], flow=True)
    raw = solve_flow_schedule(model, objective=objective, horizon_min=horizon_min,
                           executions=locked, reservations=reservations, **options)
    feasible = raw["status"] in ("FEASIBLE", "OPTIMAL")
    operations = scheduled_flow_operations(flow, raw) if feasible else ()
    return CandidatePlan(
        "", graph.plant_namespace, operations, graph.version_tokens, objective, feasible=feasible,
        order_ids=tuple(sorted(graph.orders)), plant_timezone=flow.timezone, shift_start=flow.shift_start,
        shift_started_at=graph.planning.shift_started_at, wall_clock_bound=graph.planning.wall_clock_bound, as_of=options["as_of"],
        flow_result=raw, material_lot_allocations=tuple(raw.get("material_lot_allocations", ())),
        frozen_violations_count=raw.get("frozen_violations_count", 0),
        lexicographic_stages=tuple(raw.get("lexicographic_stages", ())),
        horizon_s=raw["horizon_s"], makespan_s=raw.get("makespan_s") or 0,
        makespan_min=ceil((raw.get("makespan_s") or 0) / 60), total_cost=raw.get("total_cost") or 0,
        objective_score=raw.get("objective_value") or 0, status=raw["status"], solver_seconds=raw.get("solver_seconds", 0),
        material_shortages=tuple(raw.get("material_shortages", ())),
        infeasibility_explanation=raw.get("infeasibility_explanation", {}),
        rejected_candidates={"invalid_model": raw["model_error"]} if raw.get("model_error") else {},
        allow_tardiness=options["allow_tardiness"], tardiness_s=raw.get("tardiness_s", {}),
        total_tardiness_s=raw.get("total_tardiness_s", 0), created_at=graph.synced_at,
    )


def _planning_cut(graph, as_of):
    spec = graph.planning
    if spec.flow:
        return graph.synced_at if spec.wall_clock_bound else ""
    if not spec.shift_started_at or (spec.wall_clock_bound and as_of is None):
        return graph.synced_at
    return ""


def _order_scope(graph, order_ids):
    orders = None if order_ids is None else tuple(order_ids)
    if discrete_active(graph) and orders is not None and set(orders) != graph.orders.keys():
        raise CoverageError("discrete_job_shop", {"partial_discrete_scope": sorted(set(graph.orders) ^ set(orders))})
    return orders


def _timed(cp, graph, hybrid, mode, search, **options):
    from ._batch_solver import _Batches, solve_batch
    from ._hybrid_solver import HybridSchedule
    return solve_batch(cp, graph, factory=HybridSchedule if hybrid else _Batches,
                       search=search if hybrid else None, mode=mode, **options)


def plan_schedule(graph, order_ids=None, horizon_min=None, objective=None, shift_start="08:00", plant_timezone="UTC",
                  *, strategy=None, horizon_s=None, as_of=None, allow_tardiness=False, ad_hoc_unavailable_windows=(),
                  diagnose_thresholds=False, approval_lead_seconds=APPROVAL_WINDOW_SECONDS, max_solve_seconds=None,
                  freeze_horizon_s: int = 0, baseline_plan: CandidatePlan | None = None,
                  alpha=1, beta=1, gamma=1, retention_tolerance_s=0, use_warm_start: bool = True,
                  use_lns: bool = False, lns_neighborhood_size: int = 12, random_seed: int = 42,
                  hybrid_mode="exact"):
    weights = alpha, beta, gamma
    validate_preferences(weights, retention_tolerance_s)
    require_fidelity(graph)
    if any(type(flag) is not bool for flag in (allow_tardiness, diagnose_thresholds)):
        raise ValueError("allow_tardiness and diagnose_thresholds must be booleans")
    if horizon_s is not None and (type(horizon_s) is not int or horizon_s <= 0):
        raise ValueError("horizon_s must be positive integer seconds")
    if horizon_s is not None and horizon_min is not None:
        raise ValueError("Specify only one of horizon_s and horizon_min")
    if not isinstance(ad_hoc_unavailable_windows, (tuple, list)):
        raise ValueError("ad_hoc_unavailable_windows must be a list")
    graph = with_windows(graph, ad_hoc_unavailable_windows)
    chosen, covered = select_strategy(graph, strategy, allow_tardiness)
    flow = chosen.strategy_id == "flow_sequence"
    if flow and graph.planning.wall_clock_bound:
        as_of = flow_as_of(graph.synced_at, as_of)
    limit = max_solve_seconds if max_solve_seconds is not None else (30.0 if flow else 10.0)
    if not isfinite(limit) or limit <= 0:
        raise ValueError("Solver time limit must be positive")
    orders = _order_scope(graph, order_ids)
    hybrid = chosen.strategy_id == "hybrid_plant"
    if hybrid_mode != "exact" and not (hybrid and hybrid_mode == "decomposed"):
        raise ValueError("A decomposed search is supported only for hybrid_plant")
    timed = hybrid or batch_active(graph)
    objective = objective or ("makespan" if flow or timed else "makespan_energy")
    if timed:
        from ._batch_solver import batch_request
        as_of = batch_request(graph, orders, objective, as_of, freeze_horizon_s, baseline_plan, use_lns)
    if graph.planning.shift_started_at:
        plant_timezone = graph.planning.plant_timezone
    stable = objective == "reschedule_stable"
    context = freeze_context(graph, orders, shift_start, plant_timezone, as_of, freeze_horizon_s, baseline_plan, weights, stable)
    search = _search_options(context, use_warm_start, use_lns, lns_neighborhood_size, random_seed)

    def solve(current, *, probe=False, timeout=limit):
        if timed:
            return _timed(cp_model, current, hybrid, hybrid_mode, search, horizon_min=horizon_min, horizon_s=horizon_s,
                          as_of=as_of, max_solve_seconds=timeout, feasibility_only=probe)
        terminal = terminal_plan(current, orders, objective, flow, horizon_s, horizon_min, as_of, allow_tardiness)
        if terminal is not None:
            return replace(terminal, shift_start=current.planning.flow.shift_start if flow else shift_start,
                           plant_timezone=context.zone, frozen_violations_count=len(context.anchors) if terminal.feasible else 0)
        options = dict(as_of=as_of, allow_tardiness=allow_tardiness, max_solve_seconds=timeout,
                       feasibility_only=probe, anchors=context.anchors, search=None if probe else search)
        if stable:
            options["stability"] = context
        if assembly_mode(current):
            from ._assembly_solver import solve_assembly
            return solve_assembly(cp_model, current, orders, horizon_min, objective, shift_start, plant_timezone,
                                  horizon_s=horizon_s, approval_lead_seconds=approval_lead_seconds, **options)
        if flow:
            return _flow_candidate(current, orders, horizon_min, objective, horizon_s, **options)
        from ._job_solver import solve_job
        return solve_job(cp_model, current, orders, 480 if horizon_min is None else horizon_min, objective,
                         shift_start, plant_timezone, approval_lead_seconds=approval_lead_seconds,
                         horizon_s=horizon_s if horizon_min is not None else horizon_s or current.planning.horizon_s or None,
                         **options)

    plan = solve(graph)
    return _finish(graph, plan, context, chosen, covered, search, solve, limit, diagnose_thresholds,
                   allow_tardiness, as_of, ad_hoc_unavailable_windows, retention_tolerance_s)


def _finish(graph, plan, context, chosen, covered, search, solve, limit, diagnose_thresholds,
            allow_tardiness, as_of, ad_hoc_unavailable_windows, retention_tolerance_s):
    freeze = freeze_fields(context, plan, graph)
    if plan.feasible and plan.frozen_violations_count != freeze["frozen_violations_count"]:
        raise RuntimeError("The CP-SAT freeze count disagrees with its materialized operations")
    thresholds = search_thresholds(graph, plan, solve, limit) if diagnose_thresholds and not allow_tardiness else ()
    thresholds += wait_thresholds(plan)
    actions = (*plan.pending_external_actions, *reservation_actions(graph, plan.material_lot_allocations))
    plan = replace(plan, strategy_id=chosen.strategy_id, covered_constraints=covered, critical_thresholds=thresholds,
                   planning_cut_at=_planning_cut(graph, as_of),
                   pending_external_actions=actions, dispatch_executable=plan.dispatch_executable and not actions
                   and "resource_slots" not in covered and not discrete_active(graph),
                   ad_hoc_unavailable_windows=tuple(ad_hoc_unavailable_windows),
                   snapshot_id=graph.capture_id, consistency=graph.consistency, **fidelity_fields(graph), **freeze,
                   **stability_fields(context, plan, graph, retention_tolerance_s))
    return replace(plan, plan_id=candidate_id(plan), search_telemetry={**search.report(), **plan.search_telemetry})


solve_schedule = plan_schedule
