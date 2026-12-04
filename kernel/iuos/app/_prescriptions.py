"""Read-only, bounded recommendations under trusted business authorizations."""

from copy import deepcopy
from json import loads
from math import isfinite
from time import perf_counter

from iuos.adapters.southbound_client import validate_wire
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import canonical_json, sha256_hex
from iuos.domain.plan_identity import candidate_id, plan_digest
from iuos.engine.solver import plan_schedule
from ._prescription_audit import audit, conclusions
from ._prescription_policy import authorized, domain_size, ordered_changes, scenario
from ._scenarios import solve_copy


def _validate(top_k, max_trials, seconds, soft):
    if (type(top_k) is not int or not 1 <= top_k <= 100 or type(max_trials) is not int
            or not 0 <= max_trials <= 4096 or type(soft) is not bool or type(seconds) not in (int, float)
            or not isfinite(seconds) or seconds <= 0):
        raise ValueError("Invalid prescription count, trial budget, deadline or lateness policy")


def _bound(plan, wire, soft):
    return (plan.plan_id == candidate_id(plan) and plan.allow_tardiness is soft
            and plan.version_tokens == wire["revisions"] and plan.snapshot_id == wire["snapshot_id"]
            and plan.plant_namespace == wire["plant_namespace"] and plan.as_of == wire["as_of"]
            and plan.order_ids == tuple(sorted(o["order_id"] for o in wire["orders"])))


def _original(wire, deadline, soft, limits):
    unknown = dict(status="NOT_RUN", sufficient_conflict_set=[], proof_level="none")
    if perf_counter() >= deadline:
        return unknown
    graph = graph_from_cut(wire, limits["temperature_limit"], limits["stale_seconds"])
    left = deadline - perf_counter()
    if left <= 0:
        return unknown
    plan = plan_schedule(graph, as_of=wire["as_of"], allow_tardiness=soft, max_solve_seconds=left)
    if perf_counter() >= deadline:
        return dict(unknown, status="UNKNOWN", diagnosis="BUDGET_EXPIRED")
    if plan.status == "INFEASIBLE" and (plan.feasible or not _bound(plan, wire, soft)):
        return dict(unknown, status="UNKNOWN", diagnosis="UNBOUND_EVIDENCE")
    evidence = loads(canonical_json(plan.infeasibility_explanation))
    if plan.status == "INFEASIBLE" and evidence.get("proof_level") != "sufficient":
        return dict(unknown, status="UNKNOWN", diagnosis="INSUFFICIENT_PROOF")
    return dict(status=plan.status, plan_id=plan.plan_id, snapshot_id=plan.snapshot_id,
                sufficient_conflict_set=evidence.get("sufficient_conflict_set", []),
                proof_level=evidence.get("proof_level", "none"), method=evidence.get("method"),
                rejected_candidate_count=len(plan.rejected_candidates))


def _verified(plan, cert, derived):
    return (plan.feasible and plan.status in ("FEASIBLE", "OPTIMAL")
            and cert is not None and cert.verified and cert.smt_status == "UNSAT" and cert.plan_id == plan.plan_id
            and cert.snapshot_id == plan.snapshot_id == derived["snapshot_id"] and cert.plan_digest == plan_digest(plan))


def _summary(plan):
    fields = ("order_id", "operation_instance_id", "start_s", "end_s", "resource_ids", "slot_id", "batch_id", "segment_id")
    visits = [{k: getattr(op, k) for k in fields if hasattr(op, k)} for op in plan.operations[:32]]
    return dict(plan_id=plan.plan_id, snapshot_id=plan.snapshot_id, strategy_id=plan.strategy_id, status=plan.status,
                objective=plan.objective, objective_score=plan.objective_score, makespan_s=plan.makespan_s,
                dispatch_executable=False, operation_count=len(plan.operations), operations_preview=visits)


def _trial(wire, rules, changes, policy_id, cost, deadline, soft, limits):
    derived, lineage, actions, diff = scenario(wire, rules, changes, policy_id)
    row = dict(changes=changes, weighted_delta=cost, scenario_id=lineage["scenario_id"], outcome="NOT_RUN")
    left = deadline - perf_counter()
    if left <= 0:
        return row, None
    plan, cert = solve_copy(derived, seconds=left, allow_tardiness=soft, **limits)
    row.update(solver_status=plan.status, plan_id=plan.plan_id)
    if perf_counter() >= deadline:
        row.update(outcome="BUDGET_EXPIRED")
        return row, None
    if plan.dispatch_executable is not False or not _bound(plan, derived, soft):
        row.update(outcome="UNBOUND_EVIDENCE")
        return row, None
    if plan.status == "INFEASIBLE" and not plan.feasible:
        info = plan.infeasibility_explanation
        outcome = "INFEASIBLE" if info.get("proof_level") == "sufficient" else "INSUFFICIENT_PROOF"
        row.update(outcome=outcome, proof_level=info.get("proof_level"), method=info.get("method"),
                   conflict_count=len(info.get("sufficient_conflict_set", ())))
        return row, None
    if not _verified(plan, cert, derived):
        row.update(outcome="UNVERIFIED" if plan.feasible else plan.status)
        return row, None
    row.update(outcome="VERIFIED", cert_id=cert.cert_id)
    proof = {k: getattr(cert, k) for k in ("cert_id", "plan_id", "snapshot_id", "verified", "smt_status", "verified_at")}
    candidate = dict(actions=actions, changed_instances=len(changes), weighted_delta=cost, lineage=lineage,
                     diff=diff, plan=_summary(plan), certificate=proof,
                     dispatch_executable=False)
    return row, candidate


def _search(source, rules, policy_id, deadline, soft, k, budget, limits):
    trials, valid, resolved = [], [], True
    for cost, changes in ordered_changes(rules):
        if len(trials) >= budget or len(valid) >= k or perf_counter() >= deadline:
            break
        row, candidate = _trial(source, rules, changes, policy_id, cost, deadline, soft, limits)
        trials.append(row)
        if candidate:
            candidate.update(rank_proven=resolved, rank=len(valid)+1 if resolved else None,
                             proof_level="PROVEN_TOP_K" if resolved else "VERIFIED_FEASIBLE")
            valid.append(candidate)
        elif row["outcome"] != "INFEASIBLE":
            resolved = False
    return trials, valid


def prescribe(wire, policy, *, top_k=3, max_trials=128, seconds=5, allow_tardiness=False,
              temperature_limit=78, stale_seconds=10):
    """Reprove the source claim and rank distinct actions, never schedules.

    The host supplies an approved registry on this exact cut. It must not pass
    arbitrary user-submitted policy documents as trusted authorizations.
    """
    _validate(top_k, max_trials, seconds, allow_tardiness)
    deadline = perf_counter() + seconds
    source, policy = deepcopy(wire), deepcopy(policy)
    validate_wire(source["protocol_version"], "snapshot", source)
    if source.get("schedules"):
        raise ValueError("Existing APS allocations require explicit baseline and freeze-window evidence")
    rules = authorized(source, policy, allow_tardiness)
    policy_id = sha256_hex(policy)
    size = domain_size(rules)
    limits = dict(temperature_limit=temperature_limit, stale_seconds=stale_seconds)
    original = _original(source, deadline, allow_tardiness, limits)
    trials, valid = [], []
    if original["status"] == "INFEASIBLE" and perf_counter() < deadline:
        trials, valid = _search(source, rules, policy_id, deadline, allow_tardiness, top_k, max_trials, limits)
    proof = audit(rules, size, trials)
    status, top_k_proven = conclusions(original["status"], size, trials, valid, top_k)
    return dict(status=status, proof_level=status, original=original, policy_id=policy_id,
                source_binding=policy["source_binding"], authorized_domain=rules, allow_tardiness=allow_tardiness,
                domain_size=size, evaluated=len(trials), top_k=top_k, top_k_proven=top_k_proven,
                wall_budget_exhausted=perf_counter() >= deadline, max_trials=max_trials,
                trials=trials, prescriptions=valid, proof=proof, dispatch_executable=False)
