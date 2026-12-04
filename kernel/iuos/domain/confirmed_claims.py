"""Exact post-decision material claims and immutable ownership proof for non-topology plans."""

from dataclasses import dataclass
from collections.abc import Mapping

from .canonical import JsonValue, _freeze_payload, sha256_hex
from .topology import SourcedGraph


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfirmedGraph(SourcedGraph):
    proof_digest: str = ""
    prerequisite_tx_id: str
    confirmed_allocations: tuple[Mapping[str, JsonValue], ...]
    inventory_reservations: tuple[Mapping[str, JsonValue], ...]
    assembly_bindings: tuple[Mapping[str, JsonValue], ...]

    def __post_init__(self):
        SourcedGraph.__post_init__(self)
        for name in ("confirmed_allocations", "inventory_reservations", "assembly_bindings"):
            object.__setattr__(self, name, _freeze_payload(tuple(getattr(self, name))))

    def evidence(self):
        return sha256_hex([self.prerequisite_tx_id, self.confirmed_allocations, self.inventory_reservations,
                           self.assembly_bindings, self.version_tokens, self.material_supplies, self.assemblies,
                           self.units, self.source_constraints_digest, self.source_id])


def claim_identity(row):
    return tuple(row[k] for k in ("demand_id", "order_id", "unit_id", "operation_id", "operation_instance_id",
                                   "supply_id", "item_id", "warehouse_id", "allocated_quantity", "consume_at"))


def unmatched(graph, allocations):
    if not isinstance(graph, ConfirmedGraph):
        return allocations
    authorized = {claim_identity(row) for row in graph.confirmed_allocations}
    return tuple(row for row in allocations if claim_identity(row) not in authorized)
