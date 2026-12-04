"""In-memory protocol snapshots for K0.1 fidelity and scheduling regressions."""

from datetime import UTC, datetime

from iuos.adapters.southbound_graph import graph_from_cut
from tests.fakes.automotive_emitter.model import example
from tests.fakes.twin_planning import view_for


def translate(view):
    return graph_from_cut(view, 78, 10)


def schedulable_view(model):
    view = view_for(model)
    view["telemetry"] = []
    for resource in view["resources"]:
        resource.update(telemetry_required=False, capacity=1)
        resource.pop("max_run", None)
    view["processes"]["run_length_bounds"] = {}
    if model == "discrete_job_shop":
        view["processes"]["sequence_setup"] = {}
    return view


def locked_view(fixture):
    view = example(fixture)
    allocation = view["conformance"]["schedule"]
    view["schedules"] = [allocation.copy()]
    execution = {key: allocation[key] for key in ("order_id", "operation_id", "unit_id", "starts_at", "ends_at")}
    view["executions"] = [dict(execution, execution_id="tracked", resource_id=allocation["resource_ids"][0],
                               state="running", actual_starts_at=allocation["starts_at"], completed_quantity=0)]
    return view


def utc_string(stamp):
    return datetime.fromisoformat(stamp).astimezone(UTC).isoformat().replace("+00:00", "Z")
