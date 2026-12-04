"""Persist request bindings, replay receipts, and authorize every new mutation."""

from hmac import compare_digest

from iuos.domain import sha256_hex

from .approved import commit_approved, compensate_approved
from .ledger import Conflict


def commit(service, request, probe=False):
    key = request["idempotency_key"]
    if entry := service.ledger.load("commit", key, sha256_hex(request)):
        if entry["phase"] == "preparing":
            raise Conflict("上次写入结果待确认", recovery_receipt=entry["receipt"])
        if entry["phase"] == "rejected":
            raise Conflict("上次写入已被拒绝", code=entry.get("code", "READBACK_MISMATCH"))
        return {**entry["receipt"], "replayed": True}
    return commit_approved(service, request, probe)


def compensate(service, request, probe=False):
    ledger, key = service.ledger, request["idempotency_key"]
    receipt = request["receipt"]
    entry = ledger.load("commit", receipt["receipt_id"])
    if not entry or not compare_digest(str(entry["receipt"]["compensation_token"]), str(receipt["compensation_token"])):
        raise PermissionError("补偿回执无法验证")
    if {**receipt, "replayed": False} != entry["receipt"] or request["target"] != receipt["target"]:
        raise Conflict("补偿目标或回执不匹配", code="IDEMPOTENCY_CONFLICT")
    digest = sha256_hex(request)
    if previous := ledger.load("compensation", key, digest):
        return {**previous, "replayed": True}
    restored = entry.get("restored_revisions", receipt["before_revisions"])
    if entry["phase"] not in ("reversed", "rejected"):
        restored = compensate_approved(service, request, entry, probe)
    result = dict(receipt_id=receipt["receipt_id"], target=request["target"], restored=True,
                  before_revisions=receipt["after_revisions"], after_revisions=restored,
                  compensation_token=receipt["compensation_token"], replayed=False)
    ledger.begin("compensation", key, digest, result)
    return result
