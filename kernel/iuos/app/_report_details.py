"""Allowlisted operator evidence. Never retain the input policy, wire, credentials or raw solver traces."""
from iuos.domain.strategy_coverage import coverage_for


def _pick(row, names):
    return {k: row[k] for k in names.split() if k in row}


def _coverage(version, strategy):
    try:
        return coverage_for(version, strategy)
    except ValueError:
        return {}


def _shortage(row):
    info = _pick(row, "item orders required_qty available_qty shortage_qty latest_consume_s")
    if row.get("next_supply"):
        info["next_supply"] = _pick(row["next_supply"], "id available_s available_at quantity")
    return info


def planning(plan):
    info = plan.infeasibility_explanation
    conflicts = info.get("sufficient_conflict_set", info.get("conflict_set", ()))
    batches = plan.flow_result.get("batches", ())
    phases = ("batch_id segment_id recipe_family resource_id handling_resource_id stock_uom "
              "load_start_s load_end_s start_s end_s unload_start_s release_s")
    return dict(status=plan.status, strategy_id=plan.strategy_id, feasible=plan.feasible,
                solver_seconds=plan.solver_seconds, makespan_s=plan.makespan_s if plan.feasible else None,
                pending_action_count=len(plan.pending_external_actions), assembly_changes=len(plan.assembly_rebindings),
                material_claim_count=len(plan.material_lot_allocations), baseline_plan_id=plan.baseline_plan_id,
                candidate_dispatch_executable=bool(plan.feasible and plan.dispatch_executable),
                proof_level=info.get("proof_level"), method=info.get("method"),
                conflict_count=len(conflicts), conflicts=[_pick(x, "constraint object_id order_id resource_id")
                                                         for x in conflicts[:32]],
                shortage_count=len(plan.material_shortages), shortages=[_shortage(x) for x in plan.material_shortages[:32]],
                stability_metrics=plan.stability_metrics, has_baseline=plan.has_baseline,
                lexicographic_stages=plan.lexicographic_stages,
                comparison_unavailable=plan.solver_quality.get("comparison_unavailable"),
                pending_kinds=sorted({row["kind"] for row in plan.pending_external_actions if "kind" in row}),
                batch_count=len(batches), production_batches=[
                    dict(_pick(b, phases), member_instance_ids=b["member_instance_ids"][:128],
                         member_count=len(b["member_instance_ids"])) for b in batches[:64]],
                coverage_version=plan.constraint_coverage_version,
                coverage=_coverage(plan.constraint_coverage_version, plan.strategy_id))


def prescription(result):
    rows = []
    for item in result["prescriptions"]:
        row = _pick(item, "rank rank_proven proof_level weighted_delta changed_instances")
        row["certificate"] = _pick(item["certificate"], "cert_id verified smt_status plan_id snapshot_id")
        row["actions"] = [_pick(a, "kind object_id delta_s proposed_s min_delta_s max_delta_s step_s unit")
                          for a in item["actions"]]
        rows.append(row)
    keys = "status proof_level domain_size evaluated top_k top_k_proven max_trials wall_budget_exhausted"
    return dict(_pick(result, keys), original_status=result["original"]["status"], prescriptions=rows)


def robustness(result):
    keys = "status solver_status completed_pairs requested_pairs sampling_version baseline_cert scenario_cert"
    row = _pick(result, keys)
    for arm in ("original", "hardened", "delta"):
        if result.get(arm):
            row[arm] = _pick(result[arm], "on_time blocked violations makespan_s blocked_s censored_samples unfinished_orders")
    return row
