"""Small protocol cuts for capacity migration and repeated operation visits."""

from tests.fakes.k0_snapshots import schedulable_view


def twice_through_flow():
    view = schedulable_view("flow_sequence")
    view["plant"]["capacity_semantics"] = "concurrent_v2"
    view["orders"][0]["quantity"] = 2
    view["units"].append(dict(view["units"][0], unit_id="unit-two"))
    view["buffers"][0]["capacity"] = view["buffers"][0]["lanes"][0]["capacity"] = 1
    for resource in view["resources"]:
        resource.update(capacity=1, shift_quota=None)
    return view


def repeated_inspection():
    view = schedulable_view("discrete_job_shop")
    view["plant"]["capacity_semantics"] = "concurrent_v2"
    view["orders"][0].update(order_id="SO-01", process_id="repair-route", process_version="v2")
    view["orders"][0]["quantity"] = 1
    machine = view["resources"][0]
    machine.update(role="station", capacity=1, shift_quota=None)
    machine["layout"].update(upstream_ids=[], downstream_ids=[])
    view.update(resources=[machine], control=[], buffers=[])
    view["revisions"] = {"schedule:SO-01": "s1", "execution:SO-01": "e1", "order:SO-01": "o1"}
    route = ["prepare", "inspect", "repair", "inspect", "trim"]
    unit = view["units"][0]
    unit.update(unit_id="U", order_id="SO-01", route=route, route_version="revision-2")
    visits = [1, 1, 1, 2, 1]
    unit["operation_instances"] = [
        dict(operation_id=name, operation_instance_id=f"U-{name}-{n}", visit_index=n, route_version="revision-2")
        for name, n in zip(route, visits)]
    edges = {"prepare": [], "inspect": ["prepare"], "repair": ["inspect"], "trim": ["inspect"]}
    view["processes"].update(operations=[
        dict(operation_id=op, required_roles=["station"], required_capabilities=["type"], duration_s=10,
             min_lag_s=0, parameters={}, predecessor_ids=before) for op, before in edges.items()])
    return view
