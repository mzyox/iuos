"""Immutable, shift-relative planning inputs shared by the scheduling strategies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping

from .canonical import JsonValue, _freeze_payload

if TYPE_CHECKING:
    from .flow import FlowSpec


@dataclass(frozen=True, slots=True)
class InterStageBuffer:
    buffer_id: str
    upstream: str
    downstream: str
    capacity: int
    initial_occupancy: int = 0
    min_lag_s: int = 0
    intake_window_s: int = 0
    intake_limit: int = 0
    kind: str = ""
    resequence_policy: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "resequence_policy", _freeze_payload(self.resequence_policy))

    @property
    def buffer_capacity(self):
        return self.capacity


@dataclass(frozen=True, slots=True)
class MaterialDemand:
    order_id: str
    operation_id: str
    item: str
    quantity: int
    warehouse: str = ""
    consume_at: str = "start"
    allowed_warehouse_ids: tuple[str, ...] = ()
    option_code: str = ""
    demand_id: str = ""
    requires_warehouse_lock: bool = False

    def __post_init__(self):
        object.__setattr__(self, "allowed_warehouse_ids", tuple(sorted(self.allowed_warehouse_ids)))


@dataclass(frozen=True, slots=True)
class MaterialSupply:
    id: str
    item: str
    available_s: int
    quantity: int
    source_doc: str = ""
    warehouse: str = ""
    warehouse_id: str = ""
    order_id: str = ""
    operation_id: str = ""
    requires_warehouse_lock: bool = False


@dataclass(frozen=True, slots=True)
class TimePhasedMaterials:
    requirements: tuple[MaterialDemand, ...] = ()
    supplies: tuple[MaterialSupply, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "requirements", tuple(self.requirements))
        object.__setattr__(self, "supplies", tuple(self.supplies))


@dataclass(frozen=True, slots=True)
class PlanningSpec:
    shift_started_at: str = ""
    plant_timezone: str = "UTC"
    horizon_s: int = 0
    inter_stage_buffers: tuple[InterStageBuffer, ...] = ()
    time_phased_materials: TimePhasedMaterials = field(default_factory=TimePhasedMaterials)
    flow: FlowSpec | None = None
    wall_clock_bound: bool = False

    def __post_init__(self):
        object.__setattr__(self, "inter_stage_buffers", tuple(self.inter_stage_buffers))
