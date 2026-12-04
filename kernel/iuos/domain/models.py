"""Six-resource and cross-domain plant snapshots."""

from dataclasses import dataclass, field
from enum import StrEnum, auto
from types import MappingProxyType
from typing import Iterable, Mapping

from .planning import PlanningSpec
from .instances import initialize_instance
from .fidelity import ConstraintFidelity
from .capacity import positive_limit
from .canonical import JsonValue, _freeze_payload, sha256_hex, utc_now_iso


class ResourceDimension(StrEnum):
    EQUIPMENT = auto()
    HUMAN = auto()
    MATERIAL = auto()
    ENERGY = auto()
    TIME = auto()
    SPACE = auto()


class OperationalState(StrEnum):
    IDLE = auto()
    RUNNING = auto()
    DEGRADED = auto()
    STOPPED = auto()
    MAINTENANCE = auto()
    LOCKED = auto()


@dataclass(frozen=True, slots=True)
class Resource6RNode:
    resource_id: str
    dimension: ResourceDimension
    role: str
    capabilities: frozenset[str] = field(default_factory=frozenset)
    state: OperationalState = OperationalState.IDLE
    capacity: int = 1
    metrics: Mapping[str, float] = field(default_factory=dict)
    groups: tuple[str, ...] = ()
    unavailable_windows: tuple[tuple[str, str], ...] = ()
    telemetry_required: bool = True
    initial_setup: str = ""
    max_run: int | None = None
    shift_quota: int | None = None

    def __post_init__(self):
        if type(self.capacity) is int and self.capacity == 0:
            # Native calendars historically signal a stopped machine with zero available slots.
            object.__setattr__(self, "capacity", 1)
            object.__setattr__(self, "state", OperationalState.STOPPED)
        positive_limit(self.capacity, "capacity")
        if self.shift_quota is not None:
            positive_limit(self.shift_quota, "shift_quota")
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        object.__setattr__(self, "metrics", MappingProxyType({str(k): float(v) for k, v in self.metrics.items()}))
        object.__setattr__(self, "groups", tuple(self.groups))
        object.__setattr__(self, "unavailable_windows", tuple((str(s), str(e)) for s, e in self.unavailable_windows))

    def is_available(self) -> bool:
        """Report a healthy resource eligible for scheduling."""
        return self.capacity > 0 and self.state in (OperationalState.IDLE, OperationalState.RUNNING)

    def matches_role(self, role: str) -> bool:
        return role == self.role or role == self.resource_id or role in self.groups

    def matches(self, role: str, required_capabilities: Iterable[str]) -> bool:
        return self.is_available() and self.matches_role(role) and self.capabilities.issuperset(required_capabilities)


class IrDialect(StrEnum):
    REQUIREMENT = auto()
    PLAN = auto()
    PROCESS = auto()
    CONTROL = auto()


@dataclass(frozen=True, slots=True)
class SemanticEntity:
    entity_id: str
    dialect: IrDialect
    kind: str
    attributes: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "attributes", _freeze_payload(self.attributes))


@dataclass(frozen=True, slots=True)
class OperationSpec:
    operation_id: str
    name: str
    duration_min: int = 0
    required_roles: tuple[str, ...] = ()
    required_capabilities: frozenset[str] = field(default_factory=frozenset)
    predecessor_ids: tuple[str, ...] = ()
    parameters: Mapping[str, JsonValue] = field(default_factory=dict)

    duration_s: int = 0
    min_lag_s: int = 0
    operation_instance_id: str = ""
    unit_id: str = ""
    visit_index: int = 1
    route_version: str = ""

    @property
    def processing_s(self):
        return self.duration_s or self.duration_min * 60

    def __post_init__(self):
        initialize_instance(self)
        object.__setattr__(self, "required_roles", tuple(self.required_roles))
        object.__setattr__(self, "required_capabilities", frozenset(self.required_capabilities))
        object.__setattr__(self, "predecessor_ids", tuple(self.predecessor_ids))
        object.__setattr__(self, "parameters", _freeze_payload(self.parameters))


OperationInstanceSpec = OperationSpec


@dataclass(frozen=True, slots=True)
class WorkOrder:
    order_id: str
    item_id: str
    quantity: int
    process_id: str
    due_at: str
    priority: int = 0
    due_minutes: int = 0
    external_id: str = ""
    due_s: int | None = None
    tardiness_weight: int = 1
    process_instance_id: str = ""

    @property
    def process_key(self):
        return self.process_instance_id or self.process_id


@dataclass(frozen=True, slots=True)
class ProcessSpec:
    process_id: str
    version: str
    operations: tuple[OperationSpec, ...]
    parameters: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "operations", tuple(self.operations))
        object.__setattr__(self, "parameters", _freeze_payload(self.parameters))


@dataclass(frozen=True, slots=True)
class ScheduleAllocation:
    allocation_id: str
    order_id: str
    operation_id: str
    resource_ids: tuple[str, ...]
    starts_at: str
    ends_at: str
    start_min: int = 0
    end_min: int = 0
    quantity: int | None = None
    operation_instance_id: str = ""
    unit_id: str = ""
    visit_index: int = 1
    route_version: str = ""

    def __post_init__(self):
        initialize_instance(self)
        object.__setattr__(self, "resource_ids", tuple(self.resource_ids))


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
    execution_id: str
    order_id: str
    operation_id: str
    state: str
    completed_quantity: int = 0
    resource_id: str = ""
    process_version: str = ""
    starts_at: str = ""
    ends_at: str = ""
    unit_id: str = ""
    actual_starts_at: str = ""
    actual_ends_at: str = ""
    operation_instance_id: str = ""
    visit_index: int = 1
    route_version: str = ""

    def __post_init__(self):
        initialize_instance(self)

    def assignment_locked(self) -> bool:
        return self.state != "scheduled" or self.completed_quantity > 0


@dataclass(frozen=True, slots=True)
class TelemetrySample:
    resource_id: str
    observed_at: str
    state: OperationalState
    measurements: Mapping[str, JsonValue] = field(default_factory=dict)
    poll_stale_seconds: float | None = None

    def __post_init__(self):
        object.__setattr__(self, "measurements", _freeze_payload(self.measurements))


@dataclass(frozen=True, slots=True)
class ControlSnapshot:
    resource_id: str
    program_version: str
    observed_at: str
    registers: Mapping[str, int] = field(default_factory=dict)
    project_resources: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "registers", MappingProxyType(dict(self.registers)))
        object.__setattr__(self, "project_resources", tuple(self.project_resources))


@dataclass(frozen=True, slots=True)
class SemanticGraph(ConstraintFidelity):
    plant_namespace: str
    resources: Mapping[str, Resource6RNode] = field(default_factory=dict)
    native_resource_states: Mapping[str, OperationalState] = field(default_factory=dict, kw_only=True)
    entities: Mapping[str, SemanticEntity] = field(default_factory=dict)
    orders: Mapping[str, WorkOrder] = field(default_factory=dict)
    processes: Mapping[str, ProcessSpec] = field(default_factory=dict)
    schedules: Mapping[str, ScheduleAllocation] = field(default_factory=dict)
    executions: Mapping[str, ExecutionRecord] = field(default_factory=dict)
    telemetry: tuple[TelemetrySample, ...] = ()
    control: Mapping[str, ControlSnapshot] = field(default_factory=dict)
    constraints: tuple[Mapping[str, JsonValue], ...] = ()
    version_tokens: Mapping[str, str] = field(default_factory=dict)
    synced_at: str = field(default_factory=utc_now_iso)
    planning: PlanningSpec = field(default_factory=PlanningSpec, kw_only=True)
    shared_executions: tuple[ExecutionRecord, ...] = field(default=(), kw_only=True)
    snapshot_id: str | None = field(default=None, kw_only=True)
    consistency: str | None = field(default=None, kw_only=True)
    buffers: tuple[Mapping[str, JsonValue], ...] = field(default=(), kw_only=True)
    material_requirements: tuple[Mapping[str, JsonValue], ...] = field(default=(), kw_only=True)
    material_supplies: tuple[Mapping[str, JsonValue], ...] = field(default=(), kw_only=True)
    units: tuple[Mapping[str, JsonValue], ...] = field(default=(), kw_only=True)
    assemblies: tuple[Mapping[str, JsonValue], ...] = field(default=(), kw_only=True)
    flow_rules: Mapping[str, JsonValue] = field(default_factory=dict, kw_only=True)
    legacy_migrations: tuple[str, ...] = field(default=(), kw_only=True)

    @property
    def capture_id(self):
        if self.snapshot_id is not None:
            return self.snapshot_id
        return "native:" + sha256_hex((self.plant_namespace, self.synced_at, self.version_tokens))

    def __post_init__(self):
        ConstraintFidelity.__post_init__(self)
        object.__setattr__(self, "legacy_migrations", tuple(self.legacy_migrations))
        if self.snapshot_id is not None or self.consistency is not None:
            if (not isinstance(self.snapshot_id, str) or not self.snapshot_id.strip()
                    or self.consistency not in ("revision_checked", "unverified")):
                raise ValueError("A standard snapshot requires its ID and consistency classification")
        for name in ("resources", "native_resource_states", "entities", "orders", "processes", "schedules",
                     "executions", "control", "version_tokens"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        object.__setattr__(self, "telemetry", tuple(self.telemetry))
        object.__setattr__(self, "shared_executions", tuple(self.shared_executions))
        for name in ("constraints", "buffers", "material_requirements", "material_supplies", "units", "assemblies"):
            object.__setattr__(self, name, _freeze_payload(tuple(getattr(self, name))))
        object.__setattr__(self, "flow_rules", _freeze_payload(self.flow_rules))
