"""Immutable problem and witness types for the independent integer scheduling oracle."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Station:
    capacity: int = 1
    unavailable: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Task:
    id: str
    job: str
    duration: int
    stations: tuple[str, ...]
    unit: str = ""
    completed: bool = False


@dataclass(frozen=True)
class Unit:
    id: str
    order: str
    status: str = "normal"
    station: str | None = None
    buffer: str | None = None
    parent: str = ""
    item: str = ""
    remaining_rework: tuple[str, ...] = ()
    subassembly: bool = False

    @property
    def primary(self):
        return not (self.parent or self.subassembly)


@dataclass(frozen=True)
class Transfer:
    predecessor: str
    successor: str
    min_lag_s: int = 0
    max_wait_s: int | None = None
    buffer: str | None = None


@dataclass(frozen=True)
class Slot:
    station: str
    start: int
    end: int


@dataclass(frozen=True)
class MaterialNeed:
    task: str
    operation: str
    item: str
    quantity: int
    warehouses: tuple[str, ...]
    consume_at: str = "start"


@dataclass(frozen=True)
class StockLot:
    id: str
    item: str
    warehouse: str
    available: int
    arrival_s: int
    order: str = ""
    operation: str = ""


@dataclass(frozen=True)
class Problem:
    tasks: tuple[Task, ...]
    transfers: tuple[Transfer, ...]
    stations: Mapping[str, Station]
    horizon: int
    buffers: Mapping[str, int] = field(default_factory=dict)
    deadlines: Mapping[str, int] = field(default_factory=dict)
    weights: Mapping[str, int] = field(default_factory=dict)
    hard_deadlines: bool = False
    checks: tuple[Callable[[Mapping[str, Slot]], bool], ...] = ()
    units: tuple[Unit, ...] = ()
    quantities: Mapping[str, int] = field(default_factory=dict)
    material_needs: tuple[MaterialNeed, ...] = ()
    stock_lots: tuple[StockLot, ...] = ()
    kitting: Callable | None = None
    locked_visits: Mapping[str, Slot] = field(default_factory=dict)
    baseline: Mapping[str, Slot] = field(default_factory=dict)
    earliest_s: int = 0
    freeze_horizon_s: int = 0


@dataclass(frozen=True)
class Result:
    schedule: Mapping[str, Slot]
    tardiness: int
    makespan: int
    frozen_violations_count: int = 0
    stage_values: tuple[int, ...] = ()
