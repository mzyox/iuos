"""Prerequisite-only Saga. Every mutation has a durable intent and a keyed site receipt."""

import json
from dataclasses import replace

from iuos.domain import SagaStatus as S, SagaStepRecord, SagaTransaction, WriteReceipt, canonical_json, sha256_hex
from ._prereq_actions import require
from ._saga_intents import _intent, outcome
from .saga import _record, _state


def _frozen(value):
    return json.loads(canonical_json(value))


def _receipt(request, reply, *, original=None):
    expected, key = request["expected_revisions"], request["idempotency_key"]
    after = reply["after_revisions"]
    require(reply["target"] == request["target"] and reply["plant_namespace"] == request["plant_namespace"]
            and reply["value"] == request["payload"] and reply["idempotency_key"] == key
            and reply["action"] == ("compensate" if original else "commit") and reply.get("reverses") == original
            and reply["before_revisions"] == expected and set(after) == set(expected)
            and all(isinstance(v, str) and v and (expected[k] == v) == k.startswith("order:") for k, v in after.items()),
            "Unmatched prerequisite acknowledgement")
    return WriteReceipt(request["target"], expected, after, dict(intent=request, authoritative=reply))


def _submit(port, request, original):
    key = request["idempotency_key"]
    try:
        raw = port.compensate(original, key) if original else port.commit(_frozen(request))
    except Exception as exc:
        known = getattr(exc, "status", None) in (400, 403, 409, 412, 422)
        raw = port.lookup(key)
        if raw is None:
            return ("rejected" if known else "unknown"), None
    receipt = _receipt(request, raw, original=original)
    return ("restored" if original else "acknowledged"), receipt


def _read(port, receipt):
    raw = _frozen(receipt.compensation["authoritative"])
    require(port.lookup(raw["idempotency_key"]) == raw, "Remote ledger differs")
    view = port.readback(raw)
    require(all(view["revisions"].get(k) == v for k, v in receipt.after_versions.items()),
            "Post-write state changed")


def _step(wal, tx, index, packet, port, progress, *, original=None, approval_id=None):
    step, body = tx.steps[index], packet["request"]
    action = "compensate" if original else "write"
    intent = _intent(tx, step, approval_id or tx.approval_id, action, packet["before"],
                     body["expected_revisions"], body, body["idempotency_key"])
    tx = _record(wal, tx, index, progress, status=S.ROLLING_BACK if original else S.RUNNING, event=intent)
    try:
        status, receipt = _submit(port, body, original)
    except Exception:
        status, receipt = "unknown", None
    if not receipt:
        blocked = bool(original or status == "unknown")
        return _record(wal, tx, index, progress, event=outcome(intent, status),
                       tx_status=S.RECOVERY_REQUIRED if blocked else S.ROLLING_BACK,
                       status=S.RECOVERY_REQUIRED if blocked else S.ROLLED_BACK,
                       error="Prerequisite outcome requires reconciliation" if blocked else "Prerequisite rejected")
    # Do not mark an inverse as restored until the independent after-image has also been checked.
    if not original:
        receipt = replace(receipt, compensation={**receipt.compensation, "before": packet["before"],
                                                 "source_versions": packet["source_versions"],
                                                 "capability_digest": packet["capability_digest"]})
        tx = _record(wal, tx, index, progress, receipt=receipt, event=outcome(intent, status, receipt))
    try:
        _read(port, receipt)
    except Exception:
        return _record(wal, tx, index, progress, tx_status=S.RECOVERY_REQUIRED if original else S.ROLLING_BACK,
                       event=outcome(intent, "unknown") if original else None,
                       status=S.RECOVERY_REQUIRED if original else S.ROLLING_BACK,
                       error="Prerequisite read-back did not match")
    if original:
        return _record(wal, tx, index, progress, status=S.ROLLED_BACK, event=outcome(intent, status, receipt))
    return _record(wal, tx, index, progress, status=S.COMMITTED)


def compensate(wal, tx, ports, progress, *, approval_id=None):
    for index in reversed(range(len(tx.steps))):
        step = tx.steps[index]
        if not step.receipt or step.status == S.ROLLED_BACK:
            continue
        receipt = step.receipt
        request = _frozen(receipt.compensation["intent"])
        original = request["idempotency_key"]
        key = sha256_hex(("prerequisite.undo.v1", original))
        request.update(expected_revisions=dict(receipt.after_versions), idempotency_key=key, reverses=original)
        packet = dict(request=request, before=receipt)
        tx = _step(wal, tx, index, packet, ports[step.adapter], progress, original=original, approval_id=approval_id)
        if tx.status == S.RECOVERY_REQUIRED:
            return tx
    return _state(wal, tx, S.ROLLED_BACK, progress)


def execute(wal, ticket, packets, resources, ports, progress):
    steps = tuple(SagaStepRecord("prerequisite-" + str(i), packet["request"]["target"])
                  for i, packet in enumerate(packets))
    tx = SagaTransaction(ticket.tx_id, ticket.approval_id, steps=steps)
    binding = dict(change_digest=ticket.change_digest, plan_id=ticket.plan_id, cert_id=ticket.cert_id,
                   snapshot_id=ticket.snapshot_id, plant_namespace=packets[0]["request"]["plant_namespace"],
                   packets=packets, review=ticket.record_reconciliation)
    wal.create(tx, resources, binding=binding)
    tx = _state(wal, tx, S.RUNNING, progress)
    for index, packet in enumerate(packets):
        tx = _step(wal, tx, index, packet, ports[tx.steps[index].adapter], progress)
        if tx.status == S.RECOVERY_REQUIRED:
            return tx
        if tx.status == S.ROLLING_BACK:
            return compensate(wal, tx, ports, progress)
    return _state(wal, tx, S.COMMITTED, progress)


def recheck(wal, first, ports):
    tx = wal.get_transaction(first.tx_id)
    require(tx.approval_id == first.approval_id and tx.status == S.COMMITTED and tx.steps
            and len(tx.steps) == len(first.record_reconciliation["actions"]), "Incomplete prerequisite transaction")
    after = {}
    for step, action in zip(tx.steps, first.record_reconciliation["actions"], strict=True):
        receipt = step.receipt
        require(receipt and step.status == S.COMMITTED and step.adapter == action["target"]
                and receipt.compensation["intent"]["payload"] == action["payload"], "Action ledger mismatch")
        _read(ports[step.adapter], receipt)
        after.update(receipt.after_versions)
    return tx, after


def review(wal, tx, ports, *, approval_id=None):
    states, histories, _ = wal._snapshot()
    require(states[tx.tx_id][0] == tx and tx.status not in (S.COMMITTED, S.ROLLED_BACK),
            "Prerequisite recovery is not pending")
    actions, unknown = [], []
    for step in reversed(tx.steps):
        intent = histories[tx.tx_id].get(step.step_id)
        if not intent or step.status == S.ROLLED_BACK:
            continue
        port = ports[step.adapter]
        if intent["outcome"] == "unknown":
            key, request = intent["idempotency_key"], intent["payload"]
            raw = port.lookup(key)
            require(raw, "Unknown outcome needs a matching receiver-ledger read")
            receipt = _receipt(request, raw, original=request.get("reverses"))
            _read(port, receipt)
            proof = dict(direction=intent["direction"], payload_digest=intent["payload_digest"],
                         idempotency_key=key, receipt=receipt)
            unknown.append((step.step_id, proof))
        elif step.receipt:
            _read(port, step.receipt)
        elif intent["outcome"] == "rejected":
            continue
        else:
            raise ValueError("A confirmed outcome is required")
        actions.append(dict(target=step.adapter, payload=intent["payload"]["payload"],
                            operation="confirm_restored" if intent["direction"] == "compensate"
                            and intent["outcome"] == "unknown" else "conditional_compensation"))
    if approval_id:
        for step_id, proof in unknown:
            def lookup(key):
                require(key == proof["idempotency_key"], "Changed unresolved intent")
                return proof
            tx = wal.reconcile_intent(tx.tx_id, step_id, lookup, approval_id=approval_id)
        return tx
    return dict(prerequisite_recovery=actions, original_approval_id=tx.approval_id)
