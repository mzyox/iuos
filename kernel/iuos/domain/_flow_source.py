"""Codec for the existing three-stage ERPNext and APS column contracts."""

from types import MappingProxyType

from .canonical import _freeze_payload, _normalize
from .flow import FlowBuffer, FlowLine, FlowMaterials, FlowSpec, FlowUnit, RunBounds, SetupChange, WindowCap
from .source_schema import COLUMNS


FIELDS = COLUMNS["attributes"]
ROUTES = COLUMNS["positions"]
FIRST, MIDDLE, LAST = FIELDS
DEFAULT_POSITION = next(iter(ROUTES))
SOURCE_FIELDS = {"plant_namespace", "date", "shift_start", "timezone", "horizon_s", "orders", "lines",
                 "setup", "transport_s", "buffers", "materials", COLUMNS["units"], COLUMNS["run_bounds"],
                 COLUMNS["caps"], COLUMNS["intake"]}


def _unit(row):
    initial = row.get("initial", DEFAULT_POSITION)
    if initial not in ROUTES:
        raise ValueError(f"Unknown initial position {initial!r}")
    attributes = {stage: row.get(field, "") for stage, field in FIELDS.items()}
    return FlowUnit(row["id"], row["order"], ROUTES[initial], MappingProxyType(attributes), tuple(row.get("options", ())),
                    row.get("operation_instances", ()), row.get("operation_constraints", ()),
                    row.get("status", "normal"), row.get("current_position"))


def decode(scene):
    units = tuple(_unit(row) for row in scene[COLUMNS["units"]])
    # The original three-stage native documents store shift output in lines[].capacity.
    lines = {}
    for name, row in scene["lines"].items():
        modern = scene.get("capacity_semantics") == "concurrent_v2" or "shift_quota" in row
        slots, quota = (row.get("capacity", 1), row.get("shift_quota")) if modern else (1, row["capacity"])
        lines[name] = FlowLine(row["stage"], row["cycle_s"], slots, row["initial_setup"],
                               tuple(row.get(COLUMNS["capabilities"], ())), row.get("max_run"), quota, row.get("groups", ()))
    setup = {stage: {previous: {current: SetupChange(**change) for current, change in changes.items()}
                     for previous, changes in table.items()} for stage, table in scene["setup"].items()}
    run_bounds = {key: RunBounds(1, line.max_run) for key, line in lines.items() if line.max_run is not None}
    run_bounds.update({name: RunBounds(**scene[COLUMNS["run_bounds"]]) for name, line in lines.items() if line.stage == MIDDLE})
    windows = tuple(WindowCap(**w) for w in scene[COLUMNS["caps"]])
    buffers = {}
    for pair in (FIRST + MIDDLE, MIDDLE + LAST):
        intake = scene[COLUMNS["intake"]] if pair == FIRST + MIDDLE else {}
        opening = sum(unit.route[0] == pair[1] for unit in units)
        row = scene["buffers"][pair]
        kind, policy = row.get("kind", ""), row.get("resequence_policy", {})
        fifo = (kind == "fifo_lane" and row["capacity"] == 1 and policy.get("allow_resequence") is False
                and policy.get("max_swap_window") == 0)
        buffers[pair] = FlowBuffer(*pair, scene["transport_s"].get(pair), row["capacity"], opening,
                                   row.get("intake_window_s", intake.get("window_s", 0)),
                                   row.get("intake_limit", intake.get("limit", 0)), fifo, kind, policy,
                                   row.get("opening_entries_s", {}))
    materials = scene.get("materials")
    if materials is not None:
        if not isinstance(materials, dict):
            raise ValueError("materials must be an object")
        for key in ("requirements", "supplies"):
            if not isinstance(materials.get(key), list):
                raise ValueError(f"materials.{key} must be an array of objects")
        materials = FlowMaterials(_freeze_payload(materials["requirements"]), _freeze_payload(materials["supplies"]))
    return FlowSpec(scene["plant_namespace"], scene["date"], scene["shift_start"], scene["timezone"],
                    scene["horizon_s"], _freeze_payload(scene["orders"]), tuple(FIELDS), units, MappingProxyType(lines),
                    _freeze_payload(setup), MappingProxyType(run_bounds), windows, MappingProxyType(buffers), materials,
                    _freeze_payload({k: v for k, v in scene.items() if k not in SOURCE_FIELDS}))


def encode(flow):
    source = _normalize(flow.metadata)
    source.update(plant_namespace=flow.plant_namespace, date=flow.date, timezone=flow.timezone,
                  shift_start=flow.shift_start, horizon_s=flow.horizon_s, orders=_normalize(flow.orders))
    names = {route: initial for initial, route in ROUTES.items()}
    source[COLUMNS["units"]] = [dict(id=u.id, order=u.order, options=list(u.options), initial=names[u.route],
                               **{field: u.attributes[stage] for stage, field in FIELDS.items()},
                               **({"operation_instances": _normalize(u.operation_instances)} if u.operation_instances else {}),
                               **({"operation_constraints": _normalize(u.operation_constraints)} if u.operation_constraints else {}),
                               **({"status": u.status} if u.status != "normal" else {}),
                               **({"current_position": _normalize(u.current_position)} if u.current_position else {}))
                               for u in flow.units]
    source["lines"] = {}
    modern = source.get("capacity_semantics") == "concurrent_v2" or any(
        line.capacity != 1 or line.shift_quota is None for line in flow.lines.values())
    if modern:
        source["capacity_semantics"] = "concurrent_v2"
    for name, line in flow.lines.items():
        row = dict(stage=line.stage, cycle_s=line.cycle_s, capacity=line.shift_quota, initial_setup=line.initial_setup)
        if modern:
            row.update(capacity=line.capacity, shift_quota=line.shift_quota)
        if line.groups:
            row["groups"] = list(line.groups)
        if line.capabilities:
            row[COLUMNS["capabilities"]] = list(line.capabilities)
        if line.stage == FIRST:
            row[COLUMNS["capabilities"]] = list(line.capabilities)
            row["max_run"] = flow.run_length_bounds[name].maximum
        elif line.stage == MIDDLE:
            source[COLUMNS["run_bounds"]] = _normalize(flow.run_length_bounds[name])
        source["lines"][name] = row
    source["setup"] = _normalize(flow.sequence_setup)
    source[COLUMNS["caps"]] = _normalize(flow.sliding_window_caps)
    source["buffers"] = {key: dict(capacity=buf.capacity) for key, buf in flow.inter_stage_buffers.items()}
    for key, buf in flow.inter_stage_buffers.items():
        if buf.opening_entries_s:
            source["buffers"][key]["opening_entries_s"] = dict(buf.opening_entries_s)
        if buf.kind or buf.resequence_policy:
            source["buffers"][key].update(kind=buf.kind, resequence_policy=dict(buf.resequence_policy))
        if key != FIRST + MIDDLE and (buf.intake_limit or buf.intake_window_s):
            source["buffers"][key].update(intake_window_s=buf.intake_window_s, intake_limit=buf.intake_limit)
    source["transport_s"] = {key: buf.min_lag_s for key, buf in flow.inter_stage_buffers.items()}
    intake = flow.inter_stage_buffers[FIRST + MIDDLE]
    source[COLUMNS["intake"]] = dict(window_s=intake.intake_window_s, limit=intake.intake_limit)
    if flow.time_phased_materials is not None:
        source["materials"] = _normalize(flow.time_phased_materials)
    return source
