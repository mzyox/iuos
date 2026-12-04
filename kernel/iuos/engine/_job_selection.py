"""Evaluate materially distinct normal-unit choices for orders with surplus replacements."""
from collections import defaultdict
from dataclasses import replace
from itertools import combinations
from time import monotonic

from iuos.domain.instances import instance_key
from iuos.domain.solver_status import sufficient_conflict
from ._job_isolation import job_graph, split_order
from ._stable_branches import BranchBounds


def proposed_units(graph, plan):
    locked = {instance_key(r) for r in graph.executions.values() if r.assignment_locked()}
    groups = defaultdict(set)
    for op in plan.operations:
        if instance_key(op) not in locked and op.unit_id:
            groups[op.order_id].add(op.unit_id)
    return groups


def _choices(units, quantity, distinguished):
    fixed = sorted(uid for uid in units if uid in distinguished)
    interchangeable = sorted(uid for uid in units if uid not in distinguished)
    for n in range(min(quantity, len(fixed)), max(0, quantity-len(interchangeable))-1, -1):
        for selected in combinations(fixed, n):
            yield (*selected, *interchangeable[:quantity-n])


def _variants(graph, scope, anchors=None):
    anchored_units = defaultdict(set)
    for (oid, _), anchor in (anchors or {}).items():
        anchored_units[oid].add(anchor.unit_id)
    alternatives = []
    for oid in scope:
        if not split_order(graph, oid) or oid not in graph.orders:
            continue
        normal = {u["unit_id"]: u for u in graph.units if u["order_id"] == oid and u["status"] == "normal"
                  and u.get("unit_kind", "primary") == "primary"}
        quantity = graph.orders[oid].quantity
        if len(normal) <= quantity:
            continue
        observed = {r.unit_id for r in (*graph.executions.values(), *graph.schedules.values()) if r.order_id == oid}
        # Early schedules can omit a unit ID. In that case evaluate every physical candidate.
        observed.update(normal if "" in anchored_units[oid] else anchored_units[oid])
        observed.update(uid for uid, u in normal.items() if u.get("current_position"))
        options = {d.option_code for d in graph.planning.time_phased_materials.requirements if d.order_id == oid and d.option_code}
        observed.update(uid for uid, u in normal.items() if options.intersection(u.get("options", ())))
        alternatives.append((oid, normal.keys(), quantity, observed))

    def visit(index, choices):
        if index == len(alternatives):
            yield dict(choices)
            return
        oid, normal, quantity, observed = alternatives[index]
        for ids in _choices(normal, quantity, observed):
            choices[oid] = ids
            yield from visit(index + 1, choices)
    return visit(0, {})


def _score(plan):
    if plan.objective == "reschedule_stable":
        return tuple(plan.solver_quality["incumbent_objectives"])
    return plan.frozen_violations_count, plan.total_tardiness_s, plan.objective_score, plan.makespan_s


def select_jobs(solve, cp_model, graph, order_ids, args, options):
    order_ids = tuple(order_ids) if order_ids is not None else tuple(graph.orders)
    limit = options.get("max_solve_seconds", 10)
    deadline = monotonic() + limit
    best = previous = None
    bounds, exhausted = BranchBounds(), True
    complete, freeze_proven, failures, attempts = True, True, [], 0
    anchors = options["stability"].baseline if options.get("stability") else options.get("anchors")
    for choice in _variants(graph, order_ids, anchors):
        remaining = limit if not attempts else deadline - monotonic()
        if remaining <= 0 and attempts:
            exhausted = complete = freeze_proven = False
            break
        current = job_graph(graph, choice)
        previous = solve(cp_model, current, order_ids, *args, **{**options, "max_solve_seconds": remaining})
        bounds.record(previous.status, previous.lexicographic_stages)
        attempts += 1
        if previous.feasible and (best is None or _score(previous) < _score(best)):
            best = previous
            if options.get("feasibility_only") and not best.lexicographic_stages and not best.frozen_violations_count:
                return best
        if previous.status == "INFEASIBLE":
            for row in previous.infeasibility_explanation["conflict_set"]:
                failures.append(dict(row, selected_units=choice))
        elif previous.status != "OPTIMAL":
            complete = False
            freeze_proven &= previous.feasible
    if best:
        if best.lexicographic_stages:
            return bounds.candidate(best, exhausted)
        if best.frozen_violations_count and not freeze_proven:
            return replace(best, status="UNKNOWN", feasible=False, operations=(), material_lot_allocations=(),
                           frozen_violations_count=0, frozen_violation_details=(), objective_score=0,
                           makespan_s=0, makespan_min=0, tardiness_s={}, total_tardiness_s=0)
        return best if complete else replace(best, status="FEASIBLE")
    if attempts == 1 and (complete or previous.status != "INFEASIBLE"):
        return previous
    if not complete:
        return replace(previous, status="UNKNOWN", lexicographic_stages=(), infeasibility_explanation={}, material_shortages=())
    return replace(previous, material_shortages=(), infeasibility_explanation=sufficient_conflict(failures, "unit_selection_enumeration"))
