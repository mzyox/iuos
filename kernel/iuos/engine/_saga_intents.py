"""Bind each remote call to its CAS vector, before-image, request and approval."""

from iuos.domain import WriteReceipt, canonical_json, sha256_hex


def _intent(tx, step, approval_id, direction, before, expected, payload, key=None):
    if not key:
        key = sha256_hex(("saga.v1", tx.tx_id, step.step_id, direction, approval_id))
    record = dict(kind="intent", tx_id=tx.tx_id, approval_id=approval_id, step_id=step.step_id,
                  adapter=step.adapter, direction=direction, idempotency_key=key, payload_digest=sha256_hex(payload),
                  before_image=before, expected_versions=expected, payload=payload)
    return dict(record, intent_digest=sha256_hex(record))


def forward(tx, step, prepared, graph):
    args = step.write.args
    if step.adapter == "control":
        resource, _, version = args
        keys = [resource] if isinstance(resource, str) else resource
        expected = dict.fromkeys(keys, version)
        before = {rid: graph.control.get(rid) for rid in keys}
    else:
        rows, expected = args
        source = graph.schedules if step.adapter == "schedule" else graph.executions
        before = {k: row for k, row in source.items() if row.order_id in expected}
    payload, key = (dict(args=args, build=step.write.keywords["approved_build"])
                    if "approved_build" in step.write.keywords else args), None
    if prepared is not None:
        if not isinstance(prepared, WriteReceipt) or prepared.adapter != step.adapter or prepared.before_versions != expected:
            raise ValueError("Adapter preparation does not match approved Saga step")
        before = prepared
        if wire := prepared.compensation.get("intent"):
            key, payload = wire["idempotency_key"], wire
    return _intent(tx, step, tx.approval_id, "write", before, expected, payload, key)


def inverse(tx, step, reviewed, approval_id):
    receipt = step.receipt
    payload = dict(receipt=receipt, reviewed=reviewed)
    key = sha256_hex(("saga.reverse.v1", tx.tx_id, step.step_id, approval_id, receipt))
    if wire := receipt.compensation.get("receipt"):
        key = sha256_hex(("reverse", wire["receipt_id"], reviewed))
        payload = dict(target=step.adapter, receipt=wire, idempotency_key=key, bypass_cache=True)
        if reviewed is not None:
            payload["reviewed"] = reviewed
    return _intent(tx, step, approval_id, "compensate", receipt, receipt.after_versions, payload, key)


def outcome(intent, status, receipt=None):
    return dict(kind="outcome", intent_digest=intent["intent_digest"], step_id=intent["step_id"],
                outcome=status, receipt=receipt)


def classify_failure(exc, port, intent, prepared=None, reviewed=None):
    """Missing transport replies remain unknown even when a subsequent version read is unchanged."""
    partial = getattr(exc, "recovery_receipt", None)
    if (isinstance(partial, WriteReceipt) and partial.adapter == intent["adapter"]
            and partial != prepared and partial.compensation):
        return "partial", partial
    if (isinstance(exc, OSError) or getattr(exc, "recovery_required", False)
            or any("rollback failed" in note.lower() for note in getattr(exc, "__notes__", ()))):
        return "unknown", prepared
    if getattr(exc, "status", None) in (400, 403, 409, 412, 422):
        return "rejected", None
    try:
        expected = intent["expected_versions"]
        if reviewed and canonical_json(port.recovery_preview(intent["before_image"])) != canonical_json(reviewed):
            return "rejected", None
        if expected and not getattr(port, "prepare_write", None) and port.read_versions(tuple(expected)) == expected:
            return "rejected", None
    except Exception:
        pass  # An unavailable independent read cannot prove rejection.
    return "unknown", prepared
