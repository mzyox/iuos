"""Domain entities and invariants."""

from .canonical import JsonValue, canonical_json, sha256_hex, utc_now_iso
from .fidelity import FidelityError
from .solver_status import SolverStatus
from .models import (
    ControlSnapshot, ExecutionRecord, IrDialect, OperationalState, OperationInstanceSpec, OperationSpec,
    ProcessSpec, Resource6RNode, ResourceDimension, ScheduleAllocation, SemanticEntity,
    SemanticGraph, TelemetrySample, WorkOrder,
)
from .planning import InterStageBuffer, MaterialDemand, MaterialSupply, PlanningSpec, TimePhasedMaterials
from .workflow import (
    AdapterHealth, ApprovalStatus, ApprovalTicket, AuditEntry, CandidatePlan, LeaseGrant,
    SagaStatus, SagaStepRecord, SagaTransaction, ScheduledOperation, VerificationCertificate,
    WriteReceipt,
)

__all__ = [
    "InterStageBuffer", "MaterialDemand", "MaterialSupply", "PlanningSpec", "TimePhasedMaterials",
    "AdapterHealth", "ApprovalStatus", "ApprovalTicket", "AuditEntry", "CandidatePlan",
    "ControlSnapshot", "ExecutionRecord", "IrDialect", "JsonValue", "LeaseGrant",
    "OperationalState", "OperationSpec", "OperationInstanceSpec", "ProcessSpec", "Resource6RNode", "ResourceDimension",
    "SagaStatus", "SagaStepRecord", "SagaTransaction", "ScheduleAllocation", "ScheduledOperation",
    "SemanticEntity", "SemanticGraph", "TelemetrySample", "VerificationCertificate", "WorkOrder",
    "FidelityError", "SolverStatus", "WriteReceipt", "canonical_json", "sha256_hex", "utc_now_iso",
]
