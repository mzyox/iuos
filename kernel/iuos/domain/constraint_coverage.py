"""Coverage of the normalized constraint domains under the K0 scheduling contract.

SUPPORTED identifies a stage's implemented interpretation. EXPLICIT_REJECT
identifies a domain outside the stage's coverage. NOT_APPLICABLE identifies
a stage that does not consume that domain, such as a physical simulator
running past a hard deadline to measure tardiness. Solver and certification
entry points require SUPPORTED for every active scheduling restriction.

Operation and process parameter bindings are separate. Passthrough stages
accept the registered names solely as PLC constants for discrete ST generation.
They confer no scheduling authority and do not appear in covered_constraints.
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping


CONSTRAINT_COVERAGE_VERSION = "k0.v1"
STAGES = ("southbound_protocol", "semantic_graph_ir", "discrete_cp_sat", "flow_cp_sat",
          "independent_verifier", "twin_simulation")
SUPPORTED = "SUPPORTED"
EXPLICIT_REJECT = "EXPLICIT_REJECT"
NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True, slots=True)
class ConstraintCoverage:
    stages: Mapping[str, str]
    maturity: str
    operation_keys: tuple[str, ...] = ()
    process_keys: tuple[str, ...] = ()
    passthrough_stages: tuple[str, ...] = ()


def _row(discrete, flow, verifier, twin, maturity, *, operation_keys=(), process_keys=(), passthrough_stages=()):
    stages = MappingProxyType(dict(zip(STAGES, (SUPPORTED, SUPPORTED, discrete, flow, verifier, twin), strict=True)))
    return ConstraintCoverage(stages, maturity, operation_keys, process_keys, passthrough_stages)


# Maturity is contiguous from source expression through the named implementation
# stages. A twin-only capability can therefore still have overall maturity L1.
S, R, N = SUPPORTED, EXPLICIT_REJECT, NOT_APPLICABLE
CONSTRAINT_COVERAGE = MappingProxyType({
    "resource_assignment": _row(S, S, S, S, "L4"),
    "resource_non_overlap": _row(S, S, S, S, "L4"),
    "shift_quota": _row(S, S, S, S, "L4"),
    "multi_capacity_resource": _row(S, R, S, S, "L4"),
    "unavailable_windows": _row(S, S, S, S, "L4"),
    "precedence": _row(S, S, S, S, "L4"),
    "min_lag": _row(S, S, S, S, "L4", operation_keys=("min_lag_s",)),
    "max_wait_s": _row(S, S, S, S, "L5", operation_keys=("max_wait_s",)),
    "finite_buffer": _row(S, S, S, S, "L4"),
    "buffer_intake_window": _row(R, S, S, R, "L3"),
    "buffer_fifo_order": _row(S, S, S, S, "L4"),
    "buffer_resequence_policy": _row(R, R, R, S, "L1"),
    "buffer_soak_rack": _row(R, R, R, S, "L1"),
    "time_phased_material": _row(S, S, S, S, "L4"),
    "material_consume_at_end": _row(S, S, S, S, "L4"),
    "multi_warehouse_overlap": _row(S, S, S, S, "L4"),
    "earmarked_supply": _row(S, S, S, S, "L4"),
    "order_scoped_material": _row(S, S, S, S, "L4"),
    "intermediate_material_issue": _row(S, R, S, S, "L4"),
    "execution_locks": _row(S, S, S, S, "L4"),
    "hard_deadline": _row(S, S, S, N, "L3"),
    "soft_deadline": _row(S, S, S, S, "L4"),
    "operation_dag": _row(S, R, S, S, "L4"),
    "unit_routing": _row(R, S, S, S, "L4"),
    "sequence_setup": _row(R, S, S, S, "L4"),
    "run_length_bounds": _row(R, S, S, S, "L4"),
    "sliding_window_caps": _row(R, S, S, S, "L4"),
    "resource_cycle_s": _row(R, S, S, S, "L4", operation_keys=("resource_cycle_s",)),
    "unit_hold_scrapped": _row(S, S, S, S, "L5"),
    "unit_rework_repair": _row(S, S, S, S, "L5"),
    "unmapped_unit_position": _row(R, R, R, R, "L1"),
    "subassembly_routing": _row(S, S, S, S, "L5"),
    "assembly_kitting": _row(S, S, S, S, "L5"),
    "component_shortage": _row(S, S, S, S, "L5"),
    "assembly_rebinding": _row(S, S, S, S, "L4"),
    "unknown_parameter": _row(R, R, R, R, "L1"),
    # The following are typed native inputs. PLC constants have no scheduling
    # semantics. Only the listed names may pass through to the ST generator.
    "plc_constants": _row(N, N, N, N, "L1", operation_keys=("FeedRate", "feed_mm_min", "dispense_bar", "cure_temp_c"),
                          process_keys=("BatchSize",), passthrough_stages=("discrete_cp_sat",)),
    "bom_components": _row(S, R, S, N, "L3", process_keys=("component_requirements",)),
    "ambiguous_operation_instance": _row(R, R, R, R, "L1"),
    "flow_reentry": _row(N, S, S, S, "L5"),
    "flow_operation_lag": _row(N, S, S, S, "L4"),
    "flow_operation_assignment": _row(N, S, S, S, "L4"),
    "flow_operation_precedence": _row(N, R, R, S, "L1"),
})


def supported_constraints(stage):
    return frozenset(name for name, entry in CONSTRAINT_COVERAGE.items() if entry.stages[stage] == SUPPORTED)


# Known PLC constants are preserved as process data in the discrete pipeline.
# Flow dispatch has no corresponding operation-parameter consumer.
def parameter_domains(stage, scope):
    """With no stage, include every registered key for precise rejection diagnostics."""
    return {key: name for name, entry in CONSTRAINT_COVERAGE.items()
            if stage is None or entry.stages[stage] == SUPPORTED or stage in entry.passthrough_stages
            for key in getattr(entry, scope + "_keys")}
