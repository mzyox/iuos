"""Two-stage physical hybrid cut with actual closed batches and a finite transfer lane."""
from tests.fakes.batch_fixture import batch_cut
from tests.fakes.coverage_cases import JOB, FLOW, cut, stamp
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.engine.solver import plan_schedule
from southbound_kit.mock_receiver.validation import validate_wire


def hybrid_cut(groups=1, size=2, horizon=80, *, capacity=2, slots=2, available=18, interval=5, transfer=2):
    w = batch_cut(groups, size, horizon, suffix=True)
    w["snapshot_id"] = "hybrid-batch-flow"
    w["plant"]["planning_model"] = "hybrid_plant"
    w["resources"][-1]["capacity"] = slots
    t = w["topology"]
    t["slots"] = [dict(resource_id="machine-finish", slot_id=f"slot-{i}", initial_setup="type") for i in range(slots)]
    upstream, downstream = [], []
    for i, unit in enumerate(w["units"]):
        a, b = [v["operation_instance_id"] for v in unit["operation_instances"]]
        upstream.append(a)
        downstream.append(b)
        t["handoffs"].append(dict(handoff_id=f"handoff-{i}", source_instance_id=a, target_instance_id=b,
                                  material_id="body", quantity=1, stock_uom="ea", transfer_s=transfer,
                                  available_s=available+interval*(i//size), buffer_id="queue", lot_id=f"lot-{i}",
                                  output_quantity=1, input_quantity=1))
    t["segments"] = [dict(segment_id=sid, planning_model=model, operation_instance_ids=ids)
                     for sid, model, ids in (("prep", JOB, upstream), ("finish", FLOW, downstream))]
    zone = cut(JOB)["buffers"][0]
    zone.update(upstream_ids=[b["resource_id"] for b in t["batches"]], capacity=capacity)
    zone["lanes"][0]["capacity"] = capacity
    for resource in w["resources"][:groups]:
        resource["layout"]["downstream_ids"] = ["queue"]
    w["resources"][-1]["layout"]["upstream_ids"] = ["queue"]
    w["buffers"] = [zone]
    return w


def hybrid_graph(w):
    validate_wire("1.1", "snapshot", w)
    return graph_from_cut(w, 78, 10)


def hybrid_candidate(w, second=0, **options):
    w["captured_at"] = w["as_of"] = stamp(w, second)
    return plan_schedule(hybrid_graph(w), as_of=w["as_of"], **options)
