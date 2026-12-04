"""One physical machine, one stage, two simultaneous visits forced by a 60s shift."""

from iuos.adapters.southbound_graph import graph_from_cut
from southbound_kit.mock_receiver.validation import validate_wire
from tests.fakes.coverage_cases import cut, FLOW, stamp


def slot_cut(*, quota=2):
    view = cut(FLOW, count=2)
    view.update(protocol_version="1.1", schema_version="1.1", snapshot_id="k31-two-slots",
                buffers=[], control=[], telemetry=[])
    view["plant"]["horizon_s"] = 60
    parent = view["resources"][0]
    view["resources"] = [parent]
    parent.update(capacity=2, shift_quota=quota)
    parent["layout"]["downstream_ids"] = []
    view["revisions"] = {k: v for k, v in view["revisions"].items() if not k.startswith("control:")}
    stage = parent["role"]
    view["processes"]["operations"] = view["processes"]["operations"][:1]
    view["processes"]["sequence_setup"] = {stage: view["processes"]["sequence_setup"][stage]}
    view["orders"][0].update(due_s=60, due_at=stamp(view, 60))
    visits = []
    for row in view["units"]:
        uid = row["unit_id"]
        vid = f"{stage}/{uid}"
        visits.append(vid)
        row.update(route=[stage], route_version="r1", attributes={stage: "type"},
                   operation_instances=[dict(operation_id=stage, operation_instance_id=vid,
                                             unit_id=uid, route_version="r1", visit_index=1)])
    slots = [dict(resource_id=parent["resource_id"], slot_id=s, initial_setup="type") for s in ("A", "B")]
    segment = dict(segment_id="line", planning_model=FLOW, operation_instance_ids=visits)
    view["topology"] = dict(slots=slots, segments=[segment], batches=[], handoffs=[])
    return view


def slot_graph(**options):
    view = slot_cut(**options)
    validate_wire("1.1", "snapshot", view)
    return graph_from_cut(view, 78, 10)
