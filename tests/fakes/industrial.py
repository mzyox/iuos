"""In-memory adapter ports with deterministic fixtures and injectable faults."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
import json
from unittest.mock import patch

from iuos.domain import (
    AdapterHealth, ControlSnapshot, ExecutionRecord, OperationalState, OperationSpec, ProcessSpec,
    Resource6RNode, ResourceDimension, ScheduleAllocation, SemanticGraph, TelemetrySample, WorkOrder, WriteReceipt,
    canonical_json, utc_now_iso,
)
from iuos.ports import AdapterBundle
from iuos.adapters import OptimisticLockError, ReadBackMismatchError
from iuos.domain import sha256_hex


@contextmanager
def snapshots_at_shift_start():
    """Keep graph and approval clocks aligned at a shift still valid for native Ring-0."""
    now = datetime.now(UTC)
    shift = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if shift < now:
        shift += timedelta(days=1)
    with patch("iuos.engine.graph_sync.SemanticGraph", partial(SemanticGraph, synced_at=shift.isoformat())), \
            patch("iuos.engine.approval.time", return_value=shift.timestamp()):
        yield shift


def _select(items, ids, key):
    allowed = set(ids) if ids is not None else None
    return tuple(item for item in items if allowed is None or getattr(item, key) in allowed)


class _Healthy:
    def health(self):
        return AdapterHealth(getattr(self, "online", True))


class FakeOrderPort(_Healthy):
    def __init__(self, orders):
        self.orders = {order.order_id: order for order in orders}

    def read_orders(self, order_ids=None):
        return _select(self.orders.values(), order_ids, "order_id")


    def read_snapshot(self, order_ids=None):
        orders = self.read_orders(order_ids)
        return orders, {row.order_id: sha256_hex(row) for row in orders}

    def read_versions(self, order_ids):
        return self.read_snapshot(order_ids)[1]


class FakeProcessPort(_Healthy):
    def __init__(self, processes):
        self.processes = {process.process_id: process for process in processes}

    def read_processes(self, process_ids=None):
        return _select(self.processes.values(), process_ids, "process_id")


class FakeTelemetryPort(_Healthy):
    def __init__(self, samples):
        self.samples = {sample.resource_id: sample for sample in samples}

    def read_telemetry(self, resource_ids=None):
        return _select(self.samples.values(), resource_ids, "resource_id")


class _Writable(_Healthy):
    def __init__(self, name, events):
        self.name = name
        self.events = events if events is not None else []
        self.conflict = False
        self.fail_write = False
        self.mismatch_readback = False
        self.fail_compensation = False
        self._hidden = set()

    def _begin_write(self, before, expected):
        if before != expected:
            raise OptimisticLockError(f"{self.name} optimistic lock conflict")
        self.events.append(f"{self.name}.write")
        if self.conflict:
            raise OptimisticLockError(f"{self.name} optimistic lock conflict")
        if self.fail_write:
            raise RuntimeError(f"{self.name} write failure")

    def _begin_compensation(self, current, receipt):
        self.events.append(f"{self.name}.compensate")
        if self.fail_compensation or current != receipt.after_versions:
            raise RuntimeError(f"{self.name} compensation failure")


class _BatchPort(_Writable):
    def __init__(self, name, records, id_field, record_type, events):
        super().__init__(name, events)
        self.id_field = id_field
        self.record_type = record_type
        self.records = {getattr(row, id_field): row for row in records}
        self.versions = {}

    def read_versions(self, order_ids):
        result = {}
        for key in order_ids:
            records = {k: r for k, r in self.records.items() if r.order_id == key}
            revision = self.versions.get(key, 0)
            result[key] = sha256_hex((revision, records)) if records else str(revision)
        return result

    def read_snapshot(self, order_ids):
        if not order_ids:
            return (), {}
        return self._read(None), self.read_versions(order_ids)

    def _read(self, order_ids):
        if order_ids is not None and not order_ids:
            return ()
        self.events.append(f"{self.name}.read")
        return _select((row for key, row in self.records.items() if key not in self._hidden), order_ids, "order_id")

    def _bump(self, ids):
        for key in ids:
            self.versions[key] = self.versions.get(key, 0) + 1
        return self.read_versions(ids)

    def _write(self, records, expected):
        ids = sorted({row.order_id for row in records})
        before = self.read_versions(ids)
        self._begin_write(before, expected)
        changes = {getattr(row, self.id_field): row for row in records}
        previous = {key: self.records.get(key) for key in changes}
        for key, value in changes.items():
            self.records[key] = value
        if self.mismatch_readback:
            for key, prior in reversed(tuple(previous.items())):
                if prior is None:
                    self.records.pop(key, None)
                else:
                    self.records[key] = prior
            raise ReadBackMismatchError("Batch read-back mismatch")
        return WriteReceipt(self.name, before, self._bump(ids), json.loads(canonical_json(previous)))

    def recovery_preview(self, receipt):
        versions = self.read_versions(receipt.after_versions)
        return {key: dict(current=json.loads(canonical_json(self.records.get(key))),
                          restore=prior, revision=versions.get(self.records[key].order_id) if key in self.records else None)
                for key, prior in receipt.compensation.items()}

    def compensate(self, receipt, *, reviewed=None):
        before = self.read_versions(receipt.after_versions)
        if all(canonical_json(self.records.get(key)) == canonical_json(value)
               for key, value in receipt.compensation.items()):
            return WriteReceipt(self.name, before, before)
        if reviewed is not None:
            if canonical_json(reviewed) != canonical_json(self.recovery_preview(receipt)):
                raise OptimisticLockError("Review no longer matches")
        elif before != receipt.after_versions:
            raise OptimisticLockError("Record changed before compensation")
        self.events.append(f"{self.name}.compensate")
        if self.fail_compensation:
            raise RuntimeError(f"{self.name} compensation failure")
        for key, previous in receipt.compensation.items():
            if previous is None:
                self.records.pop(key, None)
            else:
                self.records[key] = self.record_type(**previous)
            self._hidden.discard(key)
        return WriteReceipt(self.name, before, self._bump(before))


class FakeSchedulePort(_BatchPort):
    def __init__(self, resources, allocations=(), events=None):
        super().__init__("schedule", allocations, "allocation_id", ScheduleAllocation, events)
        self.resources = {resource.resource_id: resource for resource in resources}

    def read_resources(self, resource_ids=None):
        return _select(self.resources.values(), resource_ids, "resource_id")

    def read_allocations(self, order_ids=None):
        return self._read(order_ids)

    def write_allocations(self, allocations, expected_versions):
        return self._write(allocations, expected_versions)


class FakeExecutionPort(_BatchPort):
    def __init__(self, records=(), events=None):
        super().__init__("execution", records, "execution_id", ExecutionRecord, events)

    def read_executions(self, order_ids=None):
        return self._read(order_ids)

    def transition_execution(self, execution_id, action, *, occurred_at=None, completed_quantity=None, expected_record=None):
        from iuos.domain.execution import transitioned_record

        previous = self.records[execution_id]
        if expected_record is not None and expected_record != previous:
            raise ValueError("执行记录已变化。")
        updated = transitioned_record(previous, action, occurred_at=occurred_at, completed_quantity=completed_quantity)
        self._write((updated,), self.read_versions((previous.order_id,)))
        return updated

    def write_executions(self, records, expected_versions):
        return self._write(records, expected_versions)


class FakeControlPort(_Writable):
    def __init__(self, snapshots, events=None):
        super().__init__("control", events)
        self.snapshots = {row.resource_id: row for row in snapshots}
        self.programs = {}

    def read_control(self, resource_ids=None):
        self.events.append("control.read")
        return _select((row for key, row in self.snapshots.items() if key not in self._hidden), resource_ids, "resource_id")

    def apply_program(self, resource_id, structured_text, expected_version):
        previous = self.snapshots[resource_id]
        before = {resource_id: previous.program_version}
        self._begin_write(before, {resource_id: expected_version})
        version = sha256(structured_text.encode("utf-8")).hexdigest()
        saved = {"snapshot": json.loads(canonical_json(previous)), "source": self.programs.get(resource_id)}
        self.programs[resource_id] = structured_text
        self.snapshots[resource_id] = ControlSnapshot(resource_id, version, utc_now_iso(), previous.registers)
        if self.mismatch_readback:
            self._hidden.add(resource_id)
        return WriteReceipt(self.name, before, {resource_id: version}, saved)

    def compensate(self, receipt):
        resource_id, = receipt.after_versions
        before = {resource_id: self.snapshots[resource_id].program_version}
        self._begin_compensation(before, receipt)
        previous = ControlSnapshot(**receipt.compensation["snapshot"])
        source = receipt.compensation["source"]
        if source is None:
            self.programs.pop(resource_id, None)
        else:
            self.programs[resource_id] = source
        self.snapshots[resource_id] = previous
        self._hidden.discard(resource_id)
        return WriteReceipt(self.name, before, {resource_id: previous.program_version})


@dataclass(frozen=True, slots=True)
class FakeAdapterBundle(AdapterBundle):
    order: FakeOrderPort
    process: FakeProcessPort
    schedule: FakeSchedulePort
    execution: FakeExecutionPort
    telemetry: FakeTelemetryPort
    control: FakeControlPort


def build_fake_bundle(*, orders=None, processes=None, resources=None, allocations=(), executions=(), telemetry=None,
                      control=None) -> FakeAdapterBundle:
    events = []
    if orders is None:
        orders = [WorkOrder(key, "PART-A", 1, "PROC-A", "", due_minutes=90) for key in ("ORD-A", "ORD-B")]
    if processes is None:
        processes = [ProcessSpec("PROC-A", "v2", (
            OperationSpec("cut", "Cut", 20, ("cutting",), {"precision"}, parameters={"FeedRate": 55.0}),
            OperationSpec("inspect", "Inspect", 10, ("inspection",), {"measure"}, ("cut",)),
        ), {"BatchSize": 1})]
    if resources is None:
        resources = [
            Resource6RNode("M1", ResourceDimension.EQUIPMENT, "cutting", {"precision"}, metrics={"power_kw": 3}),
            Resource6RNode("M2", ResourceDimension.EQUIPMENT, "cutting", {"rough"}),
            Resource6RNode("M3", ResourceDimension.EQUIPMENT, "inspection", {"measure"}),
        ]
    resources = tuple(resources)
    stamp = utc_now_iso()
    if telemetry is None:
        telemetry = [TelemetrySample(r.resource_id, stamp, OperationalState.IDLE, {"spindle_temp_c": 35}) for r in resources]
    if control is None:
        control = [ControlSnapshot(r.resource_id, "v2", stamp) for r in resources if r.dimension == ResourceDimension.EQUIPMENT]
    return FakeAdapterBundle(FakeOrderPort(orders), FakeProcessPort(processes),
                             FakeSchedulePort(resources, allocations, events), FakeExecutionPort(executions, events),
                             FakeTelemetryPort(telemetry), FakeControlPort(control, events))
