"""Translate protocol v1 operation, schedule and MES rows to kernel records."""

from collections import Counter
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta

from iuos.domain import ExecutionRecord, OperationSpec, ProcessSpec, ScheduleAllocation, WorkOrder, sha256_hex
from iuos.domain.instances import default_instance_id
from iuos.domain.topology import BoundAllocation, BoundExecution
from iuos.domain.rework import routed_units
from iuos.domain.plant_time import allocation_minutes, plant_zone


def selected(record_type, row):
    return {f.name: row[f.name] for f in fields(record_type) if f.name in row}


def instant(value):
    return datetime.fromisoformat(value).astimezone(UTC).isoformat(timespec="seconds")


def assembly_view(view):
    catalog = {op["operation_instance_id"]: op["operation_id"] for op in view["processes"]["operations"] if op.get("operation_instance_id")}
    return bool(view.get("assemblies") or routed_units(view.get("units", ()), view["plant"]["planning_model"] == "flow_sequence", catalog))


def _process_parameters(view, order):
    defaults = view["processes"].get("parameters", {})
    overrides = order.get("process_parameters", {})
    if any(defaults[k] != overrides[k] for k in defaults.keys() & overrides.keys()):
        raise ValueError("Conflicting protocol process parameters")
    return {**defaults, **overrides}


def operation_catalog(view):
    operations = {}
    for row in view["processes"]["operations"]:
        spec = OperationSpec(**{**selected(OperationSpec, row), "name": row.get("name", row["operation_id"])})
        if spec.operation_instance_id in operations:
            raise ValueError(f"Duplicate operation instance {spec.operation_instance_id}")
        operations[spec.operation_instance_id] = spec
    return operations


def route_operations(unit, ops):
    route, bindings = unit["route"], unit.get("operation_instances")
    if bindings is not None and len(bindings) != len(route):
        raise ValueError("Operation instances must correspond to every route visit")
    prototypes = []
    occurrences = Counter()
    for index, ref in enumerate(route):
        binding = bindings[index] if bindings is not None else {}
        referenced = ops.get(ref)
        physical = binding.get("operation_id", referenced.operation_id if referenced else ref)
        occurrence = occurrences[physical] + 1
        explicit = referenced is not None and ref != physical
        visit = binding.get("visit_index", referenced.visit_index if explicit else occurrence)
        candidates = [op for op in ops.values() if op.operation_id == physical and op.unit_id in ("", unit["unit_id"])]
        matching = [op for op in candidates if op.visit_index == visit]
        prototype = referenced if explicit else (matching[0] if len(matching) == 1 else None)
        if prototype is None and len(candidates) == 1:
            prototype = candidates[0]
        if prototype is None or prototype.operation_id != physical:
            raise ValueError(f"Unknown or ambiguous route visit {ref}")
        occurrences[prototype.operation_id] += 1
        prototypes.append((prototype, binding, visit))
    repeated = any(n > 1 for n in occurrences.values())
    nodes, latest = [], {}
    for prototype, binding, visit in prototypes:
        uid = binding.get("unit_id", prototype.unit_id or (unit["unit_id"] if bindings is not None or repeated else ""))
        if uid and uid != unit["unit_id"]:
            raise ValueError("Route visit belongs to another unit")
        custom = prototype.operation_instance_id != default_instance_id(prototype.operation_id, prototype.unit_id, prototype.visit_index)
        ident = binding.get("operation_instance_id", prototype.operation_instance_id if custom and prototype.visit_index == visit else "")
        predecessors = [latest.get(p, p) for p in prototype.predecessor_ids]
        if repeated and nodes and nodes[-1].operation_instance_id not in predecessors:
            predecessors.append(nodes[-1].operation_instance_id)
        node = replace(prototype, unit_id=uid, visit_index=visit, operation_instance_id=ident,
                       route_version=binding.get("route_version", unit.get("route_version", prototype.route_version)),
                       predecessor_ids=tuple(predecessors))
        if any(prior.operation_instance_id == node.operation_instance_id for prior in nodes):
            raise ValueError(f"Duplicate route visit {node.operation_instance_id}")
        latest[node.operation_id] = node.operation_instance_id
        nodes.append(node)
    return tuple(nodes), {p.operation_instance_id for p, _, _ in prototypes}


def work(view):
    plant = view["plant"]
    anchor = datetime.fromisoformat(plant["shift_start"])
    units = {}
    for unit in view["units"]:
        if unit["unit_kind"] == "primary":
            units.setdefault(unit["order_id"], []).append(unit)
    ops = operation_catalog(view)
    listed = set()
    orders, processes = {}, {}
    timed = any("cycle" in row for row in view.get("topology", {}).get("batches", ()))
    flow = plant["planning_model"] == "flow_sequence" or (plant["planning_model"] == "hybrid_plant" and not timed)
    assembly = assembly_view(view)
    for row in sorted(view["orders"], key=lambda r: r["order_id"]):
        oid = row["order_id"]
        primary = units.get(oid, [])
        if flow or assembly:
            spec = tuple(ops[key] for key in sorted(ops))
            listed.update(ops)
        else:
            if not primary:
                raise ValueError(f"Discrete order {oid} needs a primary route")
            # Batch planning consumes one route. Every unit route is retained in the IR
            # and the coverage gate rejects incompatible unit-specific work before solving.
            base = min(primary, key=lambda u: (u["status"] != "normal", u["unit_id"]))
            spec, used = route_operations(base, ops)
            listed.update(used)
        route = tuple(op.operation_instance_id for op in spec)
        pid = row.get("process_id") or ("shift" if flow else "route-" + sha256_hex(route))
        process = ProcessSpec(pid, row.get("process_version") or sha256_hex(view["processes"] if flow else spec), spec,
                              _process_parameters(view, row))
        process_instance_id = ""
        if processes.setdefault(pid, process) != process:
            if flow or not any(op.unit_id or op.route_version or op.visit_index != 1 or
                               op.operation_id != op.operation_instance_id for op in (*processes[pid].operations, *spec)):
                raise ValueError(f"Inconsistent process descriptor for {pid}")
            # Orders may share the named routing definition while binding its visits independently.
            process_instance_id = "route-instance-" + sha256_hex((pid, oid, process))
            if process_instance_id in processes:
                raise ValueError(f"Process instance ID collides with another route: {process_instance_id}")
            processes[process_instance_id] = process
        due = datetime.fromisoformat(row["due_at"]) if "due_at" in row else anchor + timedelta(seconds=row["due_s"])
        item = row.get("item_id") or " / ".join(sorted({str(u["attributes"].get("item", "")) for u in primary}))
        orders[oid] = WorkOrder(oid, item, row["quantity"], pid, due.isoformat(), priority=row.get("priority", 0),
                                due_s=int((due - anchor).total_seconds()), tardiness_weight=row["tardiness_weight"],
                                process_instance_id=process_instance_id)
    other = tuple(ops[key] for key in sorted(ops.keys() - listed))
    if other or (not processes and view["processes"].get("parameters")):
        pid = "catalog-" + sha256_hex(other)
        if pid in processes:
            raise ValueError("Process catalog ID collides with an order process")
        processes[pid] = ProcessSpec(pid, sha256_hex(other), other, _process_parameters(view, {}))
    return orders, processes


def _binding(row):
    result = {k: row[k] for k in ("slot_id", "batch_id", "segment_id") if k in row}
    if result and (any(not isinstance(v, str) or not v.strip() for v in result.values())
                   or not all(row.get(k) for k in ("operation_instance_id", "unit_id", "visit_index", "route_version"))):
        raise ValueError("A topology binding needs explicit visit identity")
    return result


def allocations(view):
    plant = view["plant"]
    flow = plant["planning_model"] == "flow_sequence"
    physical = assembly_view(view)
    origin = datetime.fromisoformat(plant["shift_start"]).astimezone(plant_zone(plant["plant_timezone"]))
    shift = origin.strftime("%H:%M:%S")
    quantities = {r["order_id"]: r["quantity"] for r in view["orders"]}
    rows = {}
    for row in view["schedules"]:
        op = record_operation(row, flow and not physical)
        start, end = instant(row["starts_at"]), instant(row["ends_at"])
        minutes = allocation_minutes(datetime.fromisoformat(start), datetime.fromisoformat(end),
                                     shift, plant["plant_timezone"])
        key = row["allocation_id"]
        qty = row["quantity"]
        preserve_quantity = flow or (physical and row.get("unit_id")) or qty != quantities.get(row["order_id"])
        binding = _binding(row)
        record = BoundAllocation if binding else ScheduleAllocation
        rows[key] = record(key, row["order_id"], op, tuple(sorted(row["resource_ids"])),
                           start, end, *minutes, quantity=qty if preserve_quantity else None,
                           **record_identity(row, view), **binding)
    return rows


def executions(view):
    flow = view["plant"]["planning_model"] == "flow_sequence" and not assembly_view(view)
    rows = {}
    for row in view["executions"]:
        data = selected(ExecutionRecord, row)
        data["operation_id"] = record_operation(row, flow)
        data.update(record_identity(row, view))
        for key in ("starts_at", "ends_at", "actual_starts_at", "actual_ends_at"):
            if data.get(key):
                data[key] = instant(data[key])
        binding = _binding(row)
        record = BoundExecution if binding else ExecutionRecord
        rows[data["execution_id"]] = record(**data, **binding)
    return rows


def record_operation(row, flow):
    if flow and not any(k in row for k in ("operation_instance_id", "route_version", "visit_index")):
        return row["operation_id"] + "/" + row["unit_id"]
    return row["operation_id"]


def record_identity(row, view):
    fields = wire_identity(row)
    if ("unit_id" in fields and len(fields) == 1 and view["plant"]["planning_model"] == "discrete_job_shop"
            and legacy_batch(row, view)):
        fields["operation_instance_id"] = row["operation_id"]
    return fields


def legacy_batch(row, view):
    if assembly_view(view):
        return False
    unit = next((u for u in view["units"] if u["unit_id"] == row.get("unit_id")), {})
    return (not unit.get("operation_instances") and len(set(unit.get("route", ()))) == len(unit.get("route", ()))
            and not any(wire_identity(op) for op in view["processes"]["operations"] if op["operation_id"] == row["operation_id"]))


def wire_identity(row):
    return {k: row[k] for k in ("operation_instance_id", "visit_index", "route_version", "unit_id") if k in row}


def trim_identity(row, record, *, discrete=False):
    bound_unit = discrete and record.unit_id and record.operation_id != record.operation_instance_id
    if not bound_unit and record.operation_instance_id == default_instance_id(record.operation_id, record.unit_id, record.visit_index):
        row.pop("operation_instance_id", None)
    if record.visit_index == 1:
        row.pop("visit_index", None)
    if not record.route_version:
        row.pop("route_version", None)
    if not record.unit_id:
        row.pop("unit_id", None)
    return row


def outgoing(rows, view, target):
    from iuos.domain import canonical_json
    import json

    result = []
    quantities = {o["order_id"]: o["quantity"] for o in view["orders"]}
    for record in rows:
        row = {k: v for k, v in json.loads(canonical_json(record)).items() if v is not None and v != ""}
        trim_identity(row, record, discrete=view["plant"]["planning_model"] == "discrete_job_shop")
        if view["plant"]["planning_model"] == "flow_sequence":
            if record.unit_id and not record.operation_id.endswith("/" + record.unit_id):
                row.setdefault("operation_instance_id", record.operation_instance_id)
            else:
                row["operation_id"], row["unit_id"] = row["operation_id"].split("/", 1)
        elif row.get("operation_instance_id") == row["operation_id"] and legacy_batch(row, view):
            row.pop("operation_instance_id")
        if target == "schedule":
            row.pop("start_min")
            row.pop("end_min")
            row.setdefault("quantity", quantities[row["order_id"]])
        result.append(row)
    return result
