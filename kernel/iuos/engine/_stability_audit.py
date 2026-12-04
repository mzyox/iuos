"""Check frozen schedule comparisons and objective values without repeating the solver search."""

from collections import defaultdict
from math import isclose, isfinite

from iuos.domain.canonical import canonical_json
from iuos.domain.instances import instance_key
from ._execution_windows import shift_second
from ._discrete_audit import transition_price
from ._freeze_window import replay_context
from ._schedule_time import effective_due_seconds
from ._stability_metrics import concrete_metrics, perturbation
from ._stability_report import STAGES, optimality_gap, validate_preferences


class StabilityViolation(ValueError):
    pass


def _job_totals(plan, graph, ctx):
    ends, energy = defaultdict(list), 0
    locked = {instance_key(row) for row in graph.executions.values() if row.assignment_locked()}
    for op in plan.operations:
        a, b = shift_second(op.starts_at, ctx.origin), shift_second(op.ends_at, ctx.origin)
        ends[op.order_id].append(b)
        if instance_key(op) not in locked:
            for rid in op.resource_ids:
                metrics = graph.resources[rid].metrics
                cost = metrics.get("power_kw", 0.) * (b-a) / 3600 + metrics.get("cycle_cost", 0.)
                energy += round(max(0., cost) * 100) if isfinite(cost) else 0
    tardy = 0
    for oid, seconds in ends.items():
        order = graph.orders[oid]
        due = effective_due_seconds(order, ctx.origin, ctx.zone)
        if due is not None:
            tardy += order.tardiness_weight * max(0, max(seconds) - due)
    span = max([0, *(max(v) - ctx.earliest for v in ends.values())])
    return span, energy + transition_price(graph, plan, ctx.origin), tardy


def _projection(plan, raw):
    fields = ("stage_name", "status", "objective_value", "best_bound", "gap_pct")
    if "lexicographic_stages" in raw:
        projected = [[row[key] for key in fields] for row in raw["lexicographic_stages"]]
        expected = [[row[key] for key in fields] for row in plan.lexicographic_stages]
        if canonical_json(projected) != canonical_json(expected):
            raise StabilityViolation("Flow and candidate stage ledgers disagree")
    if "objective_bound" in raw and raw["objective_bound"] != plan.lexicographic_stages[-1]["best_bound"]:
        raise StabilityViolation("Flow efficiency bound differs from the stage ledger")


def _ledger(plan, objectives):
    rows = plan.lexicographic_stages
    if len(rows) != len(STAGES) or tuple(row["stage_name"] for row in rows) != STAGES:
        raise StabilityViolation("Expected four ordered rescheduling stages")
    stopped = False
    for i, (row, value) in enumerate(zip(rows, objectives, strict=True)):
        state = row["status"]
        number, bound, gap = (row[k] for k in ("objective_value", "best_bound", "gap_pct"))
        if state == "NOT_RUN":
            if i == 0 or (number, bound, gap) != (None, None, None):
                raise StabilityViolation("An unexecuted stage cannot report an objective or a bound")
            stopped = True
            continue
        if stopped or state not in ("OPTIMAL", "FEASIBLE"):
            raise StabilityViolation("Invalid status in an incumbent's stage ledger")
        if type(number) is not int or number != value:
            raise StabilityViolation(f"{STAGES[i]} objective is {number!r}, expected {value}")
        if type(bound) is not int or bound > value or (state == "OPTIMAL" and bound != value):
            raise StabilityViolation(f"{STAGES[i]} has an inconsistent minimization bound")
        expected = abs(value-bound) / max(1, abs(value)) * 100.
        if type(gap) not in (int, float) or not isfinite(gap) or not isclose(gap, expected, rel_tol=1e-12):
            raise StabilityViolation(f"{STAGES[i]} has an inconsistent gap")
    overall = "OPTIMAL" if all(r["status"] == "OPTIMAL" for r in rows) else "FEASIBLE"
    if plan.status != overall:
        raise StabilityViolation(f"Stage ledger requires overall status {overall}")
    gap = plan.solver_quality.get("optimality_gap_pct")
    if "optimality_gap_pct" not in plan.solver_quality or canonical_json(gap) != canonical_json(optimality_gap(rows)):
        raise StabilityViolation("Overall optimality gap differs from the first unproven stage")
    if plan.solver_quality.get("bound_source") != "solver_reported":
        raise StabilityViolation("Search bounds must be identified as solver-reported")


def check_stability(plan, graph, flow_report=None, raw=None):
    try:
        stable = plan.objective == "reschedule_stable"
        if not stable and plan.lexicographic_stages:
            raise StabilityViolation("Only reschedule_stable has a four-stage ledger")
        if not stable and plan.solver_quality:
            expected = 0.0 if plan.status == "OPTIMAL" else None
            if canonical_json(plan.solver_quality["optimality_gap_pct"]) != canonical_json(expected):
                raise StabilityViolation("Legacy optimality gap differs from solver status")
        if not stable and not plan.stability_metrics:
            return  # A legacy input or an unavailable comparison has no metric claims.
        validate_preferences(plan.perturbation_weights, plan.retention_tolerance_s)
        ctx = replay_context(plan, graph, None)
        metrics = concrete_metrics(ctx, plan, graph, plan.retention_tolerance_s)
        if (plan.has_baseline != ctx.has_baseline or metrics["frozen_violations_count"] != plan.frozen_violations_count
                or canonical_json(metrics) != canonical_json(plan.stability_metrics)):
            raise StabilityViolation("Stability metrics differ from the baseline and concrete visits")
        if not stable:
            return
        if flow_report is None or not plan.operations:
            span, cost, tardy = _job_totals(plan, graph, ctx)
        else:
            span, cost, tardy = (flow_report[key] for key in ("makespan_s", "total_cost", "total_tardiness_s"))
        if (span, cost, tardy, span+cost) != (plan.makespan_s, plan.total_cost, plan.total_tardiness_s, plan.objective_score):
            raise StabilityViolation("Completion, cost or tardiness differs from dispatch operations")
        _ledger(plan, (metrics["frozen_violations_count"], tardy, perturbation(metrics, ctx.weights), span + cost))
        if graph.planning.flow:
            _projection(plan, plan.flow_result)
            if raw is not None:
                _projection(plan, raw)
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, AttributeError) as exc:
        raise StabilityViolation(str(exc)) from exc
