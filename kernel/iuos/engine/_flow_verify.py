"""Independently refute violations of the stage-flow schedule and its dispatch projection."""

from collections import defaultdict
from typing import NamedTuple

from iuos.domain import VerificationCertificate, sha256_hex
from iuos.domain.assembly import assembly_mode
from iuos.domain.flow_instances import flow_key
from iuos.domain.flow_requirements import visit_requirements, model_for_graph
from iuos.domain.instances import instance_key
from iuos.domain.plan_identity import plan_digest
from iuos.domain.telemetry import exceeds_temperature, latest_telemetry, telemetry_rejection

from ._flow_rules import verify_flow_rules
from ._slot_audit import slot_checks
from ._flow_opening import audited_opening_bound, opening_scene
from ._shift_quota import quota_checks
from ._flow_isolation import Isolation
from ._flow_isolation_verify import smt_isolation
from ._lot_audit import lot_checks, witness_signature
from ._lot_expectations import flow_evidence
from ._marriage_audit import audit_routes, candidate_checks
from ._schedule_time import interval_window
from .flow_dispatch import conflicting_executions, existing_line_windows, matches_projection, shift_anchor, shift_second


class _Check(NamedTuple):
    valid: object
    details: dict


def _check(invariant, valid, **details):
    return _Check(valid, dict(invariant=invariant, **details))


def _resource_checks(graph, line, rule, latest, limit, *, completed):
    resource = graph.resources.get(line)
    roles = set(rule.get("required_roles", ()))
    yield _check("resource_qualified", resource is not None and len(roles) <= 1 and
                 all(resource.matches_role(r) for r in roles) and resource.capabilities.issuperset(rule.get("required_capabilities", ())),
                 line=line, required_roles=sorted(roles), required_capabilities=rule.get("required_capabilities", ()))
    if resource is None:
        return
    sample = latest.get(line)
    issue = telemetry_rejection(resource, sample, as_of=graph.synced_at)
    temperatures = [resource.metrics.get("spindle_temp_c")]
    if sample is not None:
        temperatures.append(sample.measurements.get("spindle_temp_c"))
    yield _check("resource_available", (resource.is_available() or completed) and not issue and
                 not any(exceeds_temperature(v, limit) for v in temperatures),
                 line=line, telemetry_error=issue, temperature_limit=limit)


def _transfer_checks(z3, scene, steps):
    lags = {(b["upstream"], b["downstream"]): b["min_lag_s"] for b in scene["buffers"].values()}
    for unit in scene["units"]:
        route = unit["route"]
        for name, zone in scene["buffers"].items():
            if route[0] == zone["downstream"]:
                rules = visit_requirements(unit, route[0])
                bound = audited_opening_bound(zone, unit["id"], rules.get("min_lag_s", 0))
                step = steps.get(flow_key(unit, route[0]))
                yield _check("opening_buffer_lag", step is not None and step[0] >= bound, buffer=name, unit=unit["id"], ready_s=bound)
                if "max_wait_s" in rules:
                    ended = zone.get("opening_completed_s", {}).get(unit["id"])
                    lower = max(rules.get("predecessor_min_lag_s", 0), rules.get("min_lag_s", 0), zone["min_lag_s"])
                    valid = ended is not None and step is not None and z3.And(
                        step[0] >= ended + lower, step[0] <= ended + rules["max_wait_s"])
                    yield _check("max_wait", valid, unit=unit["id"], buffer=name, max_wait_s=rules["max_wait_s"])
        transfers = set(zip(route, route[1:])) | {(src, dst) for src, dst in lags if src in route and dst in route}
        for left, right in sorted(transfers):
            before = steps.get(flow_key(unit, left))
            after = steps.get(flow_key(unit, right))
            valid = before is not None and after is not None and (left, right) in lags
            if valid:
                rules = visit_requirements(unit, right)
                min_lag = rules.get("min_lag_s", 0)
                if "max_wait_s" in rules:
                    lower = max(min_lag, lags[left, right], visit_requirements(unit, left).get("min_lag_s", 0))
                    bounded = z3.And(after[0] >= before[1] + lower, after[0] <= before[1] + rules["max_wait_s"])
                    yield _check("max_wait", bounded, unit=unit["id"], predecessor=left, successor=right,
                                 min_lag_s=lower, max_wait_s=rules["max_wait_s"])
                valid = before[1] + max(min_lag, lags[left, right]) <= after[0]
            yield _check("precedence", valid, unit=unit["id"], transfer=left + right)


def _material_checks(z3, plan, scene, steps, locks, routes=None):
    try:
        issues, receipts = flow_evidence(scene, steps, locks, routes)
        for valid, info in lot_checks(issues, receipts, plan.material_lot_allocations, z3):
            yield _check("material_lot_allocation", valid, **info)
    except (KeyError, TypeError, ValueError) as exc:
        yield _check("material_lot_allocation", False, reason=str(exc))


def _route_checks(z3, plan, scene, graph, steps):
    if not assembly_mode(graph):
        yield from _transfer_checks(z3, scene, steps)
        yield from _material_checks(z3, plan, scene, steps, {})
        return
    try:
        routes = audit_routes(graph)
        locks = {instance_key(r): r for r in graph.executions.values() if r.assignment_locked()}
        expected = {(u["order_id"], op.operation_instance_id): (u["unit_id"], op)
                    for u in graph.units for op in routes[u["unit_id"]]
                    if u["status"] not in ("hold", "scrapped") or (u["order_id"], op.operation_instance_id) in locks}
        yield _check("subassembly_routing", expected.keys() == steps.keys(), reason="physical route coverage")
        for visit in plan.operations:
            key = instance_key(visit)
            if key not in expected:
                continue
            uid, op = expected[key]
            version = locks[key].route_version if key in locks else op.route_version
            yield _check("operation_instance_id", (visit.unit_id, visit.operation_id, visit.visit_index, visit.route_version)
                         == (uid, op.operation_id, op.visit_index, version), instance=key)
            for rid in visit.resource_ids:
                if rid in scene["lines"] and key not in locks:
                    cycle = op.parameters.get("resource_cycle_s", {}).get(rid, scene["lines"][rid]["cycle_s"])
                    yield _check("timing", steps[key][1] - steps[key][0] == cycle, instance=key, line=rid, cycle_s=cycle)
        yield from (_Check(valid, details) for valid, details in candidate_checks(z3, graph, plan))
        yield from _material_checks(z3, plan, scene, steps, locks, routes)
    except (KeyError, ValueError, IndexError, TypeError) as exc:
        yield _check("subassembly_routing", False, reason=str(exc))


def _slot_scene(scene, graph):
    """Recover physical ownership and initial state from the cut, independently of the solver."""
    topology = getattr(graph, "topology", None)
    if topology is None:
        return {k: v for k, v in scene.items() if k not in ("resource_slots", "segment_id")}
    slots = defaultdict(dict)
    for slot in topology.slots:
        slots[slot.resource_id][slot.slot_id] = slot.initial_setup
    segment, = topology.segments
    return dict(scene, resource_slots=dict(slots), segment_id=segment.segment_id)


def _occupancy_checks(z3, scene, line, op, start, end, lines):
    slots = scene.get("resource_slots", {}).get(line)
    slot = getattr(op, "slot_id", "")
    segment = getattr(op, "segment_id", "")
    if slots:
        valid = (isinstance(slot, str) and slot in slots and segment == scene["segment_id"]
                 and len(op.resource_ids) == 1)
        yield _check("resource_slots", valid, line=line, slot_id=slot, operation=op.operation_instance_id)
    elif slot or segment:
        yield _check("resource_slots", False, line=line, slot_id=slot, operation=op.operation_instance_id)
    identity = op.operation_instance_id if slots else op.operation_id
    for other, a, b, other_slot in lines[line]:
        if not slots:
            yield _check("non_overlap", z3.Or(b <= start, end <= a), line=line, operations=[other, identity])
        elif other_slot == slot:
            yield _check("non_overlap", z3.Or(b <= start, end <= a), line=line, slot_id=slot,
                         operations=[other, identity])
    lines[line].append((identity, start, end, slot))


def _flow_checks(z3, plan, scene, graph, solver, limit):
    anchor = shift_anchor(scene)
    dues = {order["id"]: order["due_s"] for order in scene["orders"]}
    yield _check("orders", set(dues) == graph.orders.keys())
    for name, line in scene["lines"].items():
        resource = graph.resources.get(name)
        consistent = (resource is not None and resource.role == line["stage"] and
                      resource.capacity == line["capacity"] and resource.shift_quota == line.get("shift_quota")
                      and resource.capabilities == frozenset(line["capabilities"])
                      and set(resource.groups) == set(line.get("groups", ())))
        yield _check("resources", consistent, line=name)
    for order in scene["orders"]:
        record = graph.orders.get(order["id"])
        consistent = (record is not None and record.quantity == order.get("requested_quantity", order["quantity"]) and
                      record.tardiness_weight == order.get("tardiness_weight", 1) and
                      record.due_s == order["due_s"] and
                      (not record.due_at or record.due_s == shift_second(record.due_at, anchor)))
        yield _check("orders", consistent, order=order["id"])
    windows = {instance_key(op): (op.start_s, op.end_s or 0) for op in plan.operations}
    for valid, fields in quota_checks(graph, plan, windows, anchor, flow=True):
        yield _check("shift_quota", valid, **fields)
    lines, steps = defaultdict(list), {}
    latest = latest_telemetry(graph.telemetry)
    rules = {flow_key(u, stage, index=i): visit_requirements(u, stage, index=i)
             for u in scene["units"] for i, stage in enumerate(u["route"])}
    completed = {instance_key(row) for row in graph.executions.values() if row.state == "completed"}
    recorded = {instance_key(row) for row in graph.executions.values() if row.assignment_locked()}
    for index, op in enumerate(plan.operations):
        key = instance_key(op)
        start, end = z3.Ints(f"unit_start_{index} unit_end_{index}")
        try:
            solver.add(start == shift_second(op.starts_at, anchor), end == shift_second(op.ends_at, anchor))
        except (ValueError, OverflowError, TypeError):
            yield _check("timing", False, operation=op.operation_id)
        yield _check("timing", z3.And(z3.Or(start >= 0, (assembly_mode(graph) or bool(scene.get('resource_slots'))) and key in recorded), end > start, end - start == op.duration_s,
                                      end <= scene["horizon_s"]), operation=op.operation_id)
        allowed = plan.tardiness_s.get(op.order_id, 0) if plan.allow_tardiness else 0
        yield _check("deadline", end <= dues.get(op.order_id, -1) + allowed, operation=op.operation_id)
        yield _check("operation_instance_id", key not in steps, instance=key)
        steps[key] = start, end
        for line in op.resource_ids:
            yield from _resource_checks(graph, line, rules.get(key, {}), latest, limit, completed=key in completed)
            yield from _occupancy_checks(z3, scene, line, op, start, end, lines)
    yield from _route_checks(z3, plan, scene, graph, steps)
    for constraint, valid, details in slot_checks(z3, plan, graph, steps):
        yield _check(constraint, valid, **details)
    for line, resource in graph.resources.items():
        for left, right in resource.unavailable_windows:
            a, b = interval_window(left, right, anchor, scene["timezone"])
            for op_id, start, end, _ in lines[line]:
                yield _check("unavailable_windows", z3.And(a < b, z3.Or(end <= a, b <= start)),
                             line=line, operation=op_id, start_s=a, end_s=b)
    for line, a, b in existing_line_windows(plan, graph, anchor):
        for op_id, start, end, _ in lines[line]:
            valid = a is not None and b is not None and a < b
            yield _check("non_overlap", z3.Or(end <= a, b <= start) if valid else False, line=line, operation=op_id)


def _isolation_checks(z3, plan, scene, graph):
    if assembly_mode(graph):
        # Assembly replay retains each locked child visit on its own physical route.
        return scene, set(), []
    policy = Isolation(scene, tuple(graph.executions.values()), plan.as_of)
    if policy.excluded:
        policy = policy.admit({op.unit_id for op in plan.operations})
    evidence = list(smt_isolation(z3, plan, scene, policy)) if policy.excluded else []
    selected = {op.unit_id for op in plan.operations} - policy.excluded
    scene = policy.project(selected)
    try:
        scene, _, history = opening_scene(scene, policy.executions)
    except (TypeError, ValueError, OverflowError):
        history = set()  # The independent raw check records the inconsistent historical fact.
    return scene, history | policy.history, evidence


def verify_flow(z3, plan, scene, graph, raw_plan, *, include_plc_codegen=False, max_spindle_temp_c=78.0):
    if include_plc_codegen:
        raise ValueError("当前厂区配置未启用 PLC 控制程序生成")
    source = scene
    scene = _slot_scene(model_for_graph(source, graph), graph)
    stock = graph.planning.flow.time_phased_materials if graph.planning.flow else None
    same_materials = sha256_hex(stock or {}) == sha256_hex(scene.get("materials", {}))
    report = verify_flow_rules(scene, raw_plan, executions=graph.executions.values())
    scene, history, evidence = _isolation_checks(z3, plan, scene, graph)
    solver = z3.Solver()
    checks = [_check("raw_schedule", report["ok"], violations=report["violations"]),
              _check("material_lot_allocation", same_materials, reason="flow material inputs differ from graph"),
              _check("material_lot_allocation", witness_signature(plan.material_lot_allocations) ==
                     witness_signature(raw_plan.get("material_lot_allocations", ())), reason="inconsistent material lot projections"),
              _check("candidate_projection", matches_projection(plan, scene, graph, raw_plan))]
    checks.extend(_check("unit_hold_scrapped", valid, **details) for valid, details in evidence)
    checks.extend(_check("execution_progress", False, execution_id=key)
                  for key in conflicting_executions(plan, graph, pre_shift=history))
    checks.extend(_flow_checks(z3, plan, scene, graph, solver, max_spindle_temp_c))
    checks = [_Check(z3.BoolVal(c.valid) if type(c.valid) is bool else c.valid, c.details) for c in checks]
    solver.add(z3.Or(*(z3.Not(check.valid) for check in checks)))
    result = solver.check()
    witness = None
    if result == z3.sat:
        model = solver.model()
        failures = [c.details for c in checks if z3.is_false(model.eval(c.valid, model_completion=True))]
        failures.sort(key=lambda failure: failure["invariant"] != "max_wait")
        witness = {"invariant": failures[0]["invariant"], "violations": failures}
        report["violations"].extend(str(f) for f in failures if f["invariant"] != "raw_schedule")
    elif result == z3.unknown:
        witness = {"reason": solver.reason_unknown()}
        report["violations"].append(f"Z3: {witness['reason']}")
    status = str(result).upper()
    report["ok"] = result == z3.unsat
    content = plan_digest(plan)
    digest = sha256_hex((content, source, graph.version_tokens))
    cert = VerificationCertificate("cert-" + sha256_hex((digest, status)), plan.plan_id, content, digest,
                                   verified=report["ok"], smt_status=status, counterexample=witness,
                                   checked_invariants=("raw_schedule", "candidate_projection", "timing",
                                                       "deadline", "non_overlap", "precedence", "execution_progress",
                                                       "orders", "resources", "resource_qualified", "resource_available", "unavailable_windows",
                                                       "shift_quota", "max_wait"))
    return cert, report
