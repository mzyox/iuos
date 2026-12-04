"""Select a scheduling strategy only after the graph passes its coverage contract."""

from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Mapping

from iuos.domain.constraint_coverage import CONSTRAINT_COVERAGE_VERSION, supported_constraints
from iuos.domain.constraint_inputs import STRATEGY_STAGES, classify_constraints
from iuos.domain.unit_isolation import unbound_isolated_records
from iuos.domain.slot_flow import explicit_flow
from iuos.domain.hybrid_contract import hybrid_active, hybrid_issues, hybrid_coverage
from iuos.domain.batch_contract import batch_active, batch_issues, batch_coverage
from iuos.domain.discrete_extensions import discrete_active
from iuos.domain.strategy_coverage import DISCRETE_EXTENSIONS
from iuos.domain.topology import TopologyGraph, topology_rejections
from iuos.domain.strategy_coverage import COVERAGE_CONFIRMED
from iuos.domain.confirmed_claims import ConfirmedGraph


@dataclass(frozen=True)
class Strategy:
    strategy_id: str
    supported_constraints: frozenset[str]


STRATEGIES = MappingProxyType({name: Strategy(name, supported_constraints(stage))
                               for name, stage in STRATEGY_STAGES.items()})


class CoverageError(ValueError):
    def __init__(self, strategy, missing):
        self.strategy_id = strategy
        self.unsupported = {kind: sorted(objects) for kind, objects in sorted(missing.items())}
        super().__init__(f"Unsupported constraints for {strategy}: {self.unsupported}")


def _model_strategy(graph):
    if isinstance(graph, TopologyGraph):
        return graph.planning_model
    return "flow_sequence" if graph.planning.flow is not None else "discrete_job_shop"


def active_constraints(graph, *, allow_tardiness=False):
    if hybrid_active(graph):
        return frozenset(hybrid_coverage(graph))
    if batch_active(graph):
        return frozenset(batch_coverage(graph))
    if isinstance(graph, TopologyGraph):
        if not explicit_flow(graph):
            return frozenset(topology_rejections(graph))
        covered, missing = classify_constraints(graph, "flow_cp_sat", allow_tardiness)
        return frozenset((*covered, *missing, "resource_slots", "hybrid_segment"))
    stage = STRATEGY_STAGES[_model_strategy(graph)]
    covered, missing = classify_constraints(graph, stage, allow_tardiness)
    return frozenset((*covered, *missing))


def select_strategy(graph, strategy=None, allow_tardiness=False, *, verify=False):
    name = _model_strategy(graph) if strategy in (None, "auto") else strategy
    if hybrid_active(graph):
        missing = {**graph.unsupported_constraints, **hybrid_issues(graph)}
        if name != "hybrid_plant" or allow_tardiness:
            missing["hybrid_plant"] = [graph.plant_namespace]
        if missing:
            raise CoverageError(name, missing)
        covered = hybrid_coverage(graph)
        return Strategy(name, frozenset(covered)), covered
    if batch_active(graph):
        missing = {**graph.unsupported_constraints, **batch_issues(graph)}
        if name != "discrete_job_shop" or allow_tardiness:
            missing["production_batch"] = [graph.plant_namespace]
        if missing:
            raise CoverageError(name, missing)
        covered = batch_coverage(graph)
        return Strategy(name, frozenset(covered)), covered
    slotted = explicit_flow(graph)
    if isinstance(graph, TopologyGraph) and (not slotted or name != "flow_sequence"):
        missing = topology_rejections(graph) or {"constraint_coverage_version": [graph.constraint_coverage_version]}
        raise CoverageError(name, missing)
    if name not in STRATEGIES:
        raise CoverageError(name, {"unknown_strategy": [name]})
    stage = STRATEGY_STAGES[name]
    covered, missing = classify_constraints(graph, stage, allow_tardiness, verify=verify)
    if unbound := unbound_isolated_records(graph):
        missing["ambiguous_operation_instance"] = {*missing.get("ambiguous_operation_instance", ()), *unbound}
    for kind, objects in graph.unsupported_constraints.items():
        missing[kind] = set(missing.get(kind, ())).union(objects)
    if isinstance(graph, ConfirmedGraph):
        if (graph.constraint_coverage_version != COVERAGE_CONFIRMED or name != _model_strategy(graph)
                or graph.proof_digest != graph.evidence()):
            raise CoverageError(name, {"constraint_coverage_version": [graph.constraint_coverage_version]})
        facts = ({"inventory_reservation"} if graph.inventory_reservations else set())
        if graph.assembly_bindings:
            facts.add("assembly_binding")
        covered = tuple(sorted(set(covered) | facts))
    elif slotted:
        covered = tuple(sorted({*covered, "resource_slots", "hybrid_segment"}))
    elif not (discrete_active(graph) and name == "discrete_job_shop") and graph.constraint_coverage_version != CONSTRAINT_COVERAGE_VERSION:
        missing["constraint_coverage_version"] = [graph.constraint_coverage_version]
    if missing:
        raise CoverageError(name, missing)
    chosen = STRATEGIES[name]
    if isinstance(graph, ConfirmedGraph):
        chosen = Strategy(name, chosen.supported_constraints | facts)
    if slotted:
        chosen = Strategy(name, chosen.supported_constraints | {"resource_slots", "hybrid_segment", "multi_capacity_resource"})
    if discrete_active(graph):
        chosen = Strategy(name, chosen.supported_constraints | DISCRETE_EXTENSIONS)
    return chosen, covered


def with_windows(graph, windows):
    resources = dict(graph.resources)
    for row in windows:
        if not isinstance(row, Mapping) or set(row) != {"resource_id", "starts_at", "ends_at", "reason"}:
            raise ValueError("Each outage needs resource_id, starts_at, ends_at and reason")
        if not all(isinstance(value, str) and value.strip() for value in row.values()):
            raise ValueError("Outage values must be non-empty strings")
        rid = row["resource_id"]
        start, end = (datetime.fromisoformat(row[key]) for key in ("starts_at", "ends_at"))
        if rid not in resources or any(t.utcoffset() is None or t.microsecond for t in (start, end)) or start >= end:
            raise ValueError(f"Invalid resource or outage interval: {rid}")
        resource = resources[rid]
        extra = (row["starts_at"], row["ends_at"])
        resources[rid] = replace(resource, unavailable_windows=(*resource.unavailable_windows, extra))
    return replace(graph, resources=resources) if windows else graph
