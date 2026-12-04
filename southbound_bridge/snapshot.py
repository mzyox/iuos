"""Read the seven native ports and project their evidence into protocol v1."""

from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

from iuos.adapters import build_native_adapters
from iuos.adapters.erpnext_inventory import ERPNextInventoryAdapter
from iuos.adapters.planning import PortSource, ShiftSource, planning_source
from iuos.app.config import read_adapter_credentials
from iuos.domain import sha256_hex
from iuos.domain.plant_time import plant_zone
from iuos.domain.telemetry import measured_values
from iuos.engine.graph_sync import sync_semantic_graph

from .buffers import update_flow_buffers
from .layout import discrete_layout, flow_layout, plain
from .positions import physical_view
from .stock import shift_stock


class IncompleteScadaObservation(ValueError):
    def __init__(self, resource_id):
        super().__init__(f"工位 {resource_id} 缺少完整的 SCADA 观测")
        self.resource_id = resource_id


def stamp(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("源时间戳缺少时区")
    return instant.astimezone(UTC).isoformat(timespec="seconds")


def source_for(config):
    raw = config.raw_config
    credentials = read_adapter_credentials(config)

    def discrete():
        ports = build_native_adapters(raw, credential_fallback=credentials)
        # The wire view reads the full ERP warehouse ledger. Avoid a second, lossy native
        # inventory projection of the same documents within each side of the revision check.
        read_ports = replace(ports, inventory=None) if isinstance(ports.inventory, ERPNextInventoryAdapter) else ports
        read = partial(sync_semantic_graph, config.plant_namespace, read_ports, config.max_spindle_temp_c,
                       shift_start=config.shift_start, plant_timezone=config.timezone,
                       shift_started_at=raw["runtime"].get("shift_started_at"))
        return PortSource(ports, read)

    source = planning_source(config.planning_model, raw, credentials, config.plant_namespace, None, default=discrete)
    source.adapters.schedule.enable_session_reads()
    if isinstance(source, ShiftSource):
        source.aps_reader = source.adapters.schedule
    return source


def _native_fields(graph, record):
    from iuos.adapters.southbound_records import trim_identity

    row = trim_identity(plain(record), record, discrete=not graph.planning.flow)
    if graph.planning.flow:
        stage, sep, unit = row["operation_id"].partition("/")
        if sep:
            row.update(operation_id=stage, unit_id=unit)
        elif record.unit_id:
            row["operation_instance_id"] = record.operation_instance_id
    for key in tuple(row):
        if key.endswith("_at"):
            if row[key]:
                row[key] = stamp(row[key])
            else:
                del row[key]
    return row


def allocation_row(graph, native):
    row = _native_fields(graph, native)
    row.pop("start_min")
    row.pop("end_min")
    if row.get("quantity") is None:
        row["quantity"] = graph.orders[native.order_id].quantity
    return row


def _samples(graph):
    result = []
    states = {"idle": "idle", "running": "running", "stopped": "stopped", "maintenance": "stopped"}
    for sample in graph.telemetry:
        if sample.resource_id not in graph.resources:
            continue
        metrics = dict(sample.measurements)
        if not sample.observed_at:
            raise IncompleteScadaObservation(sample.resource_id)
        result.append(dict(resource_id=sample.resource_id, observed_at=stamp(sample.observed_at),
                           state=states.get(sample.state.value, "fault"), metrics=metrics,
                           cycle_elapsed_s=metrics.get("cycle_elapsed_s", 0), alarm_code=metrics.get("alarm_code", ""),
                           source="FUXA", evidence_kind="confirmed",
                           **({"poll_stale_seconds": sample.poll_stale_seconds} if sample.poll_stale_seconds is not None else {})))
    if graph.planning.flow and not result:
        running = {row.resource_id: row for row in graph.executions.values() if row.state == "running"}
        for rid in sorted(graph.resources):
            job = running.get(rid)
            elapsed = 0
            if job and job.actual_starts_at:
                elapsed = max(0, int((datetime.fromisoformat(graph.synced_at)
                                      - datetime.fromisoformat(job.actual_starts_at)).total_seconds()))
            result.append(dict(resource_id=rid, observed_at=stamp(graph.synced_at), state="unknown",
                               cycle_elapsed_s=elapsed, metrics={}, alarm_code="", source="ERPNext MES execution",
                               evidence_kind="inferred", mes_workload_state="running" if job else "unassigned"))
    return result


def _orders(graph):
    result = []
    for order in graph.orders.values():
        row = dict(order_id=order.order_id, quantity=order.quantity, tardiness_weight=order.tardiness_weight,
                   process_id=order.process_id, process_version=graph.processes[order.process_key].version,
                   item_id=order.item_id, priority=order.priority,
                   process_parameters=plain(graph.processes[order.process_key].parameters))
        if order.due_s is not None and order.due_s >= 0:
            row["due_s"] = order.due_s
        elif order.due_at and datetime.fromisoformat(order.due_at).tzinfo is not None:
            row["due_at"] = stamp(order.due_at)
        elif order.due_at:
            zone = plant_zone(graph.planning.plant_timezone)
            due = datetime.fromisoformat(order.due_at).replace(tzinfo=zone)
            if len(order.due_at) == 10:
                due = due.replace(hour=23, minute=59)
            row["due_at"] = due.isoformat(timespec="seconds")
        result.append(row)
    return result


def project(graph, raw):
    cfg = raw.get("southbound", {})
    flow = graph.planning.flow
    rows, buffers, units, process, materials = (flow_layout(graph) if flow else
                                                discrete_layout(graph, cfg.get("buffers", ())))
    orders = _orders(graph)
    horizon = graph.planning.horizon_s or max((row.get("due_s", 0) for row in orders), default=0)
    plant = dict(plant_namespace=graph.plant_namespace, plant_timezone=graph.planning.plant_timezone,
                 shift_start=graph.planning.shift_started_at, horizon_s=horizon, wall_clock_bound=graph.planning.wall_clock_bound,
                 planning_model="flow_sequence" if flow else "discrete_job_shop", capacity_semantics="concurrent_v2")
    revisions = {key if ":" in key else f"plant:{key}": token for key, token in graph.version_tokens.items()}
    revisions.setdefault("inventory:stock", sha256_hex(materials))
    for row in orders:
        key = "order:" + row["order_id"]
        if key not in revisions:
            members = sorted((u for u in units if u["order_id"] == row["order_id"]), key=lambda u: u["unit_id"])
            revisions[key] = sha256_hex({"order": row, "units": members})
    if not flow:
        for process_id, specification in graph.processes.items():
            revisions["process:" + process_id] = sha256_hex(specification)
    executions = [_native_fields(graph, record) for record in graph.executions.values()
                  if record.order_id in graph.orders]
    for row in executions:
        if not row.get("resource_id"):
            row.pop("resource_id", None)
    view = dict(plant=plant, resources=rows, buffers=buffers, units=units, orders=orders, processes=process,
                materials=materials, revisions=revisions, executions=executions, telemetry=_samples(graph),
                schedules=[allocation_row(graph, r) for r in graph.schedules.values() if r.order_id in graph.orders],
                control=[{**plain(c), "observed_at": stamp(c.observed_at)} for c in graph.control.values()])
    if flow:
        update_flow_buffers(view)
        view["materials"] = shift_stock(materials, plant, cfg)
    physical_view(view, cfg)
    # Version the native resource state before the planning projection applies telemetry freshness.
    physical_rows = [{**row, "state": graph.native_resource_states.get(row["resource_id"], row["state"])}
                     for row in rows]
    revisions["process:physical"] = sha256_hex((physical_rows, buffers, view["assemblies"], units))
    revisions["plant:measurements"] = sha256_hex((
        [dict(resource_id=s["resource_id"], state=s["state"], metrics=measured_values(s["metrics"]),
              alarm_code=s["alarm_code"]) for s in view["telemetry"]],
        [(c["resource_id"], c["registers"]) for c in view["control"]]))
    return view


def filter_view(view, order_ids, resource_ids):
    orders = {r["order_id"] for r in view["orders"]}
    resources = {r["resource_id"] for r in view["resources"]}
    o = orders if order_ids is None else set(order_ids)
    r = resources if resource_ids is None else set(resource_ids)
    if o - orders or r - resources:
        raise ValueError("过滤条件含未知订单或工位")
    for key in ("orders", "units", "executions", "schedules"):
        view[key] = [v for v in view[key] if v["order_id"] in o]
    for key in ("resources", "telemetry", "control"):
        view[key] = [v for v in view[key] if v["resource_id"] in r]
    view["executions"] = [v for v in view["executions"] if resource_ids is None or v.get("resource_id") in r]
    view["schedules"] = [v for v in view["schedules"] if set(v["resource_ids"]) <= r]
    if resource_ids is not None:
        _scope_operations(view, r)
    units = {v["unit_id"] for v in view["units"]}
    for b in view["buffers"]:
        b["occupants"] = [u for u in b["occupants"] if u in units]
        for lane in b["lanes"]:
            lane["units"] = [entry for entry in lane["units"] if entry["unit_id"] in units]
        if "opening_occupants" in b:
            b["opening_occupants"] = [uid for uid in b["opening_occupants"] if uid in units]
            b["occupancy"] = len(b["occupants"])
        b["initial_occupancy"] = len(b.get("opening_occupants", b["occupants"]))
        for key in ("upstream_ids", "downstream_ids"):
            b[key] = [v for v in b[key] if v in r]
    view["buffers"] = [b for b in view["buffers"] if b["upstream_ids"] or b["downstream_ids"]]
    nodes = r | {b["buffer_id"] for b in view["buffers"]}
    for unit in view["units"]:
        if (pos := unit["current_position"]) and pos["ref_id"] not in nodes:
            unit["current_position"] = None
    view["assemblies"] = [binding for binding in view["assemblies"] if binding["parent_unit_id"] in units]
    if "buffer_events" in view:
        view["buffer_events"] = [e for e in view["buffer_events"] if e["unit_id"] in units
                                 and e["buffer_id"] in nodes and
                                 any(op["operation_id"] == e["operation_id"] for op in view["processes"]["operations"])]
    for res in view["resources"]:
        for key in ("upstream_ids", "downstream_ids"):
            res["layout"][key] = [v for v in res["layout"][key] if v in nodes]
    mats = view["materials"]
    mats["requirements"] = [v for v in mats["requirements"] if not v.get("order_id") or v["order_id"] in o]
    for key in tuple(view["revisions"]):
        domain, code = key.split(":", 1)
        if (domain in ("order", "execution", "schedule") and code not in o
                or domain in ("control", "occupancy", "telemetry") and code not in r):
            del view["revisions"][key]
    template = view.get("conformance", {}).get("schedule")
    if template and (template["order_id"] not in o or not set(template["resource_ids"]) <= r
                     or (template.get("unit_id") and template["unit_id"] not in units)):
        view.pop("conformance")
    return view


def _scope_operations(view, resource_ids):
    proc = view["processes"]
    roles = {label for row in view["resources"] for label in [row["resource_id"], row["role"], *row["groups"]]}
    ops = [op for op in proc["operations"] if resource_ids and
           (not op["required_roles"] or not roles.isdisjoint(op["required_roles"]))]
    visible = {key for op in ops for key in (op["operation_id"], op.get("operation_instance_id", op["operation_id"]))}
    for op in ops:
        op["required_roles"] = [role for role in op["required_roles"] if role in roles]
        op["predecessor_ids"] = [key for key in op["predecessor_ids"] if key in visible]
        cycle = op["parameters"].get("resource_cycle_s")
        if cycle:
            op["parameters"]["resource_cycle_s"] = {key: value for key, value in cycle.items() if key in resource_ids}
    proc["operations"] = ops
    proc["run_length_bounds"] = {k: v for k, v in proc["run_length_bounds"].items() if k in resource_ids}
    proc["sequence_setup"] = {k: v for k, v in proc["sequence_setup"].items() if k in visible}
    for unit in view["units"]:
        if "operation_instances" in unit:
            route = [(key, binding) for key, binding in zip(unit["route"], unit["operation_instances"], strict=True)
                     if binding["operation_id"] in visible]
            unit["route"] = [key for key, _ in route]
            unit["operation_instances"] = [binding for _, binding in route]
        else:
            unit["route"] = [key for key in unit["route"] if key in visible]
    view["units"] = [unit for unit in view["units"] if unit["route"]]
    units = {unit["unit_id"] for unit in view["units"]}
    for field in ("schedules", "executions"):
        view[field] = [row for row in view[field] if row["operation_id"] in visible
                       and (not row.get("unit_id") or row["unit_id"] in units)]
    mats = view["materials"]
    mats["requirements"] = [row for row in mats["requirements"] if row["operation_id"] in visible]
    for ctl in view["control"]:
        if "project_resources" in ctl:
            ctl["project_resources"] = [key for key in ctl["project_resources"] if key in resource_ids]
