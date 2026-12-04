"""Planning, approval, saga, and Ring-0 records."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum, auto
from types import MappingProxyType
from typing import Mapping

from .canonical import JsonValue, _freeze_payload, utc_now_iso
from .fidelity import ConstraintFidelity
from .solver_status import SolverStatus
from .instances import initialize_instance


@dataclass(frozen=True, slots=True)
class ScheduledOperation:
    order_id: str
    operation_id: str
    resource_ids: tuple[str, ...]
    starts_at: str
    ends_at: str
    start_min: int = 0
    end_min: int = 0
    duration_min: int = 0
    quantity: int | None = None
    duration_s: int = 0
    unit_id: str = ""
    start_s: int | None = None
    end_s: int | None = None
    operation_instance_id: str = ""
    visit_index: int = 1
    route_version: str = ""

    def __post_init__(self):
        initialize_instance(self)
        object.__setattr__(self, "resource_ids", tuple(self.resource_ids))


@dataclass(frozen=True, slots=True)
class CandidatePlan(ConstraintFidelity):
    plan_id: str
    plant_namespace: str
    operations: tuple[ScheduledOperation, ...]
    version_tokens: Mapping[str, str]
    objective: str
    created_at: str = field(default_factory=utc_now_iso)
    feasible: bool = True
    makespan_min: int = 0
    objective_score: float = 0.0
    disabled_resources: tuple[str, ...] = ()
    rejected_candidates: Mapping[str, str] = field(default_factory=dict)
    plant_timezone: str = "UTC"
    shift_start: str = "08:00"
    wall_clock_bound: bool = True
    as_of: str | None = None
    order_ids: tuple[str, ...] = ()
    shift_started_at: str = ""
    horizon_s: int = 0
    makespan_s: int = 0
    strategy_id: str = ""
    covered_constraints: tuple[str, ...] = ()
    status: str = SolverStatus.FEASIBLE
    solver_seconds: float = 0.0
    total_cost: int = 0
    flow_result: Mapping[str, JsonValue] = field(default_factory=dict)
    allow_tardiness: bool = False
    tardiness_s: Mapping[str, int] = field(default_factory=dict)
    total_tardiness_s: int = 0
    ad_hoc_unavailable_windows: tuple[Mapping[str, str], ...] = ()
    material_shortages: tuple[Mapping[str, JsonValue], ...] = ()
    infeasibility_explanation: Mapping[str, JsonValue] = field(default_factory=dict)
    critical_thresholds: tuple[Mapping[str, JsonValue], ...] = ()
    snapshot_id: str | None = None
    consistency: str | None = None
    dispatch_executable: bool = True
    pending_external_actions: tuple[Mapping[str, JsonValue], ...] = ()
    material_lot_allocations: tuple[Mapping[str, JsonValue], ...] = ()
    assembly_rebindings: tuple[Mapping[str, JsonValue], ...] = ()
    freeze_horizon_s: int = 0
    has_baseline: bool = False
    baseline_plan_id: str | None = None
    baseline_operations: tuple[ScheduledOperation, ...] = ()
    frozen_violations_count: int = 0
    frozen_violation_details: tuple[Mapping[str, JsonValue], ...] = ()
    lexicographic_stages: tuple[Mapping[str, JsonValue], ...] = ()
    stability_metrics: Mapping[str, JsonValue] = field(default_factory=dict)
    solver_quality: Mapping[str, JsonValue] = field(default_factory=dict)
    perturbation_weights: tuple[int, int, int] = (1, 1, 1)
    retention_tolerance_s: int = 0
    stability_scope_all: bool = False
    planning_cut_at: str = ""
    search_telemetry: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self):
        ConstraintFidelity.__post_init__(self)
        object.__setattr__(self, "pending_external_actions", _freeze_payload(tuple(self.pending_external_actions)))
        object.__setattr__(self, "operations", tuple(self.operations))
        object.__setattr__(self, "version_tokens", MappingProxyType(dict(self.version_tokens)))
        for name in ("order_ids", "covered_constraints", "flow_result", "tardiness_s", "ad_hoc_unavailable_windows",
                     "material_shortages", "infeasibility_explanation", "critical_thresholds", "material_lot_allocations",
                     "assembly_rebindings", "baseline_operations", "frozen_violation_details", "lexicographic_stages",
                     "stability_metrics", "solver_quality", "perturbation_weights", "search_telemetry"):
            object.__setattr__(self, name, _freeze_payload(getattr(self, name)))
        object.__setattr__(self, "disabled_resources", tuple(self.disabled_resources))
        object.__setattr__(self, "rejected_candidates", MappingProxyType(dict(self.rejected_candidates)))


@dataclass(frozen=True, slots=True)
class VerificationCertificate(ConstraintFidelity):
    cert_id: str
    plan_id: str
    plan_digest: str
    change_digest: str
    verified_at: str = field(default_factory=utc_now_iso)
    verified: bool = True
    smt_status: str = "UNSAT"
    checked_invariants: tuple[str, ...] = ()
    counterexample: Mapping[str, JsonValue] | None = None
    structured_text: str = ""
    st_sha256: str = ""
    st_interlocks_proved: bool = False
    standby_resources: tuple[str, ...] = ()

    strategy_id: str = ""
    covered_constraints: tuple[str, ...] = ()
    violations: tuple[JsonValue, ...] = ()
    materials: Mapping[str, JsonValue] = field(default_factory=dict)
    as_of: str | None = None
    st_proof_model: Mapping[str, JsonValue] = field(default_factory=dict)
    snapshot_id: str | None = None
    consistency: str | None = None

    def __post_init__(self):
        ConstraintFidelity.__post_init__(self)
        for name in ("violations", "materials", "covered_constraints", "st_proof_model"):
            object.__setattr__(self, name, _freeze_payload(getattr(self, name)))
        object.__setattr__(self, "checked_invariants", tuple(self.checked_invariants))
        object.__setattr__(self, "standby_resources", tuple(self.standby_resources))
        if self.counterexample is not None:
            object.__setattr__(self, "counterexample", _freeze_payload(self.counterexample))


class ApprovalStatus(StrEnum):
    PENDING = auto()
    DISPATCHING = auto()
    COMMITTED = auto()
    REJECTED = auto()
    ROLLED_BACK = auto()
    RECOVERY_REQUIRED = auto()
    EXPIRED = auto()


@dataclass(frozen=True, slots=True)
class ApprovalTicket:
    approval_id: str
    plan_id: str
    cert_id: str
    change_digest: str
    expires_at_unix: int
    reason: str = ""
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: str = field(default_factory=utc_now_iso)
    tx_id: str | None = None
    epoch: int = 0
    decision_note: str = ""
    receipts: tuple[WriteReceipt, ...] = ()
    operations: tuple[ScheduledOperation, ...] = ()
    makespan_min: int = 0
    structured_text: str = ""
    standby_resources: tuple[str, ...] = ()
    control_reconciliation: Mapping[str, JsonValue] = field(default_factory=dict)
    record_reconciliation: Mapping[str, JsonValue] = field(default_factory=dict)
    plant_timezone: str = ""
    ad_hoc_unavailable_windows: tuple[Mapping[str, str], ...] = ()
    tardiness_s: Mapping[str, int] = field(default_factory=dict)
    total_tardiness_s: int = 0
    allow_tardiness: bool = False
    makespan_s: int = 0
    snapshot_id: str | None = None
    consistency: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "ad_hoc_unavailable_windows", _freeze_payload(self.ad_hoc_unavailable_windows))
        object.__setattr__(self, "tardiness_s", _freeze_payload(self.tardiness_s))
        object.__setattr__(self, "receipts", tuple(self.receipts))
        object.__setattr__(self, "control_reconciliation", _freeze_payload(self.control_reconciliation))
        object.__setattr__(self, "record_reconciliation", _freeze_payload(self.record_reconciliation))
        object.__setattr__(self, "standby_resources", tuple(self.standby_resources))
        object.__setattr__(self, "operations", tuple(self.operations))


class SagaStatus(StrEnum):
    PENDING = auto()
    RUNNING = auto()
    COMMITTED = auto()
    ROLLING_BACK = auto()
    ROLLED_BACK = auto()
    RECOVERY_REQUIRED = auto()


@dataclass(frozen=True, slots=True)
class WriteReceipt:
    adapter: str
    before_versions: Mapping[str, str]
    after_versions: Mapping[str, str]
    compensation: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "before_versions", MappingProxyType(dict(self.before_versions)))
        object.__setattr__(self, "after_versions", MappingProxyType(dict(self.after_versions)))
        object.__setattr__(self, "compensation", _freeze_payload(self.compensation))


@dataclass(frozen=True, slots=True)
class SagaStepRecord:
    step_id: str
    adapter: str
    status: SagaStatus = SagaStatus.PENDING
    receipt: WriteReceipt | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SagaTransaction:
    tx_id: str
    approval_id: str
    status: SagaStatus = SagaStatus.PENDING
    steps: tuple[SagaStepRecord, ...] = ()
    created_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self):
        object.__setattr__(self, "steps", tuple(self.steps))


@dataclass(frozen=True, slots=True)
class AuditEntry:
    seq: int
    timestamp: str
    actor: str
    action: str
    subject_id: str
    payload_digest: str
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True, slots=True)
class LeaseGrant:
    holder_id: str
    epoch: int
    resource_ids: tuple[str, ...]
    expires_at_unix: int | None

    def __post_init__(self):
        object.__setattr__(self, "resource_ids", tuple(self.resource_ids))


@dataclass(frozen=True, slots=True)
class AdapterHealth:
    ready: bool
    detail: str = ""
    checked_at: str = field(default_factory=utc_now_iso)
