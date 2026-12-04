"""Industrial adapter boundaries for planning, execution, stock and control."""

from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence

from iuos.domain import (
    AdapterHealth, ControlSnapshot, ExecutionRecord, ProcessSpec, Resource6RNode,
    ScheduleAllocation, TelemetrySample, TimePhasedMaterials, WorkOrder, WriteReceipt,
)


class OrderPort(Protocol):
    def health(self) -> AdapterHealth: ...

    def read_orders(self, order_ids: Sequence[str] | None = None) -> tuple[WorkOrder, ...]: ...

    def read_versions(self, order_ids: Sequence[str]) -> Mapping[str, str]: ...

    def read_snapshot(self, order_ids: Sequence[str] | None = None) -> tuple[tuple[WorkOrder, ...], Mapping[str, str]]: ...


class InventoryPort(Protocol):
    """Controlled inventory net of external holds, plus remaining receipts on the shift clock."""

    def health(self) -> AdapterHealth: ...

    def read_snapshot(self, orders: Mapping[str, WorkOrder], processes: Mapping[str, ProcessSpec],
                      executions: Mapping[str, ExecutionRecord], shift_started_at: str, plant_timezone: str
                      ) -> tuple[TimePhasedMaterials, Mapping[str, str]]: ...

    def read_versions(self, orders: Mapping[str, WorkOrder], processes: Mapping[str, ProcessSpec],
                      executions: Mapping[str, ExecutionRecord], shift_started_at: str, plant_timezone: str
                      ) -> Mapping[str, str]: ...


class ProcessPort(Protocol):
    def health(self) -> AdapterHealth: ...

    def read_processes(self, process_ids: Sequence[str] | None = None) -> tuple[ProcessSpec, ...]: ...


class SchedulePort(Protocol):
    def read_snapshot(self, order_ids: Sequence[str]) -> tuple[tuple[ScheduleAllocation, ...], Mapping[str, str]]:
        """Return plant occupancy plus scoped revisions in one batch. Empty scope performs no I/O."""
        ...

    def recovery_preview(self, receipt: WriteReceipt) -> Mapping: ...

    def health(self) -> AdapterHealth: ...

    def read_resources(self, resource_ids: Sequence[str] | None = None) -> tuple[Resource6RNode, ...]: ...

    def read_allocations(self, order_ids: Sequence[str] | None = None) -> tuple[ScheduleAllocation, ...]: ...

    def read_versions(self, order_ids: Sequence[str]) -> Mapping[str, str]: ...

    def write_allocations(
        self, allocations: Sequence[ScheduleAllocation], expected_versions: Mapping[str, str],
    ) -> WriteReceipt: ...

    def compensate(self, receipt: WriteReceipt) -> WriteReceipt: ...


class ExecutionPort(Protocol):
    def read_snapshot(self, order_ids: Sequence[str]) -> tuple[tuple[ExecutionRecord, ...], Mapping[str, str]]:
        """Return plant occupancy plus scoped revisions in one batch. Empty scope performs no I/O."""
        ...

    def recovery_preview(self, receipt: WriteReceipt) -> Mapping: ...

    def health(self) -> AdapterHealth: ...

    def read_executions(self, order_ids: Sequence[str] | None = None) -> tuple[ExecutionRecord, ...]: ...

    def read_versions(self, order_ids: Sequence[str]) -> Mapping[str, str]: ...

    def write_executions(
        self, records: Sequence[ExecutionRecord], expected_versions: Mapping[str, str],
    ) -> WriteReceipt: ...

    def compensate(self, receipt: WriteReceipt) -> WriteReceipt: ...


class TelemetryPort(Protocol):
    def health(self) -> AdapterHealth: ...

    def read_telemetry(self, resource_ids: Sequence[str] | None = None) -> tuple[TelemetrySample, ...]: ...


class ControlPort(Protocol):
    def health(self) -> AdapterHealth: ...

    def read_control(self, resource_ids: Sequence[str] | None = None) -> tuple[ControlSnapshot, ...]: ...

    def apply_program(self, resource_id: str | tuple[str, ...], structured_text: str,
                      expected_version: str) -> WriteReceipt: ...

    def compensate(self, receipt: WriteReceipt) -> WriteReceipt: ...


@dataclass(frozen=True, slots=True)
class AdapterBundle:
    order: OrderPort
    process: ProcessPort
    schedule: SchedulePort
    execution: ExecutionPort
    telemetry: TelemetryPort | None
    control: ControlPort | None
    inventory: InventoryPort | None = None
