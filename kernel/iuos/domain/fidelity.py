"""Provenance carried from a snapshot through planning and independent verification."""

from dataclasses import dataclass, field, fields
from typing import Mapping

from .canonical import JsonValue, _freeze_payload
from .constraint_coverage import CONSTRAINT_COVERAGE_VERSION


@dataclass(frozen=True, slots=True, kw_only=True)
class ConstraintFidelity:
    source_constraints_digest: str = ""
    normalized_constraints_digest: str = ""
    missing_constraints: tuple[Mapping[str, JsonValue], ...] = ()
    unsupported_constraints: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    constraint_coverage_version: str = CONSTRAINT_COVERAGE_VERSION

    def __post_init__(self):
        object.__setattr__(self, "missing_constraints", _freeze_payload(tuple(self.missing_constraints)))
        object.__setattr__(self, "unsupported_constraints", _freeze_payload(self.unsupported_constraints))


def fidelity_fields(record):
    return {f.name: getattr(record, f.name) for f in fields(ConstraintFidelity)}


class FidelityError(ValueError):
    def __init__(self, message, *, missing_constraints=(), source_constraints_digest="", normalized_constraints_digest=""):
        self.missing_constraints = _freeze_payload(tuple(missing_constraints))
        self.source_constraints_digest = source_constraints_digest
        self.normalized_constraints_digest = normalized_constraints_digest
        super().__init__(message)


def require_fidelity(record):
    source, normalized = record.source_constraints_digest, record.normalized_constraints_digest
    if record.missing_constraints or source != normalized:
        raise FidelityError("Input constraint fidelity check failed", missing_constraints=record.missing_constraints,
                            source_constraints_digest=source, normalized_constraints_digest=normalized)
