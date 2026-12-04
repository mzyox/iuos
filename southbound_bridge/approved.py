"""Native write steps invoked inside a trusted workstation decision.

The embedding approval coordinator owns verification of the exact request digest
and keeps its Ring-0 leases for the whole call, including read-back/compensation.
No credential, operator decision, or verifier is taken from the HTTP request.
"""

from dataclasses import fields
from datetime import datetime
from secrets import token_urlsafe

from iuos.adapters.southbound_records import assembly_view, record_identity, record_operation
from iuos.adapters import AdapterError, OptimisticLockError, ReadBackMismatchError
from iuos.domain import ExecutionRecord, ScheduleAllocation, WriteReceipt, sha256_hex
from iuos.domain.plant_time import allocation_minutes
from iuos.engine.st_codegen import is_unmapped_project
from southbound_kit.mock_receiver.validation import validate

from .layout import plain
from .ledger import Conflict
from .probes import check_template
from .snapshot import stamp


def _ports(service, body, view):
    target, data = body["target"], body["payload"]
    port = getattr(service.source.adapters, target)
    if port is None:
        raise ValueError("此厂区未配置请求的写入端口")
    if target == "control":
        ids, program = data["resource_ids"], data["structured_text"]
        if not ids or not isinstance(program, str) or not program.strip():
            raise ValueError("控制请求缺少目标或程序")
        versions = _versions(target, ids, body)
        if len(set(versions.values())) != 1 or len(set(ids)) != len(ids):
            raise ValueError("共享项目须具有同一版本且设备编码不可重复")
        if any(rid not in {r["resource_id"] for r in view["control"]} for rid in ids):
            raise ValueError("控制请求含未知目标")
        return port, (tuple(ids), program, next(iter(versions.values()))), ids
    field = "allocations" if target == "schedule" else "executions"
    rows = data[field]
    if not isinstance(rows, list) or not rows:
        raise ValueError("缺少排程或派工行")
    native = [_record(view, target, row) for row in rows]
    ids = sorted({r.order_id for r in native})
    versions = _versions(target, ids, body)
    if target == "schedule" and (check := getattr(service.source.adapters.execution, "validate_instances", None)):
        try:
            check(native)
        except AdapterError as exc:
            if exc.status != 422:
                raise
            raise Conflict(str(exc), code="UNSUPPORTED_CAPABILITY") from exc
    return port, (tuple(native), versions), ids


def _versions(target, ids, body):
    supplied = body["expected_revisions"]
    if any(target + ":" + key not in supplied for key in ids):
        raise Conflict("缺少目标域的预期版本")
    return {key: supplied[target + ":" + key] for key in ids}


def _record(view, target, row):
    validate("allocation" if target == "schedule" else "execution", row)
    flow = view["plant"]["planning_model"] == "flow_sequence"
    if target == "execution":
        prior = next((r for r in view["executions"] if r["execution_id"] == row["execution_id"]), {})
        if prior and (any(prior[k] != row[k] for k in ("order_id", "operation_id"))
                      or record_identity(prior, view) != record_identity({**prior, **row}, view)):
            raise ValueError("派工行标识已绑定至其他订单或工序")
        unknown = row.keys() - {f.name for f in fields(ExecutionRecord)}
        if unknown:
            raise ValueError("派工写入含未识别的字段 " + ", ".join(sorted(unknown)))
        row = {**prior, **row}
    physical = bool(row.get("unit_id") and assembly_view(view))
    op = record_operation(row, flow and not physical)
    if flow:
        if not row.get("unit_id"):
            raise ValueError("混流写入须携带单件编号")
    if target == "execution":
        data = {**row, **record_identity(row, view), "operation_id": op}
        return ExecutionRecord(**data)
    start, end = (datetime.fromisoformat(row[k]) for k in ("starts_at", "ends_at"))
    plant = view["plant"]
    day = datetime.fromisoformat(plant["shift_start"]).strftime("%H:%M:%S")
    minutes = allocation_minutes(start, end, day, plant["plant_timezone"])
    qty = row["quantity"]
    if physical and qty != 1:
        raise ValueError("单件工序排程数量须为一")
    if not flow and not physical:
        orders = {o["order_id"]: o for o in view["orders"]}
        if qty != orders[row["order_id"]]["quantity"]:
            raise ValueError("原生离散排程数量须等于工单数量")
        qty = None
    native_identity = record_identity(row, view)
    if flow and not physical and native_identity.keys() == {"unit_id"}:
        native_identity = {}  # Legacy native frePPLe routes already scope the operation FK to its unit.
    return ScheduleAllocation(row["allocation_id"], row["order_id"], op, tuple(row["resource_ids"]),
                              stamp(row["starts_at"]), stamp(row["ends_at"]), *minutes, qty, **native_identity)


def _fresh(port, target, ids):
    if target == "control":
        return {r.resource_id: r.program_version for r in port.read_control(ids)}
    return dict(port.read_versions(ids))


def _read_back(port, target, ids, args, saved):
    if dict(saved.after_versions) != _fresh(port, target, ids):
        raise Conflict("独立回读发现目标版本不一致")
    if target == "control":
        return
    read, field = ((port.read_allocations, "allocation_id") if target == "schedule"
                   else (port.read_executions, "execution_id"))
    stored = {getattr(r, field): r for r in read(ids)}
    for row in args[0]:
        if stored.get(getattr(row, field)) != row:
            raise Conflict("独立回读发现工单实际值不一致")


def _wire(target, revisions):
    return {target + ":" + key: value for key, value in revisions.items()}


def _approved_call(service, action, body, apply):
    dispatcher = service.workstation_dispatch
    if dispatcher is None:
        raise PermissionError("此操作需要经过内核工作站批准")
    # The callback is once-only and cannot be retained for asynchronous execution.
    active = True
    result = []

    def execute():
        nonlocal active
        if not active:
            raise PermissionError("工作站授权回调已经失效")
        active = False
        result.append(apply())

    digest = sha256_hex({"action": action, "plant_namespace": service.config.plant_namespace, "request": body})
    try:
        dispatcher(action, digest, execute)
    finally:
        active = False
    if not result:
        raise PermissionError("未收到与本次请求摘要匹配的工作站决策")
    return result[0]


def commit_approved(service, body, probe=False):
    if probe and service.environment_mode == "validation" and service.test_order_id:
        return _commit(service, body, probe=True)
    return _approved_call(service, "commit", body, lambda: _commit(service, body))


def _commit(service, body, probe=False):
    target, key = body["target"], body["idempotency_key"]
    view = service.snapshot()
    validate("snapshot", view)
    if view["pending_transactions"]:
        raise Conflict("先恢复账本中的未结写入", code="RECOVERY_REQUIRED",
                       pending_transactions=view["pending_transactions"])
    bound = service.ledger.load("snapshot", body["snapshot_id"])
    if (bound != view["revisions"] or view["consistency"] != "revision_checked"
            or not body["expected_revisions"].items() <= view["revisions"].items()):
        raise Conflict("快照中的预期版本已过期")
    if probe:
        check_template(service, view, body)
    port, args, ids = _ports(service, body, view)
    # Legacy embedded dispatchers verify project ownership themselves; the signed kernel link delegates it here.
    if target == "control" and service.dispatch_link is not None and (check := getattr(port, "validate_partial_project", None)):
        check(args[-1], is_unmapped_project)
    prepared = port.prepare_write(*args)
    receipt = dict(receipt_id=key, target=target, before_revisions=_wire(target, prepared.before_versions),
                   after_revisions={}, compensation_token=token_urlsafe(32), replayed=False)
    entry = dict(phase="preparing", approved=not probe, probe=probe, receipt=receipt, native=plain(prepared))
    service.ledger.begin("commit", key, sha256_hex(body), entry)
    writer = {"schedule": "write_allocations", "execution": "write_executions", "control": "apply_program"}[target]
    try:
        saved = getattr(port, writer)(*args)
    except Exception as exc:
        if evidence := getattr(exc, "recovery_receipt", None):
            entry["native"] = plain(evidence)
            service.ledger.update("commit", key, entry)
        elif isinstance(exc, (ReadBackMismatchError, OptimisticLockError)):
            code = "READBACK_MISMATCH" if isinstance(exc, ReadBackMismatchError) else "STALE_REVISION"
            entry.update(phase="rejected", code=code)
            service.ledger.update("commit", key, entry)
            raise Conflict(str(exc), code=code) from exc
        raise Conflict("原生写入失败，请按回执核查", recovery_receipt=receipt) from exc
    receipt["after_revisions"] = _wire(target, saved.after_versions)
    entry["native"] = plain(saved)
    service.ledger.update("commit", key, entry)
    try:
        _read_back(port, target, ids, args, saved)
    except Exception as exc:
        try:
            port.compensate(saved)
        except Exception as rollback:
            raise Conflict("回读差异需人工恢复", recovery_receipt=receipt) from rollback
        entry.update(phase="rejected", code="READBACK_MISMATCH")
        service.ledger.update("commit", key, entry)
        raise Conflict("回读差异，已恢复写前状态", code="READBACK_MISMATCH") from exc
    entry["phase"] = "committed"
    service.ledger.update("commit", key, entry)
    return receipt


def compensate_approved(service, body, entry, probe=False):
    if probe and service.environment_mode == "validation" and entry.get("probe"):
        return _reverse(service, body, entry)
    return _approved_call(service, "compensate", body, lambda: _reverse(service, body, entry))


def _reverse(service, body, entry):
    native = WriteReceipt(**entry["native"])
    port = getattr(service.source.adapters, native.adapter)
    current = _fresh(port, native.adapter, tuple(native.before_versions))
    reviewed = body.get("reviewed")
    if reviewed is not None or current != dict(native.after_versions):
        preview = plain(port.recovery_preview(native))
        if reviewed != preview and (reviewed is not None or current != dict(native.before_versions)):
            raise Conflict("恢复前记录已变化，请确认差异", recovery_preview=preview)
    try:
        port.compensate(native, reviewed=reviewed)
    except OptimisticLockError as exc:
        raise Conflict("人工确认后版本再次变化", recovery_preview=plain(port.recovery_preview(native))) from exc
    # The adapter independently verifies original fields. Frappe advances
    # modification clocks even after restoring identical user-visible records.
    actual = _fresh(port, native.adapter, tuple(native.before_versions))
    if native.adapter == "control" and actual != dict(native.before_versions):
        raise Conflict("控制程序恢复后独立回读仍有差异", recovery_preview=plain(port.recovery_preview(native)))
    restored = _wire(native.adapter, actual)
    entry.update(phase="reversed", restored_revisions=restored)
    service.ledger.update("commit", entry["receipt"]["receipt_id"], entry)
    return restored
