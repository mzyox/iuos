"""Bind the shift's native inputs and software records to one verification snapshot."""

from concurrent.futures import ThreadPoolExecutor

from iuos.domain import PlanningSpec, ProcessSpec, Resource6RNode, ResourceDimension, SemanticGraph, sha256_hex
from iuos.domain.shift_time import local_shift_start, shift_orders
from iuos.domain.flow import FlowSpec
from iuos.domain.flow_requirements import shift_operations
from iuos.domain.occupancy import scope_executions
from iuos.domain.telemetry import latest_telemetry, observed_resource


def _records(port, role, orders, bookings=None):
    if read := getattr(port, "read_snapshot", None):
        rows, tokens = read(orders) if bookings is None else read(orders, bookings=bookings)
    else:
        tokens = port.read_versions(orders)
        rows = port.read_allocations() if role == "schedule" else port.read_executions()
        if tokens != port.read_versions(orders):
            raise ValueError("读取期间派工记录发生变化，请重新获取快照。")
    if set(tokens) != set(orders):
        raise ValueError(f"缺少 {role} 的工单版本，请刷新班次。")
    return rows, {f"{role}:{order}": token for order, token in tokens.items()}


def shift_graph(scene, adapters, order_ids=None, *, bookings=None, telemetry=None, max_spindle_temp_c=78.0):
    orders = {order.order_id: order for order in shift_orders(scene, order_ids)}
    if order_ids is not None and set(order_ids) != orders.keys():
        raise ValueError("班次中有未知订单。")
    plant = scene["plant_namespace"]
    if configure := getattr(adapters.schedule, "configure_resources", None):
        configure({f"{plant}:{line}": line for line in scene["lines"]}, shift_start=scene["shift_start"],
                  plant_timezone=scene["timezone"])
    flow = FlowSpec.from_source(scene)
    resources = {key: Resource6RNode(key, ResourceDimension.EQUIPMENT, line.stage, line.capabilities, capacity=line.capacity,
                                     shift_quota=line.shift_quota, groups=line.groups, telemetry_required=telemetry is not None)
                 for key, line in flow.lines.items()}
    native_states = {key: resource.state for key, resource in resources.items()}
    if telemetry is not None:
        latest = latest_telemetry(telemetry)
        resources = {key: observed_resource(node, latest.get(key), max_spindle_temp_c)
                     for key, node in resources.items()}
    with ThreadPoolExecutor(max_workers=1) as pool:
        aps = pool.submit(_records, adapters.schedule, "schedule", tuple(orders), bookings)
        jobs, mes_versions = _records(adapters.execution, "execution", tuple(orders))
        bookings, aps_versions = aps.result()
    versions = {**aps_versions, **mes_versions}
    schedules = {row.allocation_id: row for row in bookings}
    executions, shared, occupancy = scope_executions(jobs, orders, resources, schedules)
    versions.update(occupancy)
    versions["other_line_bookings"] = sha256_hex({key: row for key, row in schedules.items() if row.order_id not in orders})
    process = ProcessSpec("shift", sha256_hex(scene), shift_operations(flow))
    versions["planning:spec"] = process.version
    spec = PlanningSpec(shift_started_at=local_shift_start(scene).isoformat(), plant_timezone=scene["timezone"],
                        horizon_s=scene["horizon_s"], flow=flow)
    return SemanticGraph(plant, resources=resources, orders=orders, processes={process.process_id: process},
                         schedules=schedules, executions=executions, shared_executions=shared,
                         version_tokens=versions, planning=spec, telemetry=telemetry or (), native_resource_states=native_states)
