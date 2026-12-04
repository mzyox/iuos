"""Search exclusive component assignments and solve each surviving physical schedule."""

from collections import defaultdict
from dataclasses import replace
from time import monotonic

from iuos.domain import sha256_hex
from iuos.domain.assembly import binding_failures, missing_assembly_orders
from iuos.domain.assembly_rebinding import proposed_graph
from iuos.domain.solver_status import sufficient_conflict
from ._stable_branches import BranchBounds


def _assignments(cp_model, gaps):
    model = cp_model.CpModel()
    slots, by_unit = [], defaultdict(list)
    for kit, slot, needed, pool in gaps:
        variables = {}
        for uid in pool:
            var = model.new_bool_var(f"{kit['parent_unit_id']}/{slot['slot_id']}/{uid}")
            variables[uid] = var
            by_unit[uid].append(var)
        model.add(sum(variables.values()) == needed)
        slots.append((kit, slot, variables))
    for variables in by_unit.values():
        model.add_at_most_one(variables)
    return model, slots


def _proposals(graph, slots, solver, model):
    normal = {u["unit_id"] for u in graph.units if u["status"] == "normal"}
    proposals, selected = [], []
    for kit, slot, variables in slots:
        old = tuple(slot["bound_unit_ids"])
        new = [uid for uid in old if uid in normal]
        for uid, var in variables.items():
            if solver.value(var):
                selected.append(var)
                new.append(uid)
        proposals.append(dict(parent_unit_id=kit["parent_unit_id"], operation_id=kit["operation_id"], slot_id=slot["slot_id"],
                              previous_bound_unit_ids=old, proposed_bound_unit_ids=new))
    model.add_bool_or([var.Not() for var in selected])
    return tuple(proposals)


def _rank(plan):
    if plan.objective == "reschedule_stable":
        return tuple(plan.solver_quality["incumbent_objectives"])
    return plan.frozen_violations_count, plan.total_tardiness_s, plan.objective_score, plan.makespan_s


def _result(plan, changes, start, status):
    raw = plan.flow_result
    if raw:
        raw = dict(raw, status=status, assembly_rebindings=changes)
    actions = tuple(dict(kind="assembly_rebinding", **row) for row in changes)
    return replace(plan, solver_seconds=monotonic()-start, status=status, flow_result=raw, assembly_rebindings=changes,
                   dispatch_executable=False, pending_external_actions=actions)


def choose_bindings(cp_model, graph, gaps, base, solve, started, deadline, feasibility_only):
    model, slots = _assignments(cp_model, gaps)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    best, selected, complete, exhausted = None, (), True, False
    freeze_proven = True
    bounds = BranchBounds()
    reasons, attempts = {}, 0
    while (remaining := deadline - monotonic()) > 0:
        solver.parameters.max_time_in_seconds = remaining
        state = solver.solve(model)
        if state not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            exhausted = state == cp_model.INFEASIBLE
            break
        changes = _proposals(graph, slots, solver, model)
        candidate = proposed_graph(graph, changes)
        attempts += 1
        if missing := missing_assembly_orders(candidate, set(base.order_ids)):
            reasons.update({oid: dict(constraint="assembly_rebinding", object_id=oid, reason="linked order outside scope") for oid in missing})
            continue
        if invalid := binding_failures(candidate, base.order_ids):
            reasons.update((sha256_hex(row), row) for row in invalid)
            continue
        result = solve(candidate)
        bounds.record(result.status, result.lexicographic_stages)
        if result.feasible and (best is None or _rank(result) < _rank(best)):
            best, selected = result, changes
            if feasibility_only and not best.lexicographic_stages and not best.frozen_violations_count:
                break
        if result.status == "INFEASIBLE":
            reasons.update((sha256_hex(row), row) for row in result.infeasibility_explanation["conflict_set"])
        elif result.status != "OPTIMAL":
            complete = False
            freeze_proven &= result.feasible
    if best is not None and best.lexicographic_stages:
        best = bounds.candidate(best, exhausted)
        return _result(best, selected, started, best.status)
    if best is not None and (not best.frozen_violations_count or (freeze_proven and exhausted)):
        return _result(best, selected, started, "OPTIMAL" if complete and exhausted else "FEASIBLE")
    if complete and exhausted:
        evidence = dict(constraint="assembly_rebinding", object_id=base.plant_namespace,
                        reason="no feasible exclusive assignment", assignments_considered=attempts)
        return replace(base, status="INFEASIBLE", solver_seconds=monotonic()-started,
                       infeasibility_explanation=sufficient_conflict([*reasons.values(), evidence], "exclusive_binding_schedules"))
    return replace(base, status="UNKNOWN", solver_seconds=monotonic()-started)
