"""Write approved changes, persist receipts, and compensate in reverse order."""

from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Callable

from iuos.domain import (
    ExecutionRecord, ResourceDimension, SagaStatus, SagaStepRecord, SagaTransaction, ScheduleAllocation,
    WriteReceipt, sha256_hex,
)
from iuos.domain.instances import instance_fields, instance_key, same_instance
from iuos.domain.plant_time import allocation_minutes
from iuos.domain.plan_identity import plan_digest
from iuos.domain.unit_isolation import isolated_work

from ._allocations import allocations_by_operation, preserves_execution
from ._saga_wal import SagaWalStore
from ._saga_intents import classify_failure, forward, inverse, outcome
from .st_codegen import is_unmapped_project, plc_resources, split_plc_programs


def dispatch_targets(plan, cert=None):
    return tuple(sorted({op.order_id for op in plan.operations})), tuple(sorted({
        rid for op in plan.operations for rid in op.resource_ids
    }.union(cert.standby_resources if cert else ())))


def verification_resources(plan, cert=None):
    """Include outage evidence in live reads without extending the Ring-0 write lease."""
    _, resources = dispatch_targets(plan, cert)
    read = set(resources).union(w["resource_id"] for w in plan.ad_hoc_unavailable_windows)
    read.update(rid for row in plan.frozen_violation_details for rid in row["baseline_resource_ids"])
    return tuple(sorted(read))


def _expected(plan, adapter, ids):
    return {key: plan.version_tokens[f"{adapter}:{key}"] for key in ids}


def _change_records(plan, graph, *, track_execution_window=False):
    scheduled = allocations_by_operation(graph.schedules)
    isolated = isolated_work(graph)
    planned = {instance_key(op) for op in plan.operations}
    relevant = [row for row in graph.executions.values() if instance_key(row) in planned]
    executing = {instance_key(row): row for row in relevant}
    if len(executing) != len(relevant) or len(planned) != len(plan.operations):
        raise ValueError("Duplicate operation instance in MES executions or dispatch plan")
    allocations, executions = [], []
    for op in plan.operations:
        key = instance_key(op)
        identity = sha256_hex(key)
        allocation, execution = scheduled.get(key), executing.get(key)
        if isolated(op):
            if (execution is None or not execution.assignment_locked() or execution.resource_id not in op.resource_ids
                    or not preserves_execution(execution, op, execution.resource_id, allocation, as_of=plan.as_of)):
                raise ValueError("Isolated unit cannot receive a dispatch or change its recorded execution")
            continue
        allocation_fields = instance_fields(op)
        if (allocation and not allocation.unit_id and op.unit_id and op.visit_index == 1 and not op.route_version
                and op.operation_id == op.operation_instance_id and op.operation_id.endswith("/" + op.unit_id)):
            allocation_fields = instance_fields(allocation)
        # APS reports each allocation relative to the daily shift containing its start.
        minutes = allocation_minutes(datetime.fromisoformat(op.starts_at), datetime.fromisoformat(op.ends_at),
                                     plan.shift_start, plan.plant_timezone)
        allocations.append(ScheduleAllocation(
            allocation.allocation_id if allocation else f"allocation-{identity}", op.order_id, op.operation_id, op.resource_ids,
            op.starts_at, op.ends_at, *minutes, quantity=op.quantity, **allocation_fields,
        ))
        version = graph.processes[graph.orders[op.order_id].process_key].version
        # MES has one resource field. Prefer equipment when the operation also requires other roles.
        equipment = (rid for rid in op.resource_ids if graph.resources[rid].dimension == ResourceDimension.EQUIPMENT)
        resource = next(equipment, op.resource_ids[0])
        if execution is None:
            execution = ExecutionRecord(f"execution-{identity}", op.order_id, op.operation_id, "scheduled", **instance_fields(op))
        elif not same_instance(execution, op):
            raise ValueError(f"Operation instance identity changed for {execution.execution_id}")
        elif execution.assignment_locked():
            if not preserves_execution(execution, op, resource, allocation, as_of=plan.as_of):
                raise ValueError(f"Cannot move an execution that has already started: {execution.execution_id}")
            if allocation is not None:
                allocations[-1] = allocation
            executions.append(execution)
            continue
        window = dict(starts_at=op.starts_at, ends_at=op.ends_at) if track_execution_window else {}
        executions.append(replace(execution, resource_id=resource, process_version=version, **window))
    # The native writes replace the affected orders' rows. Carry forward only existing frozen facts.
    scope = {op.order_id for op in plan.operations}
    included = {row.execution_id for row in executions}
    for record in graph.executions.values():
        if record.order_id in scope and record.assignment_locked() and record.execution_id not in included:
            executions.append(record)
            if (old := scheduled.get(instance_key(record))) is not None:
                allocations.append(old)
    return tuple(allocations), tuple(executions)


@dataclass(frozen=True)
class _WriteStep:
    step_id: str
    adapter: str
    write: Callable[[], WriteReceipt]
    read_back: Callable[[WriteReceipt], None]
    prepare: Callable[[], WriteReceipt] | None = None
    preflight: Callable[[], None] | None = None


def _check_rows(read, read_versions, ids, rows, id_field, receipt):
    actual = {getattr(row, id_field): row for row in read(ids)}
    versions = read_versions(ids)
    if (any(actual.get(getattr(row, id_field)) != row for row in rows)
            or any(key not in receipt.after_versions or versions.get(key) != receipt.after_versions[key] for key in ids)):
        raise ValueError(f"{receipt.adapter} read-back mismatch")


def _check_program(control, resource_ids, receipt):
    actual = {row.resource_id: row.program_version for row in control.read_control(resource_ids)}
    for resource_id in resource_ids:
        expected = receipt.after_versions.get(resource_id)
        if not expected or actual.get(resource_id) != expected:
            raise ValueError(f"PLC read-back mismatch for {resource_id}")


def control_groups(control, resource_ids):
    grouper = getattr(control, "controller_groups", None)
    if grouper is None:
        return tuple((rid,) for rid in resource_ids)
    groups = [tuple(group) for group in grouper(resource_ids) if group]
    seen = {rid for group in groups for rid in group}
    groups.extend((rid,) for rid in resource_ids if rid not in seen)
    return tuple(groups)


def check_partial_project(plan, cert, graph, control):
    check = getattr(control, "validate_partial_project", None)
    if cert.structured_text and check is not None:
        resources = plc_resources(plan, graph)
        versions = set(_expected(plan, "control", resources).values())
        if len(versions) != 1:
            raise ValueError("Shared PLC project requires one version for every member")
        check(versions.pop(), is_unmapped_project)


def _steps(plan, cert, graph, adapters, order_ids):
    allocations, executions = _change_records(plan, graph, track_execution_window=getattr(adapters.execution, "tracks_window", False))
    schedule = adapters.schedule
    execution = adapters.execution
    sched_versions = _expected(plan, "schedule", order_ids)
    exec_versions = _expected(plan, "execution", order_ids)
    sched_prep = getattr(schedule, "prepare_write", None)
    exec_prep = getattr(execution, "prepare_write", None)
    validate_instances = getattr(execution, "validate_instances", None)
    steps = [
        _WriteStep("schedule", "schedule", partial(schedule.write_allocations, allocations, sched_versions),
                   partial(_check_rows, schedule.read_allocations, schedule.read_versions, order_ids,
                           allocations, "allocation_id"),
                   partial(sched_prep, allocations, sched_versions) if sched_prep else None),
        _WriteStep("execution", "execution", partial(execution.write_executions, executions, exec_versions),
                   partial(_check_rows, execution.read_executions, execution.read_versions, order_ids,
                           executions, "execution_id"),
                   partial(exec_prep, executions, exec_versions) if exec_prep else None,
                   partial(validate_instances, executions) if validate_instances else None),
    ]
    if cert.structured_text:
        programs = dict(split_plc_programs(cert.structured_text, plc_resources(plan, graph)))
        control = adapters.control
        ctrl_prep = getattr(control, "prepare_write", None)
        build = cert.st_proof_model.get("build")
        kwargs = {"approved_build": build} if build else {}
        for group in control_groups(control, tuple(programs)):
            versions = set(_expected(plan, "control", group).values())
            if len(versions) != 1:
                raise ValueError(f"Shared PLC controller resources disagree on version: {', '.join(group)}")
            combined = "".join(programs[rid] for rid in group)
            target = group if len(group) > 1 else group[0]
            ver = next(iter(versions))
            steps.append(_WriteStep("control:" + ",".join(group), "control",
                                    partial(control.apply_program, target, combined, ver, **kwargs),
                                    partial(_check_program, control, group),
                                    partial(ctrl_prep, target, combined, ver) if ctrl_prep else None))
    return steps


def _publish_progress(transaction, on_progress):
    if on_progress is None:
        return
    try:
        on_progress({
            "tx_id": transaction.tx_id, "approval_id": transaction.approval_id, "status": transaction.status.value,
            "steps": [
                {"step_id": step.step_id, "adapter": step.adapter, "status": step.status.value, "error": step.error}
                for step in transaction.steps
            ],
        })
    except Exception:
        pass  # Telemetry must not interrupt writes or compensation.


def _record(wal, tx, index, progress, *, event=None, tx_status=None, **changes):
    steps = list(tx.steps)
    steps[index] = replace(steps[index], **changes)
    updated = replace(tx, steps=tuple(steps), status=tx_status or tx.status)
    wal.update(updated, previous=tx, event=event)
    if "status" in changes:
        _publish_progress(updated, progress)
    return updated


def _state(wal, tx, status, progress):
    updated = replace(tx, status=status)
    wal.update(updated, previous=tx)
    _publish_progress(updated, progress)
    return updated


def _compensate(tx, adapters, wal, progress, *, retry=True, reviewed_steps=None, approval_id=None):
    failed = False
    for i in reversed(range(len(tx.steps))):
        step = tx.steps[i]
        if step.status == SagaStatus.ROLLED_BACK:
            continue
        if step.receipt is None or step.status == SagaStatus.RECOVERY_REQUIRED and not retry:
            failed |= step.status == SagaStatus.RECOVERY_REQUIRED
            continue
        port = getattr(adapters, step.adapter)
        review = (reviewed_steps or {}).get(step.step_id)
        intent = inverse(tx, step, review, approval_id or tx.approval_id)
        tx = _record(wal, tx, i, progress, status=SagaStatus.ROLLING_BACK, event=intent)
        try:
            receipt = port.compensate(step.receipt, **({"reviewed": review} if review is not None else {}))
            if not isinstance(receipt, WriteReceipt) or receipt.adapter != step.adapter:
                raise ValueError("No matching compensation receipt")
        except Exception as exc:
            failed = True
            result, partial = classify_failure(exc, port, intent, step.receipt, review)
            stop = result == "unknown"
            tx = _record(wal, tx, i, progress, status=SagaStatus.RECOVERY_REQUIRED, error=str(exc),
                         receipt=partial or step.receipt, event=outcome(intent, result, partial),
                         tx_status=SagaStatus.RECOVERY_REQUIRED if stop else None)
            if stop:
                return tx
        else:
            tx = _record(wal, tx, i, progress, status=SagaStatus.ROLLED_BACK, event=outcome(intent, "restored", receipt))
    return _state(wal, tx, SagaStatus.RECOVERY_REQUIRED if failed else SagaStatus.ROLLED_BACK, progress)


def _error_text(exc):
    return "\n".join((str(exc), *getattr(exc, "__notes__", ())))


def require_recoverable(transaction):
    if transaction.status in (SagaStatus.COMMITTED, SagaStatus.ROLLED_BACK):
        raise ValueError(f"Saga transaction has no pending compensation: {transaction.tx_id}")
    for step in transaction.steps:
        if step.status == SagaStatus.RUNNING and step.receipt is None:
            raise ValueError(f"Write outcome is unknown for {transaction.tx_id}/{step.step_id}")


def recover_saga(transaction, adapters, wal_store, *, on_progress=None, reviewed_steps=None,
                 recovery_approval_id=None) -> SagaTransaction:
    require_recoverable(transaction)
    claimed = wal_store.claim_recovery(transaction, reviewed_steps, recovery_approval_id)
    _publish_progress(claimed, on_progress)
    return _compensate(claimed, adapters, wal_store, on_progress, reviewed_steps=reviewed_steps,
                       approval_id=recovery_approval_id)


def _apply(tx, step, i, graph, adapters, wal, progress, guard=None):
    try:
        prepared = step.prepare() if step.prepare is not None else None
        if guard is not None:
            guard()
        intent = forward(tx, step, prepared, graph)
    except Exception as exc:
        return _record(wal, tx, i, progress, tx_status=SagaStatus.ROLLING_BACK,
                       status=SagaStatus.ROLLED_BACK, error=_error_text(exc))
    tx = _record(wal, tx, i, progress, status=SagaStatus.RUNNING, receipt=prepared, event=intent)
    try:
        receipt = step.write()
        if (not isinstance(receipt, WriteReceipt) or receipt.adapter != step.adapter
                or receipt.before_versions != intent["expected_versions"]
                or set(receipt.after_versions) != set(receipt.before_versions)):
            raise ValueError("No matching dispatch receipt")
    except Exception as exc:
        result, partial = classify_failure(exc, getattr(adapters, step.adapter), intent, prepared)
        return _record(wal, tx, i, progress, error=_error_text(exc), receipt=partial, event=outcome(intent, result, partial),
                       status=SagaStatus.ROLLED_BACK if result == "rejected" else SagaStatus.RECOVERY_REQUIRED,
                       tx_status=SagaStatus.RECOVERY_REQUIRED if result == "unknown" else SagaStatus.ROLLING_BACK)
    tx = _record(wal, tx, i, progress, receipt=receipt, event=outcome(intent, "acknowledged", receipt))
    try:
        step.read_back(receipt)
    except Exception as exc:
        return _record(wal, tx, i, progress, tx_status=SagaStatus.ROLLING_BACK, status=SagaStatus.ROLLING_BACK,
                       error=_error_text(exc))
    return _record(wal, tx, i, progress, status=SagaStatus.COMMITTED)


def execute_saga(tx_id, approval_id, plan, cert, graph, adapters, wal_store: SagaWalStore, *,
                 on_progress=None, coordinator=None) -> SagaTransaction:
    from ._approval_prereq import dispatch_guard
    guard = dispatch_guard(coordinator, tx_id, approval_id, plan, cert, graph, adapters, wal_store)
    if not cert.verified or cert.smt_status != "UNSAT" or cert.plan_id != plan.plan_id or cert.plan_digest != plan_digest(plan):
        raise ValueError("Dispatch requires a verified certificate for the plan")
    order_ids, resource_ids = dispatch_targets(plan, cert)
    check_partial_project(plan, cert, graph, adapters.control)
    steps = _steps(plan, cert, graph, adapters, order_ids)
    transaction = SagaTransaction(tx_id, approval_id, steps=tuple(SagaStepRecord(s.step_id, s.adapter) for s in steps))
    binding = dict(plant_namespace=graph.plant_namespace, snapshot_id=graph.capture_id, plan_id=plan.plan_id,
                   plan_digest=cert.plan_digest, cert_id=cert.cert_id, change_digest=cert.change_digest)
    wal_store.create(transaction, resource_ids, binding=binding)
    for index, step in enumerate(steps):
        if step.preflight is not None:
            try:
                step.preflight()
            except Exception as exc:
                return _record(wal_store, transaction, index, on_progress, tx_status=SagaStatus.ROLLED_BACK,
                               status=SagaStatus.ROLLED_BACK, error=_error_text(exc))
    transaction = _state(wal_store, transaction, SagaStatus.RUNNING, on_progress)
    for index, step in enumerate(steps):
        transaction = _apply(transaction, step, index, graph, adapters, wal_store, on_progress, guard)
        if transaction.status == SagaStatus.RECOVERY_REQUIRED:
            return transaction
        if transaction.status == SagaStatus.ROLLING_BACK:
            return _compensate(transaction, adapters, wal_store, on_progress, retry=False)
    return _state(wal_store, transaction, SagaStatus.COMMITTED, on_progress)
