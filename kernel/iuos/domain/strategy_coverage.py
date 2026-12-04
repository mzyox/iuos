"""Versioned planning coverage, independent of plant-specific execution evidence."""
from dataclasses import dataclass
from types import MappingProxyType

from .constraint_coverage import CONSTRAINT_COVERAGE, CONSTRAINT_COVERAGE_VERSION, EXPLICIT_REJECT, SUPPORTED


COVERAGE_V11 = "k3.v1"
COVERAGE_CONFIRMED = "s1.1.confirmed.v1"
COVERAGE_SLOTS = "k3.slots.v1"
COVERAGE_HYBRID = "k3.hybrid.v1"
COVERAGE_BATCH = "k3.batch.v1"
COVERAGE_DISCRETE = "k3.discrete.v1"
_DISCRETE_SCOPES = MappingProxyType({
    "buffer_intake_window": "限初始空缓冲区，上下游设备须完整匹配，历史入库须关联已完工实绩。",
    "resource_cycle_s": "限唯一主设备角色，须为全部候选设备指定正整数秒节拍。",
    "sequence_setup": "限单工序独占的单容量设备，须有初始状态、同单同族和完整换型矩阵。",
})
DISCRETE_EXTENSIONS = frozenset(_DISCRETE_SCOPES)
STRATEGIES = ("discrete_job_shop", "flow_sequence", "hybrid_plant")
TOPOLOGY_DOMAINS = ("resource_slots", "production_batch", "hybrid_segment", "material_handoff", "hybrid_plant",
                    "inventory_reservation", "assembly_binding", "buffer_event_identity")


@dataclass(frozen=True, slots=True)
class StrategyCoverage:
    protocol: str
    ir: str
    solver: str
    verifier: str
    twin: str
    maturity: str
    execution_targets: tuple[str, ...] = ()
    admission_scope: str = ""


def _targets(kind):
    if kind in ("assembly_binding", "assembly_rebinding", "assembly_kitting", "subassembly_routing"):
        return ("assembly_binding",)
    if kind in ("inventory_reservation", "time_phased_material", "earmarked_supply", "material_consume_at_end", "multi_warehouse_overlap"):
        return ("inventory_reservation",)
    return ("schedule", "execution")


def coverage_for(version, strategy):
    """Read historical coverage verbatim. An L5 label here never grants permission."""
    if version not in (CONSTRAINT_COVERAGE_VERSION, COVERAGE_V11, COVERAGE_SLOTS, COVERAGE_DISCRETE, COVERAGE_BATCH,
                       COVERAGE_CONFIRMED, COVERAGE_HYBRID) or strategy not in STRATEGIES:
        raise ValueError("Unknown planning coverage version or strategy")
    legacy = version == CONSTRAINT_COVERAGE_VERSION
    if legacy and strategy == "hybrid_plant":
        raise ValueError("Hybrid planning requires the v1.1 topology contract")
    result = {}
    for kind, row in CONSTRAINT_COVERAGE.items():
        stages = row.stages
        if strategy == "hybrid_plant":
            solver = verifier = twin = EXPLICIT_REJECT
        else:
            solver = stages["flow_cp_sat" if strategy == "flow_sequence" else "discrete_cp_sat"]
            verifier, twin = stages["independent_verifier"], stages["twin_simulation"]
        level = row.maturity if legacy else "L1"
        result[kind] = StrategyCoverage(stages["southbound_protocol"], stages["semantic_graph_ir"], solver,
                                        verifier, twin, level, _targets(kind))
    if not legacy:
        for kind in TOPOLOGY_DOMAINS:
            result[kind] = StrategyCoverage(SUPPORTED, SUPPORTED, EXPLICIT_REJECT, EXPLICIT_REJECT,
                                            EXPLICIT_REJECT, "L1", _targets(kind))
    if version == COVERAGE_CONFIRMED and strategy != "hybrid_plant":
        for kind in ("inventory_reservation", "assembly_binding"):
            result[kind] = StrategyCoverage(SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, EXPLICIT_REJECT, "L1", _targets(kind))
    if version == COVERAGE_SLOTS and strategy == "flow_sequence":
        # Single-segment explicit slots only. Admission validates every parent and rejects ambiguous history.
        for kind in ("resource_slots", "multi_capacity_resource", "hybrid_segment"):
            result[kind] = StrategyCoverage(SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, "L4", _targets(kind))
    if version == COVERAGE_DISCRETE and strategy == "discrete_job_shop":
        for kind, scope in _DISCRETE_SCOPES.items():
            result[kind] = StrategyCoverage(SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, "L4",
                                            _targets(kind), scope)
    if version == COVERAGE_BATCH and strategy == "discrete_job_shop":
        for kind in ("production_batch", "hybrid_segment"):
            result[kind] = StrategyCoverage(SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, "L4", _targets(kind))
    if version == COVERAGE_HYBRID and strategy == "hybrid_plant":
        for kind in ("hybrid_plant", "material_handoff", "production_batch", "hybrid_segment", "resource_slots",
                     "multi_capacity_resource", "resource_assignment", "resource_non_overlap", "hard_deadline",
                     "shift_quota", "unavailable_windows", "precedence", "min_lag", "max_wait_s",
                     "finite_buffer", "buffer_fifo_order"):
            result[kind] = StrategyCoverage(SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, SUPPORTED, "L4", _targets(kind))
    return MappingProxyType(result)
