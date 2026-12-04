"""Single verification contract for all scheduling strategies."""

from dataclasses import replace

import z3

from iuos.domain import VerificationCertificate, sha256_hex
from iuos.domain.canonical import _normalize
from iuos.domain.batch_contract import batch_active
from iuos.domain.hybrid_contract import hybrid_active
from iuos.domain.topology import TopologyGraph
from iuos.domain.fidelity import FidelityError, fidelity_fields, require_fidelity
from iuos.domain.plan_identity import candidate_id, plan_digest
from ._slot_audit import slot_evidence
from ._discrete_audit import discrete
from iuos.domain.warehouse_reservations import reservation_actions
from ._strategy import CoverageError, select_strategy, with_windows
from ._rebinding_audit import RebindingError, audited_graph
from ._unit_disposition import disposition_certificate
from ._freeze_audit import check_freeze, FreezeViolation
from .flow_dispatch import check_flow_clock
from ._stability_audit import check_stability, StabilityViolation
from .st_codegen import generate_structured_text


def _reservation_failure(plan, graph):
    actions = reservation_actions(graph, plan.material_lot_allocations)
    declared = {sha256_hex(action) for action in plan.pending_external_actions}
    if any(sha256_hex(action) not in declared for action in actions) or (actions and plan.dispatch_executable):
        return "Warehouse lot reservation requires a pending action and blocked dispatch"
    return ""


def _audited_stability(cert, plan, graph, report=None, raw=None):
    if cert.verified:
        try:
            check_stability(plan, graph, report, raw)
        except StabilityViolation as exc:
            return _reject(plan, graph, exc)
    return cert


def verify_flow_plan(plan, scene, graph, raw_plan, *, include_plc_codegen=False, max_spindle_temp_c=78.0,
                     legacy_projection=True, baseline_plan=None):
    try:
        if discrete(graph) or batch_active(graph) or hybrid_active(graph):
            raise ValueError("A discrete job schedule cannot be verified through the flow projection")
        if isinstance(graph, TopologyGraph):
            graph, strategy, covered = _candidate_contract(plan, graph, live=False)
            source = graph.planning.flow
            supplied = scene.to_model() if hasattr(scene, "to_model") else scene
            if (source is None or sha256_hex(supplied) != sha256_hex(source.to_model())
                    or sha256_hex(raw_plan) != sha256_hex(plan.flow_result)):
                raise ValueError("Slot verification requires the original flow scene and candidate projection")
            scene, legacy_projection = source, False
        check_flow_clock(plan, graph)
        check_freeze(z3, plan, graph, baseline_plan)
    except (ValueError, TypeError, OverflowError, AttributeError, KeyError, IndexError) as exc:
        cert = _reject(plan, graph, exc)
        return cert, dict(ok=False, violations=list(cert.violations))
    cert, report = _verify_flow_plan(plan, scene, graph, raw_plan, include_plc_codegen=include_plc_codegen,
                                     max_spindle_temp_c=max_spindle_temp_c, legacy_projection=legacy_projection)
    if isinstance(graph, TopologyGraph):
        cert = replace(cert, strategy_id=strategy.strategy_id, covered_constraints=covered, **fidelity_fields(graph),
                       snapshot_id=plan.snapshot_id, consistency=plan.consistency,
                       checked_invariants=tuple(dict.fromkeys((*cert.checked_invariants, *covered))),
                       violations=tuple(report["violations"]))
    return cert, report


def _verify_flow_plan(plan, scene, graph, raw_plan, *, include_plc_codegen, max_spindle_temp_c, legacy_projection):
    from ._flow_verify import verify_flow
    try:
        if plan.assembly_rebindings and scene is not graph.planning.flow:
            model = scene.to_model() if hasattr(scene, "to_model") else scene
            if graph.planning.flow is None or sha256_hex(model) != sha256_hex(graph.planning.flow.to_model()):
                raise RebindingError("assembly_rebinding: flow source differs from the authoritative shift")
        graph = audited_graph(z3, graph, plan, raw_plan)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        cert = _reject(plan, graph, exc)
        return cert, dict(ok=False, violations=list(cert.violations))
    if plan.assembly_rebindings:
        scene = graph.planning.flow
        raw_plan = dict(raw_plan, assembly_rebindings=())
    candidate = plan
    if (legacy_projection and not plan.strategy_id and not plan.flow_result and not plan.material_lot_allocations
            and plan.consistency is None and raw_plan.get("material_lot_allocations")):
        candidate = replace(plan, material_lot_allocations=raw_plan["material_lot_allocations"])
    try:
        cert, report = verify_flow(z3, candidate, scene, graph, raw_plan, include_plc_codegen=include_plc_codegen,
                                   max_spindle_temp_c=max_spindle_temp_c)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError) as exc:
        if not isinstance(graph, TopologyGraph) or include_plc_codegen:
            raise
        cert = _reject(plan, graph, exc)
        return cert, dict(ok=False, violations=list(cert.violations))
    reason = ""
    if cert.verified:
        reason = _reservation_failure(candidate, graph)
        if candidate is not plan and reservation_actions(graph, candidate.material_lot_allocations):
            reason = "Legacy candidate cannot bind a required warehouse lot reservation"
    if reason:
        cert = _reject(plan, graph, reason)
    cert = _audited_stability(cert, plan, graph, report, raw_plan)
    if not cert.verified and report["ok"]:
        report.update(ok=False, violations=list(cert.violations))
    return replace(cert, plan_digest=plan_digest(plan)), report


def _reject(plan, graph, reason, status="SAT"):
    metadata = fidelity_fields(graph)
    failure = {"invariant": "planning_contract", "reason": str(reason)}
    if isinstance(reason, CoverageError):
        metadata["unsupported_constraints"] = reason.unsupported
        failure.update(invariant="constraint_coverage", unsupported=reason.unsupported)
    elif isinstance(reason, RebindingError):
        failure.update(invariant="assembly_rebinding")
    elif isinstance(reason, FreezeViolation):
        failure.update(invariant="freeze_window")
    elif isinstance(reason, StabilityViolation):
        failure.update(invariant="schedule_stability")
    elif isinstance(reason, FidelityError):
        failure.update(invariant="input_fidelity", missing_constraints=reason.missing_constraints,
                       source_constraints_digest=reason.source_constraints_digest,
                       normalized_constraints_digest=reason.normalized_constraints_digest)
    digest = plan_digest(plan)
    return VerificationCertificate("cert-" + digest, plan.plan_id, digest, digest, verified=False,
                                   snapshot_id=plan.snapshot_id, consistency=plan.consistency,
                                   smt_status=status, strategy_id=plan.strategy_id, violations=(failure,),
                                   counterexample={**failure, "violations": [failure]}, **metadata)


def check_source_cut(plan, graph, *, live=False):
    if plan.plant_namespace != graph.plant_namespace or plan.consistency != graph.consistency:
        raise ValueError("Snapshot source differs from the candidate plan")
    if plan.consistency is None:
        return  # Native ports retain the independent optimistic checks and live verification.
    if plan.consistency != "revision_checked":
        raise ValueError("Unverified snapshot cannot authorize dispatch")
    if not plan.snapshot_id or (not live and plan.snapshot_id != graph.snapshot_id):
        raise ValueError("Certificate verification requires the original snapshot_id")
    if not graph.version_tokens or plan.version_tokens != graph.version_tokens:
        raise ValueError("Standard snapshot revision vector changed since planning")


def _candidate_contract(plan, graph, *, live):
    from ._prereq_projection import audit_claims
    audit_claims(graph, plan)
    require_fidelity(graph)
    graph = with_windows(graph, plan.ad_hoc_unavailable_windows)
    strategy, covered = select_strategy(graph, plan.strategy_id or None, plan.allow_tardiness, verify=True)
    require_fidelity(plan)
    if plan.unsupported_constraints:
        raise CoverageError(strategy.strategy_id, plan.unsupported_constraints)
    if plan.constraint_coverage_version != graph.constraint_coverage_version:
        raise CoverageError(strategy.strategy_id, {"constraint_coverage_version": [plan.constraint_coverage_version]})
    if isinstance(graph, TopologyGraph):
        if plan.plan_id != candidate_id(plan):
            raise ValueError("Topology candidate changed under its retained plan_id")
        if not batch_active(graph) and not hybrid_active(graph):
            slot_evidence(graph, plan)
        if plan.dispatch_executable is not False:
            raise ValueError("Topology schedules cannot authorize physical dispatch")
        if strategy.strategy_id != plan.strategy_id or tuple(plan.covered_constraints) != covered:
            raise ValueError("Declared constraint coverage differs from the topology graph")
    if discrete(graph):
        if (plan.dispatch_executable is not False or plan.plan_id != candidate_id(plan)
                or strategy.strategy_id != plan.strategy_id or tuple(plan.covered_constraints) != covered
                or plan.order_ids != tuple(sorted(graph.orders)) or plan.flow_result or plan.assembly_rebindings
                or plan.wall_clock_bound is not graph.planning.wall_clock_bound):
            raise ValueError("Discrete candidate identity, execution mode, scope or coverage changed")
    if plan.source_constraints_digest != graph.source_constraints_digest:
        raise FidelityError("Candidate constraint digest differs from the graph",
                            source_constraints_digest=graph.source_constraints_digest,
                            normalized_constraints_digest=plan.normalized_constraints_digest)
    check_source_cut(plan, graph, live=live)
    return graph, strategy, covered


def _verify_batch_plan(plan, graph, limit, plc):
    from ._batch_verify import verify_batch
    from ._hybrid_verify import verify_hybrid
    audit = verify_hybrid if hybrid_active(graph) else verify_batch
    if plc:
        return _reject(plan, graph, "Whole-batch schedules cannot authorize PLC control")
    try:
        return _audited_stability(audit(z3, graph, plan, limit), plan, graph)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError, z3.Z3Exception) as exc:
        return _reject(plan, graph, exc)


def verify_plan(plan, graph, *, max_spindle_temp_c=78.0, include_plc_codegen=False, live_recheck=False,
                baseline_plan=None, machine_profile=None):
    try:
        graph, strategy, covered = _candidate_contract(plan, graph, live=live_recheck)
        if graph.planning.flow:
            check_flow_clock(plan, graph, live=live_recheck)
        check_freeze(z3, plan, graph, baseline_plan)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
        return _reject(plan, graph, exc)
    disposition = disposition_certificate(z3, graph, plan, covered, include_plc=include_plc_codegen)
    if disposition is not None:
        disposition = _audited_stability(disposition, plan, graph)
        return (replace(disposition, checked_invariants=(*disposition.checked_invariants, "freeze_window"))
                if plan.freeze_horizon_s else disposition)
    report = {}
    invalid_status = plan.status not in ("FEASIBLE", "OPTIMAL")
    if invalid_status and (not plan.feasible or not plan.operations):
        status = plan.status if plan.status in ("UNKNOWN", "INFEASIBLE", "NOT_RUN", "MODEL_INVALID") else "MODEL_INVALID"
        return _reject(plan, graph, f"Candidate solver status {plan.status} cannot certify a schedule", status)
    if not plan.feasible or not plan.operations:
        return _reject(plan, graph, "No feasible operations", "NOT_RUN")
    if batch_active(graph) or hybrid_active(graph):
        cert = _verify_batch_plan(plan, graph, max_spindle_temp_c, include_plc_codegen)
    elif graph.planning.flow:
        cert, report = _verify_flow_plan(plan, graph.planning.flow, graph, _normalize(plan.flow_result),
                                        include_plc_codegen=include_plc_codegen, max_spindle_temp_c=max_spindle_temp_c,
                                        legacy_projection=False)
    else:
        from ._job_verify import verify_job
        try:
            prospective = audited_graph(z3, graph, plan)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            return _reject(plan, graph, exc)
        cert = verify_job(z3, plan, prospective, max_spindle_temp_c=max_spindle_temp_c,
                          include_plc_codegen=include_plc_codegen, generate=generate_structured_text, machine_profile=machine_profile)
        cert = _audited_stability(cert, plan, graph)
    if cert.verified and invalid_status:
        return _reject(plan, graph, f"Candidate operations contradict solver status {plan.status}")
    if cert.verified and not graph.planning.flow and (reason := _reservation_failure(plan, graph)):
        return _reject(plan, graph, reason)
    if cert.verified and (plan.strategy_id or plan.shift_started_at) and (
            strategy.strategy_id != plan.strategy_id or tuple(plan.covered_constraints) != covered):
        return _reject(plan, graph, "Declared constraint coverage differs from graph")
    error = cert.counterexample or {}
    violations = error.get("violations") or report.get("violations") or ([error] if error else [])
    keys = graph.version_tokens.keys() | plan.version_tokens.keys()
    changed = sorted(key for key in keys if (key == "planning:spec" or key.startswith("inventory:"))
                     and graph.version_tokens.get(key) != plan.version_tokens.get(key))
    if changed:
        revision = {"invariant": "source_revision", "changed": changed, "reason": "源数据已变化，请刷新快照并重新排程。"}
        violations = (revision, *violations)
        cert = replace(cert, verified=False, smt_status="SAT",
                       counterexample={**revision, "violations": violations})
    checks = (*cert.checked_invariants, *covered, *(("freeze_window",) if plan.freeze_horizon_s else ()))
    if plan.objective == "reschedule_stable" and cert.verified:
        checks += ("stability_metrics", "lexicographic_objectives", "solver_bound_consistency")
    return replace(cert, strategy_id=strategy.strategy_id, covered_constraints=covered, **fidelity_fields(graph),
                   snapshot_id=plan.snapshot_id, consistency=plan.consistency,
                   checked_invariants=tuple(dict.fromkeys(checks)),
                   violations=tuple(violations), materials=report.get("materials") or cert.materials, as_of=plan.as_of)
