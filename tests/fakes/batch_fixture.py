"""Strict unit-addressed production batches with a shared handling station."""

from copy import deepcopy

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import sha256_hex
from iuos.engine.solver import plan_schedule
from southbound_kit.mock_receiver.validation import validate_wire
from tests.fakes.coverage_cases import JOB, cut, stamp


def membership(row):
    return sha256_hex([row["batch_id"], row["resource_id"], row["stock_uom"], row["recipe_family"],
                       sorted(row["member_instance_ids"])])


def _machine(source, rid):
    row = dict(deepcopy(source), resource_id=rid, capacity=1, shift_quota=None)
    row["layout"].update(upstream_ids=[], downstream_ids=[])
    return row


def batch_cut(groups=1, size=2, horizon=80, *, suffix=False):
    view = cut(JOB, count=groups * size)
    view.update(protocol_version="1.1", schema_version="1.1", snapshot_id="whole-batch-cycle",
                control=[], telemetry=[], buffers=[])
    view["plant"]["horizon_s"] = horizon
    view["revisions"] = {k: v for k, v in view["revisions"].items() if not k.startswith("control:")}
    first, last = view["resources"]
    machines = [_machine(first, "machine-form" + (f"-{i+1}" if i else "")) for i in range(groups)]
    handler = dict(_machine(first, "handler"), dimension="human", role="handling")
    view["resources"] = [*machines, handler] + ([_machine(last, "machine-finish")] if suffix else [])
    ops = view["processes"]["operations"]
    ops[0]["duration_s"], ops[1]["duration_s"] = 10, 4
    if not suffix:
        view["processes"]["operations"] = ops[:1]
    for order in view["orders"]:
        order.update(due_s=horizon, due_at=stamp(view, horizon))
    visits, batches = [], []
    for index, unit in enumerate(view["units"]):
        uid = unit["unit_id"]
        unit.update(route=["form", "finish"] if suffix else ["form"], route_version="r1", operation_instances=[])
        for op in unit["route"]:
            vid = f"{op}/{uid}"
            visits.append(vid)
            unit["operation_instances"].append(dict(operation_id=op, operation_instance_id=vid,
                                                     unit_id=uid, visit_index=1, route_version="r1"))
    for index, machine in enumerate(machines):
        units = view["units"][index*size:(index+1)*size]
        members = [u["operation_instances"][0]["operation_instance_id"] for u in units]
        row = dict(batch_id=f"batch-{index+1}", resource_id=machine["resource_id"], stock_uom="ea",
                   recipe_family="type", member_instance_ids=members)
        row["cycle"] = dict(min_load=size, max_load=size, load_s=3, process_s=10, unload_s=2,
                            handling_resource_id="handler", load_windows_s=[[0, horizon]], unload_windows_s=[[0, horizon]],
                            state="formed", actual={}, membership_sha256=membership(row))
        batches.append(row)
    segment = dict(segment_id="line", planning_model=JOB, operation_instance_ids=visits)
    view["topology"] = dict(slots=[], segments=[segment], batches=batches, handoffs=[])
    return view


def report(view, state, *, index=0, start=0, wait=0, waiting=False):
    cycle = view["topology"]["batches"][index]["cycle"]
    a = start + cycle["load_s"]
    b = a + cycle["process_s"]
    stops = dict(load_start_s=start, load_end_s=a, start_s=a, end_s=b,
                 unload_start_s=b+wait, release_s=b+wait+cycle["unload_s"])
    size = dict(formed=0, loading=1, running=4 if waiting else 3, unloading=5, completed=6, failed=0)[state]
    cycle.update(state=state, actual=dict(list(stops.items())[:size]))
    if start < 0:
        cycle["load_windows_s"][0][0] = start
        cycle["unload_windows_s"][0][0] = start
    return cycle


def batch_graph(view):
    validate_wire("1.1", "snapshot", view)
    return graph_from_cut(view, 78, 10)


def candidate(view, second=0, **options):
    view["captured_at"] = view["as_of"] = stamp(view, second)
    return plan_schedule(batch_graph(view), as_of=view["as_of"], **options)
