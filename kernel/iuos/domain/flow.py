"""Immutable scheduling primitives and projections for multi-stage unit flows."""

from dataclasses import dataclass, field
from typing import Mapping

from .shift_time import local_shift_start
from .capacity import positive_limit
from .canonical import JsonValue, _freeze_payload, _normalize


@dataclass(frozen=True, slots=True)
class FlowUnit:
    id: str
    order: str
    route: tuple[str, ...]
    attributes: Mapping[str, str]
    options: tuple[str, ...]
    operation_instances: tuple[Mapping[str, JsonValue], ...] = ()
    operation_constraints: tuple[Mapping[str, JsonValue], ...] = ()
    status: str = "normal"
    current_position: Mapping[str, JsonValue] | None = None
    unit_kind: str = "primary"
    parent_unit_id: str | None = None

    def __post_init__(self):
        if self.operation_constraints and len(self.operation_constraints) != len(self.route):
            raise ValueError("Flow operation constraints must align with the unit route")
        for name in ("route", "attributes", "options", "operation_instances", "operation_constraints", "current_position"):
            object.__setattr__(self, name, _freeze_payload(getattr(self, name)))


@dataclass(frozen=True, slots=True)
class FlowLine:
    stage: str
    cycle_s: int
    capacity: int = 1
    initial_setup: str = ""
    capabilities: tuple[str, ...] = ()
    max_run: int | None = None
    shift_quota: int | None = None
    groups: tuple[str, ...] = ()

    def __post_init__(self):
        positive_limit(self.capacity, "capacity")
        if self.shift_quota is not None:
            positive_limit(self.shift_quota, "shift_quota")
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        object.__setattr__(self, "groups", tuple(self.groups))


@dataclass(frozen=True, slots=True)
class SetupChange:
    seconds: int
    cost: int


@dataclass(frozen=True, slots=True)
class RunBounds:
    minimum: int
    maximum: int


@dataclass(frozen=True, slots=True)
class WindowCap:
    option: str
    window: int
    limit: int


@dataclass(frozen=True, slots=True)
class FlowBuffer:
    upstream: str
    downstream: str
    min_lag_s: int
    capacity: int
    opening: int
    intake_window_s: int = 0
    intake_limit: int = 0
    single_slot_fifo: bool = False
    kind: str = ""
    resequence_policy: Mapping[str, JsonValue] = field(default_factory=dict)
    opening_entries_s: Mapping[str, int | None] = field(default_factory=dict)
    upstream_ids: tuple[str, ...] = ()
    downstream_ids: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "resequence_policy", _freeze_payload(self.resequence_policy))
        object.__setattr__(self, "opening_entries_s", _freeze_payload(self.opening_entries_s))
        object.__setattr__(self, "upstream_ids", tuple(self.upstream_ids))
        object.__setattr__(self, "downstream_ids", tuple(self.downstream_ids))

    @property
    def buffer_capacity(self):
        return self.capacity


@dataclass(frozen=True, slots=True)
class FlowMaterials:
    requirements: tuple[Mapping[str, JsonValue], ...]
    supplies: tuple[Mapping[str, JsonValue], ...]

    def __post_init__(self):
        for name in ("requirements", "supplies"):
            object.__setattr__(self, name, _freeze_payload(getattr(self, name)))


@dataclass(frozen=True, slots=True)
class FlowSpec:
    plant_namespace: str
    date: str
    shift_start: str
    timezone: str
    horizon_s: int
    orders: tuple[Mapping[str, JsonValue], ...]
    stages: tuple[str, ...]
    units: tuple[FlowUnit, ...]
    lines: Mapping[str, FlowLine]
    sequence_setup: Mapping[str, Mapping[str, Mapping[str, SetupChange]]]
    run_length_bounds: Mapping[str, RunBounds]
    sliding_window_caps: tuple[WindowCap, ...]
    inter_stage_buffers: Mapping[str, FlowBuffer]
    time_phased_materials: FlowMaterials | None
    metadata: Mapping[str, JsonValue]
    assemblies: tuple[Mapping[str, JsonValue], ...] = ()

    def __post_init__(self):
        for name in ("orders", "stages", "units", "lines", "sequence_setup", "run_length_bounds",
                     "sliding_window_caps", "inter_stage_buffers", "metadata", "assemblies"):
            object.__setattr__(self, name, _freeze_payload(getattr(self, name)))

    @classmethod
    def from_source(cls, scene):
        from ._flow_source import decode
        return scene if isinstance(scene, cls) else decode(scene)

    def to_source(self):
        from ._flow_source import encode
        return encode(self)

    def summary(self):
        base = dict(date=self.date, shift_start=self.shift_start, timezone=self.timezone,
                    horizon_s=self.horizon_s, plant_namespace=self.plant_namespace)
        base.update(shift_started_at=local_shift_start(base).isoformat(), unit_count=len(self.units),
                    opening_buffers={key: buf.opening for key, buf in self.inter_stage_buffers.items()},
                    lines=_normalize(self.lines), units=[{**_normalize(u), "initial": next(iter(u.route), None)} for u in self.units])
        if self.time_phased_materials is not None:
            base["materials"] = _normalize(self.time_phased_materials)
        if "data_provenance" in self.metadata:
            base["data_provenance"] = self.metadata["data_provenance"]
        return base

    def to_model(self):
        return dict(self.summary(), stages=self.stages, orders=_normalize(self.orders), assemblies=_normalize(self.assemblies),
                    setup=_normalize(self.sequence_setup), run_length_bounds=_normalize(self.run_length_bounds),
                    sliding_window_caps=_normalize(self.sliding_window_caps), buffers=_normalize(self.inter_stage_buffers))


def model_input(source):
    if isinstance(source, dict) and "units" in source and "stages" in source:
        return source
    return FlowSpec.from_source(source).to_model()


def weighted_lateness(scene, late):
    total = 0
    for order in scene["orders"]:
        weight = order.get("tardiness_weight", 1)
        if type(weight) is not int or weight <= 0:
            raise ValueError("tardiness_weight must be a positive integer")
        total += weight * late.get(order["id"], 0)
    return total
