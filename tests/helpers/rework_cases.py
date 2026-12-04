"""Physical re-entry cut with one typed station for each operation and two inspection visits."""

from copy import deepcopy

from tests.fakes.coverage_cases import stamp
from tests.fakes.k0_2_snapshots import repeated_inspection


def rework_view(model, *, status="rework", rolling=False):
    view = repeated_inspection()
    view["plant"].update(planning_model=model, horizon_s=24)
    view["orders"][0].update(due_s=24, due_at=stamp(view, 24))
    unit, = view["units"]
    unit.update(status=status, attributes={stage: "standard" for stage in unit["route"]})
    template = view["resources"][0]
    stations = []
    for spec in view["processes"]["operations"]:
        stage = spec["operation_id"]
        spec.update(required_roles=[stage], required_capabilities=[stage], duration_s=2)
        stations.append(dict(deepcopy(template), resource_id="line-" + stage, role=stage, capabilities=[stage]))
    view.update(resources=stations, telemetry=[], materials={"requirements": [], "supplies": []})
    if rolling:
        record_visits(view, 3, running=True)
    return view


def record_visits(view, completed, *, running=False):
    unit, = view["units"]
    for i, binding in enumerate(unit["operation_instances"][:completed + int(running)]):
        start, end = stamp(view, i * 2), stamp(view, i * 2 + 2)
        active = i == completed
        row = dict(binding, execution_id="fact-" + binding["operation_instance_id"], order_id=unit["order_id"],
                   unit_id=unit["unit_id"], state="running" if active else "completed",
                   resource_id="line-" + binding["operation_id"], starts_at=start, ends_at=end, actual_starts_at=start,
                   completed_quantity=0 if active else 1)
        if not active:
            row["actual_ends_at"] = end
        view["executions"].append(row)
    return view
