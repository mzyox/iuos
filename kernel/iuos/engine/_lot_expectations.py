"""Reconstruct physical issues from the candidate's operation times and the input material ledger."""

from iuos.domain import sha256_hex
from iuos.domain.flow_instances import flow_key
from iuos.domain.instances import instance_key, order_reference

from ._allocations import allocations_by_operation
from ._execution_windows import locked_window, rolling_window, shift_second
from ._flow_stock import _validate_availability
from ._lot_audit import Issue, Receipt, balances, lot_checks


def job_evidence(graph, plan, windows, origin, *, instance_requirements=None):
    stock = graph.planning.time_phased_materials
    supplies = [Receipt(r.id, r.item, r.warehouse_id or r.warehouse, r.quantity, r.available_s,
                        r.order_id, r.operation_id, r.source_doc) for r in stock.supplies]
    actuals = {instance_key(r): r for r in (*graph.executions.values(), *graph.shared_executions) if r.assignment_locked()}
    bookings = allocations_by_operation(graph.schedules)
    steps = {instance_key(op): op for op in plan.operations}
    issues = []
    requirements = stock.requirements if instance_requirements is None else instance_requirements
    for row in requirements:
        key = (row.order_id, row.operation_id)
        if instance_requirements is None:
            key = order_reference(graph, *key)
        actual, step = actuals.get(key), steps.get(key)
        if row.consume_at not in ("start", "end") or type(row.quantity) is not int or row.quantity <= 0:
            raise ValueError(f"Invalid material demand at {key}")
        if step:
            second = windows[key][int(row.consume_at == "end")]
        elif actual and row.consume_at == "start":
            second = shift_second(actual.actual_starts_at, origin)
        elif actual:
            times = (rolling_window(actual, plan.as_of, bookings.get(key)) if plan.as_of
                     else locked_window(actual, bookings.get(key)))
            second = shift_second(times[1].isoformat(), origin)
        elif row.order_id in plan.order_ids:
            raise ValueError(f"Missing material issue operation {key}")
        else:
            continue
        operation = step or actual
        uid = (actual.unit_id if actual else "") or operation.unit_id
        if not uid:
            primaries = [u["unit_id"] for u in graph.units if u["order_id"] == key[0] and u.get("unit_kind", "primary") == "primary"]
            uid = primaries[0] if len(primaries) == 1 else ""
        issues.append(Issue(row.demand_id or "demand-" + sha256_hex(row), key[0], operation.operation_id,
                            key[1], uid, row.item, tuple(row.allowed_warehouse_ids or (row.warehouse,)), row.quantity,
                            row.consume_at, second, actual.state if actual else "scheduled", "/".join(key)))
    return issues, supplies


def _flow_visits(units, routes, locks):
    for unit in sorted(units, key=lambda u: u["id"]):
        if routes is None:
            for stage in unit["route"]:
                yield unit, stage, flow_key(unit, stage)
        else:
            for op in routes[unit["id"]]:
                key = unit["order"], op.operation_instance_id
                if unit.get("status") not in ("hold", "scrapped") or key in locks:
                    yield unit, op.operation_id, key


def flow_evidence(scene, times, locks, routes=None):
    units = list(scene["units"])
    times = dict(times)
    historical = {}
    for visit in scene.get("isolated_material_visits", ()):
        unit, stage = visit["unit"], visit["stage"]
        key = flow_key(unit, stage)
        historical[key] = visit["state"]
        times[key] = (visit["start_s"], visit["end_s"])
        units.append(dict(unit, route=[stage]))
    stock = scene.get("materials", {})
    for receipt in stock.get("supplies", ()):
        _validate_availability(receipt, scene)
    supplies = [Receipt(r["id"], r.get("item_id", r["item"]), r.get("warehouse_id", ""), r["quantity"], r["available_s"],
                        r.get("order_id", ""), r.get("operation_id", ""), r["source_doc"]) for r in stock.get("supplies", ())]
    issues = []
    order_sizes = {o["id"]: o.get("requested_quantity", o["quantity"] if routes is not None else 0)
                   for o in scene["orders"]}
    visits = list(_flow_visits(units, routes, locks))
    for row in stock.get("requirements", ()):
        ref, qty = row["stage"], row["quantity"]
        when = row.get("consume_at", "start")
        if (when not in ("start", "end") or type(qty) is not int or qty <= 0 or
                routes is None and ref != scene["stages"][-1] or not (row.get("order_id") or row.get("option"))):
            raise ValueError(f"Invalid material requirement at {ref}")
        matches = [(u, stage, key) for u, stage, key in visits if ref in (stage, key[1])
                   and (not row.get("order_id") or row["order_id"] == u["order"])
                   and (not row.get("option") or row["option"] in u["options"])]
        for index, (unit, stage, key) in enumerate(matches):
            amount = qty
            if row.get("order_id") and not row.get("option"):
                count = max(order_sizes.get(unit["order"], 0), len(matches))
                amount = qty // count + (index < qty % count)
            if not amount:
                continue
            t = times.get(key, (None, None))[int(when == "end")]
            if t is None:
                raise ValueError(f"Missing {when} for material issue at {key}")
            lock = locks.get(key)
            issues.append(Issue(row.get("demand_id") or "demand-" + sha256_hex(row), key[0], stage, key[1], unit["id"],
                                row.get("item_id", row["item"]), tuple(row.get("allowed_warehouse_ids", ("",))),
                                amount, when, t, lock.state if lock else historical.get(key, "scheduled"), unit["id"]))
    return issues, supplies


def flow_stock_report(scene, times, plan, errors, progress, routes=None):
    rows = plan.get("material_lot_allocations", ())
    if "materials" not in scene and isinstance(rows, (tuple, list)) and not rows:
        return {}
    try:
        issues, receipts = flow_evidence(scene, times, progress[0], routes)
        errors.extend(f"material allocation violation: {info}" for valid, info in lot_checks(issues, receipts, rows)
                      if not valid)
        return {"materials": balances(issues, receipts, rows, scene["horizon_s"], progress[1].get(None, 0), errors)}
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"invalid material allocation: {exc}")
        return {}
