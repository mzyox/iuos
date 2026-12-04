"""Frozen v1.1 topology. Legacy records retain their original canonical field set."""

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Mapping

from .canonical import JsonValue, _freeze_payload, canonical_json
from .models import ExecutionRecord, ScheduleAllocation, SemanticGraph


_SLOT_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _slot_outage(pair):
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise ValueError("A slot outage requires exactly two timestamps")
    start, end = pair
    if not all(isinstance(value, str) and _SLOT_TIME.fullmatch(value) for value in pair):
        raise ValueError("Slot outage timestamps require an offset and whole seconds")
    if datetime.fromisoformat(start) >= datetime.fromisoformat(end):
        raise ValueError("A slot outage must end after its start")
    return start, end


@dataclass(frozen=True, slots=True)
class ResourceSlot:
    resource_id: str
    slot_id: str
    initial_setup: str = ""
    unavailable_windows: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        if not isinstance(self.unavailable_windows, (list, tuple)):
            raise ValueError("Slot outage windows must be an array")
        object.__setattr__(self, "unavailable_windows", tuple(map(_slot_outage, self.unavailable_windows)))


@dataclass(frozen=True, slots=True, kw_only=True)
class ReservedSlot(ResourceSlot):
    """Present only on v1.1 cuts with explicitly revisioned slot occupancy."""
    reservations: tuple[Mapping[str, JsonValue], ...]

    def __post_init__(self):
        ResourceSlot.__post_init__(self)
        if not isinstance(self.reservations, (tuple, list)) or not self.reservations:
            raise ValueError("Slot reservations must be a nonempty array")
        object.__setattr__(self, "reservations", _freeze_payload(self.reservations))


@dataclass(frozen=True, slots=True)
class ProductionBatch:
    batch_id: str
    resource_id: str
    stock_uom: str
    recipe_family: str
    member_instance_ids: tuple[str, ...]

    def __post_init__(self):
        object.__setattr__(self, "member_instance_ids", tuple(self.member_instance_ids))


@dataclass(frozen=True, slots=True)
class TimedBatch(ProductionBatch):
    cycle: Mapping[str, JsonValue]

    def __post_init__(self):
        ProductionBatch.__post_init__(self)
        object.__setattr__(self, "cycle", _freeze_payload(self.cycle))


@dataclass(frozen=True, slots=True)
class Segment:
    segment_id: str
    planning_model: str
    operation_instance_ids: tuple[str, ...]

    def __post_init__(self):
        object.__setattr__(self, "operation_instance_ids", tuple(self.operation_instance_ids))


@dataclass(frozen=True, slots=True)
class MaterialHandoff:
    handoff_id: str
    source_instance_id: str
    target_instance_id: str
    material_id: str
    quantity: int
    stock_uom: str
    transfer_s: int
    available_s: int
    buffer_id: str
    lot_id: str
    output_quantity: int
    input_quantity: int


@dataclass(frozen=True, slots=True)
class Topology:
    slots: tuple[ResourceSlot, ...]
    batches: tuple[ProductionBatch, ...]
    segments: tuple[Segment, ...]
    handoffs: tuple[MaterialHandoff, ...]

    def __post_init__(self):
        for key in ("slots", "batches", "segments", "handoffs"):
            object.__setattr__(self, key, tuple(getattr(self, key)))


@dataclass(frozen=True, slots=True, kw_only=True)
class SourcedGraph(SemanticGraph):
    source_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class DiscreteGraph(SourcedGraph):
    buffer_events: tuple[Mapping[str, JsonValue], ...] = ()

    def __post_init__(self):
        SemanticGraph.__post_init__(self)
        object.__setattr__(self, "buffer_events", _freeze_payload(self.buffer_events))


@dataclass(frozen=True, slots=True, kw_only=True)
class TopologyGraph(SourcedGraph):
    planning_model: str
    topology: Topology | None
    plant_warehouse_lock: bool = False
    materials_warehouse_lock: bool = False
    inventory_reservations: tuple[Mapping[str, JsonValue], ...] = ()
    assembly_bindings: tuple[Mapping[str, JsonValue], ...] = ()
    buffer_events: tuple[Mapping[str, JsonValue], ...] = ()

    def __post_init__(self):
        SemanticGraph.__post_init__(self)
        for key in ("inventory_reservations", "assembly_bindings", "buffer_events"):
            object.__setattr__(self, key, _freeze_payload(tuple(getattr(self, key))))


@dataclass(frozen=True, slots=True, kw_only=True)
class TimedBatchGraph(TopologyGraph):
    batch_as_of: str


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundAllocation(ScheduleAllocation):
    slot_id: str = ""
    batch_id: str = ""
    segment_id: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundExecution(ExecutionRecord):
    slot_id: str = ""
    batch_id: str = ""
    segment_id: str = ""


def topology_rejections(graph):
    topology = graph.topology or Topology((), (), (), ())
    groups = {"resource_slots": (x.slot_id for x in topology.slots),
              "production_batch": (x.batch_id for x in topology.batches),
              "hybrid_segment": (x.segment_id for x in topology.segments),
              "material_handoff": (x.handoff_id for x in topology.handoffs)}
    groups["inventory_reservation"] = (r["reservation_id"] for r in graph.inventory_reservations)
    groups["assembly_binding"] = (canonical_json((r["value"]["unit_id"], r["value"]["operation_instance_id"],
                                                  r["value"]["slot_id"])) for r in graph.assembly_bindings)
    groups["buffer_event_identity"] = (r["event_id"] for r in graph.buffer_events if "segment_id" in r)
    if graph.planning_model == "hybrid_plant":
        groups["hybrid_plant"] = (graph.plant_namespace,)
    return {kind: ids for kind, rows in groups.items() if (ids := tuple(sorted(rows)))}


def final_start_key(start_s, unit_id, operation_instance_id):
    """Final-stage windows use the global start order, irrespective of slot or completion."""
    return start_s, unit_id, operation_instance_id


def slot_start_key(resource_id, slot_id, start_s, unit_id, operation_instance_id):
    """Per-slot setup and run history never merge concurrent slots."""
    return resource_id, slot_id, *final_start_key(start_s, unit_id, operation_instance_id)
