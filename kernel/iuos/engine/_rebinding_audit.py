"""Verify proposed ownership changes against immutable MES facts before projecting a schedule."""

from collections import Counter
from collections.abc import Mapping

from iuos.domain import sha256_hex
from iuos.domain.assembly_rebinding import proposed_graph, slot_key
from ._marriage_audit import ownership_checks


class RebindingError(ValueError):
    pass


def _require(valid, reason):
    if not valid:
        raise RebindingError(f"assembly_rebinding: {reason}")


def _mounted(physical, kit, executions):
    parent, target = kit["parent_unit_id"], kit["operation_id"]
    unit = physical[parent]
    for record in executions:
        if record.order_id != unit.get("order_id", unit.get("order")) or record.unit_id not in ("", parent):
            continue
        actual = record.actual_starts_at or record.actual_ends_at or record.completed_quantity > 0
        if record.state == "scheduled" and not actual:
            continue
        if record.operation_instance_id == target or record.operation_id in (target, f"{target}/{parent}"):
            return True
    return False


def _slot_rules(physical, owners, kit, slot, after, mounted, number):
    before = slot["bound_unit_ids"]
    membership = Counter(after)
    key = slot_key(kit, slot)
    policy = slot.get("binding_policy", kit.get("binding_policy", "locked" if before else "rebindable"))
    yield number(len(after)) == slot["quantity"], f"incomplete component count at {key}"
    yield set(after) != set(before), f"no ownership change at {key}"
    for uid in set(before) | set(after):
        unit = physical.get(uid, {})
        source = uid in before
        count = number(membership[uid])
        yield count <= 1, f"repeated component {uid}"
        compatible = unit.get("unit_kind") == "subassembly" and unit.get("attributes", {}).get("item_id") in slot["compatible_types"]
        if source:
            yield compatible and owners[uid] == 1 and unit.get("parent_unit_id") == key[0], f"invalid source ownership of {uid}"
        if mounted or policy != "rebindable":
            yield count == int(source), f"mounted or locked marriage at {key}"
        if source and unit.get("status") not in ("hold", "scrapped"):
            yield count == 1, f"removal of available component {uid}"
        allowed = compatible and unit.get("status") == "normal" and (source or uid not in owners and unit.get("parent_unit_id") is None)
        yield count <= int(allowed), f"ineligible substitute {uid}"


def _check_rules(rules, z3):
    if z3 is None:
        for valid, reason in rules:
            _require(valid, reason)
        return
    checks = [(z3.BoolVal(v) if isinstance(v, bool) else v, reason) for v, reason in rules]
    prover = z3.Solver()
    prover.add(z3.Or(*(z3.Not(valid) for valid, _ in checks)))
    result = prover.check()
    if result == z3.sat:
        model = prover.model()
        raise RebindingError("assembly_rebinding: " + next(reason for valid, reason in checks if z3.is_false(model.eval(valid))))
    _require(result == z3.unsat, "inconclusive membership proof")


def audit_changes(units, kits, changes, executions, *, z3=None):
    """Reconstruct physical membership counts, lock state, and the eligible pool from source facts."""
    physical = {u.get("unit_id", u.get("id")): u for u in units}
    _require(len(physical) == len(units), "duplicate unit identity")
    slots = {slot_key(kit, slot): (kit, slot) for kit in kits for slot in kit["slots"]}
    owners = Counter(uid for _, slot in slots.values() for uid in slot["bound_unit_ids"])
    visited, totals = set(), owners.copy()
    executions = tuple(executions)
    number = z3.IntVal if z3 is not None else int
    checks = [(valid, str(info)) for valid, info in ownership_checks(physical, kits) if info["invariant"] == "subassembly_routing"]
    for row in changes:
        fields = {"parent_unit_id", "operation_id", "slot_id", "previous_bound_unit_ids", "proposed_bound_unit_ids"}
        _require(isinstance(row, Mapping) and set(row) == fields, "invalid proposal fields")
        key = row["parent_unit_id"], row["operation_id"], row["slot_id"]
        _require(key in slots and key not in visited, f"unknown or duplicate slot {key}")
        visited.add(key)
        kit, slot = slots[key]
        _require(isinstance(row["proposed_bound_unit_ids"], (tuple, list)) and
                 isinstance(row["previous_bound_unit_ids"], (tuple, list)), "invalid slot membership array")
        before, after = tuple(slot["bound_unit_ids"]), tuple(row["proposed_bound_unit_ids"])
        _require(tuple(row["previous_bound_unit_ids"]) == before, f"stale previous membership at {key}")
        totals.subtract(before)
        totals.update(after)
        checks.extend(_slot_rules(physical, owners, kit, slot, after, _mounted(physical, kit, executions), number))
    checks.extend((number(count) <= 1, f"component {uid} in multiple slots") for uid, count in totals.items())
    _check_rules(checks, z3)


def audited_graph(z3, graph, plan, raw=None):
    changes = plan.assembly_rebindings
    _require(isinstance(changes, (list, tuple)) and all(isinstance(r, Mapping) for r in changes), "expected proposal array")
    if raw is not None:
        _require(sha256_hex(raw.get("assembly_rebindings", ())) == sha256_hex(changes), "raw flow proposals differ")
    actions = [row for row in plan.pending_external_actions if row.get("kind") == "assembly_rebinding"]
    expected = [dict(kind="assembly_rebinding", **row) for row in changes]
    _require(sorted(map(sha256_hex, actions)) == sorted(map(sha256_hex, expected)), "pending actions differ from proposals")
    if changes:
        _require(plan.dispatch_executable is False, "prospective slot changes require external confirmation")
        owners = {u["unit_id"]: u["order_id"] for u in graph.units}
        _require(all(owners.get(r["parent_unit_id"]) in plan.order_ids for r in changes), "parent outside the planned order scope")
        audit_changes(graph.units, graph.assemblies, changes, (*graph.executions.values(), *graph.shared_executions), z3=z3)
    return proposed_graph(graph, changes)
