"""Grant narrow solver admission only after recomputing the approved claims from the fresh raw graph."""

from dataclasses import fields, replace

from iuos.domain import SagaStatus as S, sha256_hex
from iuos.domain.plan_identity import candidate_id
from iuos.domain.assembly import unit_visits
from iuos.domain.confirmed_claims import ConfirmedGraph, claim_identity
from iuos.domain.constraint_inputs import unsupported_constraints
from iuos.domain.fidelity import require_fidelity
from iuos.domain.strategy_coverage import COVERAGE_CONFIRMED
from iuos.domain.topology import SourcedGraph, TopologyGraph, topology_rejections

from ._prereq_actions import MES, WMS, VISIT, _one, require


def _inventory(graph, receipt, payload):
    fact = _one(row for row in graph.inventory_reservations if row["value"] == payload)
    source = receipt.compensation["before"]["allocation"]
    raw = receipt.compensation["authoritative"]
    name = "inventory:" + "/".join(payload[k] for k in ("warehouse_id", "material_id", "lot_id"))
    require(fact["revision"] == receipt.after_versions[name] and fact["remaining_quantity"] == payload["quantity"]
            and type(fact["remaining_quantity"]) is int and raw.get("reservation_id") == fact["reservation_id"]
            and fact["reservation_id"], "Incomplete or unconfirmed native reservation")
    supply = _one(r for r in graph.material_supplies if r["supply_id"] == source["supply_id"])
    before = receipt.compensation["before"]["supply"]
    identity = ("source_doc", "item_id", "warehouse_id")
    matches = [s for s in graph.material_supplies if all(s.get(k) == before.get(k) for k in identity)]
    require(before.get("source_doc") and len(matches) == 1 and matches[0] == supply,
            "The confirmed inventory source was replaced or duplicated")
    require(supply["available_s"] <= 0 and supply["incoming_quantity"] == 0
            and supply["on_hand"] >= supply["available"] == payload["quantity"] == source["allocated_quantity"]
            and supply["warehouse_id"] == payload["warehouse_id"] and supply["item_id"] == payload["material_id"]
            and supply["stock_uom"] == payload["stock_uom"] and supply["warehouse_kind"] == "source"
            and supply.get("order_id", payload["order_id"]) == payload["order_id"]
            and supply.get("operation_id", payload["operation_id"]) == payload["operation_id"],
            "Only an entire posted lot represented once is admitted")
    return source


def _assembly(graph, receipt, payload):
    fact = _one(r for r in graph.assembly_bindings if r["value"] == payload)
    name = "assembly:" + payload["operation_instance_id"] + "/" + payload["slot_id"]
    kit = _one(r for r in graph.assemblies if r["parent_unit_id"] == payload["unit_id"]
               and r["operation_id"] == payload["operation_id"])
    slot = _one(r for r in kit["slots"] if r["slot_id"] == payload["slot_id"])
    old, new = payload["previous_child_unit_id"], payload["new_child_unit_id"]
    child = _one(r for r in graph.units if r["unit_id"] == new)
    require(fact["revision"] == receipt.after_versions[name] and fact["actual_locked"] is False
            and kit["kitting_ready"] and tuple(slot["bound_unit_ids"]) == (new,) and slot["quantity"] == 1
            and payload["compatible_family"] in slot["compatible_types"] and child["parent_unit_id"] == payload["unit_id"]
            and child["status"] == "normal" and (not old or _one(r for r in graph.units
                    if r["unit_id"] == old)["parent_unit_id"] is None), "Invalid child or assembly owner")


def _visit(graph, payload):
    uid = payload["unit_id"]
    unit = _one(row for row in graph.units if row["unit_id"] == uid)
    op = _one(op for op in unit_visits(graph)[uid] if op.operation_instance_id == payload["operation_instance_id"])
    require(unit["order_id"] == payload["order_id"] and all(getattr(op, k) == payload[k] for k in VISIT[1:])
            and not any(row.assignment_locked() and row.operation_instance_id == op.operation_instance_id
                        for row in graph.executions.values()), "Prerequisite visit changed or started")


def confirmed_graph(graph, transaction):
    """Caller provides the current primary read and a committed, authenticated Saga WAL transaction."""
    require_fidelity(graph)
    require(isinstance(graph, TopologyGraph) and graph.topology is None and graph.consistency == "revision_checked"
            and graph.planning_model in ("flow_sequence", "discrete_job_shop") and graph.snapshot_id
            and graph.source_constraints_digest and graph.unsupported_constraints == topology_rejections(graph)
            and set(graph.unsupported_constraints) <= {"inventory_reservation", "assembly_binding"}
            and transaction.status == S.COMMITTED and transaction.steps, "No admissible prerequisite projection")
    stock, count, seen = [], 0, set()
    for step in transaction.steps:
        receipt = step.receipt
        require(step.status == S.COMMITTED and receipt and receipt.adapter == step.adapter and step.adapter in (WMS, MES)
                and all(graph.version_tokens.get(k) == v for k, v in receipt.after_versions.items()),
                "Unconfirmed receipt or live revision")
        request = receipt.compensation["intent"]
        payload = request["payload"]
        require(request["target"] == step.adapter and request["plant_namespace"] == graph.plant_namespace
                and request["snapshot_id"] != graph.snapshot_id and receipt.compensation["authoritative"]["value"] == payload,
                "Receipt did not advance from the approved source")
        _visit(graph, payload)
        keys = {k for k in receipt.after_versions if not k.startswith("order:")}
        require(keys and not seen.intersection(keys), "Overlapping ownership evidence")
        seen.update(keys)
        if step.adapter == WMS:
            stock.append(_inventory(graph, receipt, payload))
        else:
            _assembly(graph, receipt, payload)
            count += 1
    require(len(stock) == len(graph.inventory_reservations) and count == len(graph.assembly_bindings)
            and len({r["supply_id"] for r in stock}) == len(stock), "Unmatched or duplicate prerequisite facts")
    inherited = {f.name: getattr(graph, f.name) for f in fields(SourcedGraph) if f.init}
    inherited.update(constraint_coverage_version=COVERAGE_CONFIRMED, unsupported_constraints={})
    result = ConfirmedGraph(**inherited, prerequisite_tx_id=transaction.tx_id, confirmed_allocations=stock,
                            inventory_reservations=graph.inventory_reservations, assembly_bindings=graph.assembly_bindings)
    return replace(result, unsupported_constraints=unsupported_constraints(result), proof_digest=result.evidence())


def audit_claims(graph, plan):
    if not isinstance(graph, ConfirmedGraph):
        return
    require(graph.proof_digest == graph.evidence() and plan.plan_id == candidate_id(plan),
            "Confirmed source or plan identity changed")
    for fact in (*graph.inventory_reservations, *graph.assembly_bindings):
        value = fact["value"]
        _one(op for op in plan.operations if all(getattr(op, key) == value[key] for key in VISIT))
    for row in graph.confirmed_allocations:
        selected = _one(r for r in plan.material_lot_allocations if r["supply_id"] == row["supply_id"])
        require(claim_identity(row) == claim_identity(selected), "Changed material use under a reserved lot")


def exact_claims(plan, tx):
    require(plan.constraint_coverage_version == COVERAGE_CONFIRMED, "A confirmed source graph is required")
    for step in tx.steps:
        receipt = step.receipt
        payload = receipt.compensation["intent"]["payload"]
        _one(op for op in plan.operations if all(getattr(op, key) == payload[key] for key in VISIT))
        if step.adapter == WMS:
            approved = receipt.compensation["before"]["allocation"]
            current = _one(r for r in plan.material_lot_allocations if r["supply_id"] == approved["supply_id"])
            require(claim_identity(current) == claim_identity(approved), "Reserved allocation changed in the replan")
    versions = dict(plan.version_tokens)
    for step in tx.steps:
        versions.update(step.receipt.before_versions)
    require(sha256_hex(versions) == tx.steps[0].receipt.compensation["source_versions"],
            "Unrelated source revisions changed during prerequisite execution")
