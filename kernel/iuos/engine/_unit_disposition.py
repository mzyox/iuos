"""Order-level disposition proofs and checks for candidates with no dispatchable work."""
from iuos.domain import CandidatePlan, VerificationCertificate
from iuos.domain.plan_identity import plan_digest
from iuos.domain.fidelity import fidelity_fields
from iuos.domain.rework import REPAIR_STATES
from iuos.domain.solver_status import sufficient_conflict
from iuos.domain.unit_isolation import all_deferred, held_slots, isolation_rows, scrap_shortfalls


def fixed_overloads(graph):
    flow = graph.planning.flow
    buffers = flow.inter_stage_buffers if flow else {b.buffer_id: b for b in graph.planning.inter_stage_buffers}
    if flow and getattr(graph, "topology", None) and graph.topology.slots:
        from iuos.domain.slot_flow import slot_model
        locations = slot_model(graph).get("station_slots", {})
        for ids in held_slots(graph, "station").values():
            by_slot = {}
            for uid in ids:
                if uid in locations:
                    by_slot.setdefault(locations[uid], []).append(uid)
            for sid, owners in by_slot.items():
                if len(owners) > 1:
                    yield dict(constraint="held_slot_capacity", object_id=sid, units=owners, capacity=1)
    for kind, resources in (("station", graph.resources), ("buffer", buffers)):
        for ref, units in held_slots(graph, kind).items():
            if ref in resources and len(units) > resources[ref].capacity:
                yield dict(constraint=f"held_{kind}_capacity", object_id=ref, units=units, capacity=resources[ref].capacity)


def terminal_plan(graph, orders, objective, flow, horizon_s, horizon_min, as_of, allow_tardiness):
    ids = tuple(sorted(graph.orders if orders is None else orders))
    if not ids or not set(ids) <= graph.orders.keys() or flow and set(ids) != graph.orders.keys():
        return None
    rows = (*scrap_shortfalls(graph, ids), *fixed_overloads(graph))
    if not rows and not all_deferred(graph, ids):
        return None
    failure = sufficient_conflict(rows, "physical_unit_count") if rows else {}
    horizon = horizon_s or ((horizon_min * 60) if horizon_min else graph.planning.horizon_s)
    return CandidatePlan("", graph.plant_namespace, (), graph.version_tokens, objective, order_ids=ids,
                         status="INFEASIBLE" if rows else "OPTIMAL", feasible=not rows, dispatch_executable=False,
                         infeasibility_explanation=failure, created_at=graph.synced_at, as_of=as_of,
                         horizon_s=horizon, plant_timezone=graph.planning.plant_timezone,
                         wall_clock_bound=graph.planning.wall_clock_bound or not graph.planning.shift_started_at,
                         shift_started_at=graph.planning.shift_started_at, allow_tardiness=allow_tardiness)


def prohibited_assignments(graph, plan):
    inactive = {r["unit_id"]: r for r in isolation_rows(graph) if r["status"] in ("hold", "scrapped")}
    if not inactive:
        return ()
    # Physical identity of legacy flow operations is stage/unit. The original MES record is evidence.
    actual = {(r.order_id, r.operation_instance_id) for r in graph.executions.values()
              if r.assignment_locked() and r.actual_starts_at}
    result = []
    for op in plan.operations:
        uid = op.unit_id or (op.operation_id.partition("/")[2] if graph.planning.flow else "")
        if uid in inactive and (op.order_id, op.operation_instance_id) not in actual:
            result.append(dict(constraint="unit_hold_scrapped", object_id=uid, status=inactive[uid]["status"],
                               operation_instance_id=op.operation_instance_id))
    return tuple(result)


def _evidence_checks(z3, graph, plan, ids):
    physical = isolation_rows(graph)
    scrap_orders = {r["order_id"] for r in physical if r["status"] == "scrapped" and r["unit_kind"] == "primary"}
    for oid in scrap_orders.intersection(ids, graph.orders):
        primary = {r["unit_id"]: r["status"] for r in physical if r["order_id"] == oid and r["unit_kind"] == "primary"}
        required = graph.orders[oid].quantity
        count = z3.Sum([z3.If(s in ("normal", *REPAIR_STATES), 1, 0) for s in primary.values()])
        yield count >= required, dict(constraint="order_shortfall", order_id=oid, required=required,
                                      normal=sum(s == "normal" for s in primary.values()),
                                      scrapped_units=sorted(u for u, s in primary.items() if s == "scrapped"))
    for row in fixed_overloads(graph):
        yield z3.IntVal(len(row["units"])) <= row["capacity"], row
    for row in prohibited_assignments(graph, plan):
        yield z3.BoolVal(False), row


def disposition_certificate(z3, graph, plan, covered, *, include_plc=False):
    ids = plan.order_ids or tuple(sorted(graph.orders))
    checks = list(_evidence_checks(z3, graph, plan, ids))
    deferred = all_deferred(graph, ids)
    if not checks and not deferred:
        return None
    if deferred and (plan.dispatch_executable or plan.operations or include_plc or plan.makespan_s or plan.makespan_min or
                     plan.tardiness_s or plan.total_tardiness_s or plan.total_cost or plan.objective_score or
                     graph.planning.flow and set(ids) != graph.orders.keys() or plan.version_tokens != graph.version_tokens or
                     plan.flow_result or plan.material_lot_allocations or plan.assembly_rebindings or plan.pending_external_actions
                     or plan.status not in ("OPTIMAL", "FEASIBLE")
                     or not plan.feasible or tuple(plan.covered_constraints) != covered):
        checks.append((z3.BoolVal(False), dict(constraint="unit_hold_scrapped", reason="A fully held scope has no executable work")))
    prover = z3.Solver()
    prover.add(z3.Or(*(z3.Not(condition) for condition, _ in checks)))
    status = prover.check()
    if status == z3.unsat and not deferred:
        return None  # Normal work must still pass the full strategy-specific verifier.
    digest = plan_digest(plan)
    violations = tuple(dict(row, invariant=row["constraint"]) for cond, row in checks
                       if status == z3.sat and z3.is_false(prover.model().eval(cond)))
    return VerificationCertificate("cert-" + digest, plan.plan_id, digest, digest, verified=status == z3.unsat,
                                   snapshot_id=plan.snapshot_id, consistency=plan.consistency,
                                   smt_status=str(status).upper(), strategy_id=plan.strategy_id,
                                   checked_invariants=("unit_hold_scrapped",), covered_constraints=covered,
                                   violations=violations, counterexample={"violations": violations} if violations else None,
                                   **fidelity_fields(graph))
