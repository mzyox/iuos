"""Intersect current plane B declarations with separately verified local acceptance records."""
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Mapping

TARGETS = frozenset(("schedule", "execution", "control", "inventory_reservation", "assembly_binding"))
_FLAGS = ("read", "write", "readback", "compensate", "ready")


@dataclass(frozen=True, slots=True)
class ExecutionWitness:
    protocol: str
    plant: str
    target: str
    source: str
    commit_id: str
    readback_id: str
    recovery_id: str

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Missing acceptance evidence field {field.name}")
        if self.protocol != "1.1" or self.target not in TARGETS:
            raise ValueError("Unsupported execution evidence scope")


@dataclass(frozen=True, slots=True)
class TargetCapability:
    read: bool
    write: bool
    readback: bool
    compensate: bool
    ready: bool
    witness: ExecutionWitness | None

    @property
    def executable(self):
        return self.witness is not None and all(getattr(self, flag) is True for flag in _FLAGS)


@dataclass(frozen=True, slots=True)
class CapabilityTable:
    protocol: str
    plant: str
    source: str
    targets: Mapping[str, TargetCapability]

    @classmethod
    def from_health(cls, health, plant, source, witnesses=()):
        """Witnesses come from the operator's local evidence store, never from the peer."""
        if (not plant or not source or health.get("protocol_version") != "1.1" or
                health.get("plant_namespace") != plant or health.get("source_id", plant) != source):
            raise ValueError("Wrong protocol, source or plant for capability evidence")
        valid = {}
        for witness in witnesses:
            if (witness.protocol, witness.plant, witness.source) == ("1.1", plant, source):
                if witness.target in valid:
                    raise ValueError("Ambiguous local acceptance evidence")
                valid[witness.target] = witness
        targets = {}
        for row in health["target_capabilities"]:
            target = row["target"]
            if target not in TARGETS or target in targets or any(type(row.get(k)) is not bool for k in _FLAGS):
                raise ValueError("Invalid or duplicated execution capability")
            targets[target] = TargetCapability(**{k: row[k] for k in _FLAGS}, witness=valid.get(target))
        return cls("1.1", plant, source, MappingProxyType(targets))

    def can_execute(self, required):
        requested = frozenset(required)
        return bool(requested) and all(t in self.targets and self.targets[t].executable for t in requested)
