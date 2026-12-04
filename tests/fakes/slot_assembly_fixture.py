"""Two independent explicit visit trees, using a shared two-slot physical machine."""

from iuos.adapters.southbound_graph import graph_from_cut
from southbound_kit.mock_receiver.validation import validate_wire
from tests.fakes.coverage_cases import FLOW, cut, stamp


def _base(horizon, quota):
    view = cut(FLOW, count=2)
    view.update(protocol_version="1.1", schema_version="1.1", snapshot_id="slots-with-visit-trees",
                buffers=[], control=[], telemetry=[])
    view["plant"]["horizon_s"] = horizon
    parent = view["resources"][0]
    view["resources"] = [parent]
    parent.update(capacity=2, shift_quota=quota)
    parent["layout"]["downstream_ids"] = []
    view["revisions"] = {k: v for k, v in view["revisions"].items() if not k.startswith("control:")}
    process = view["processes"]
    process["operations"] = process["operations"][:1]
    process["sequence_setup"] = {"form": process["sequence_setup"]["form"]}
    view["orders"][0].update(due_s=horizon, due_at=stamp(view, horizon))
    slots = [dict(resource_id=parent["resource_id"], slot_id=s, initial_setup="type") for s in ("A", "B")]
    segment = dict(segment_id="line", planning_model=FLOW, operation_instance_ids=[])
    view["topology"] = dict(slots=slots, segments=[segment], batches=[], handoffs=[])
    return view


def _route(view, row, count):
    uid = row["unit_id"]
    visits = view["topology"]["segments"][0]["operation_instance_ids"]
    row.update(route=["form"] * count, route_version="r1", attributes={"form": "type"}, operation_instances=[])
    for i in range(count):
        vid = f"form/{uid}" + ("/again" if i else "")
        visits.append(vid)
        row["operation_instances"].append(dict(operation_id="form", operation_instance_id=vid, unit_id=uid,
                                               route_version="r1", visit_index=i + 1))


def reentry_cut(horizon=120, quota=4):
    view = _base(horizon, quota)
    for row in view["units"]:
        _route(view, row, 2)
    return view


def assembly_cut(horizon=120, quota=4):
    view = _base(horizon, quota)
    for index, parent in enumerate(tuple(view["units"])):
        _route(view, parent, 1)
        uid = parent["unit_id"]
        child = dict(parent, unit_kind="subassembly", unit_id=f"component-{index}", parent_unit_id=uid)
        _route(view, child, 1)
        child["attributes"]["item_id"] = "module"
        view["units"].append(child)
        slot = dict(slot_id="component", quantity=1, compatible_types=["module"], bound_unit_ids=[child["unit_id"]])
        view["assemblies"].append(dict(parent_unit_id=uid, operation_id="form", kitting_ready=True, slots=[slot]))
    return view


def assembly_graph(view):
    validate_wire("1.1", "snapshot", view)
    return graph_from_cut(view, 78, 10)
