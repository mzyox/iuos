"""Protocol v1.1 cuts for the opt-in discrete scheduling tests."""

from copy import deepcopy

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.engine.solver import plan_schedule
from southbound_kit.mock_receiver.validation import validate_wire
from tests.fakes.coverage_cases import JOB, cut, stamp


def _base(count, horizon, *, buffered=False):
    view = cut(JOB, count=count)
    view.update(protocol_version="1.1", schema_version="1.1", snapshot_id="discrete-extensions",
                control=[], telemetry=[])
    view["plant"]["horizon_s"] = horizon
    view["revisions"] = {k: v for k, v in view["revisions"].items() if not k.startswith("control:")}
    for order in view["orders"]:
        order.update(due_s=horizon, due_at=stamp(view, horizon))
    for op in view["processes"]["operations"]:
        op["duration_s"] = 10
    if not buffered:
        view["buffers"] = []
        view["resources"] = view["resources"][:1]
        view["resources"][0]["layout"]["downstream_ids"] = []
        view["processes"]["operations"] = view["processes"]["operations"][:1]
        for u in view["units"]:
            u.update(route=["form"], attributes={"form": "type"})
    return view


def cycle_cut(count=1, horizon=90, *, auxiliary=True):
    view = _base(count, horizon)
    first = view["resources"][0]
    first["metrics"] = dict(power_kw=36)
    fast = dict(deepcopy(first), resource_id="fast-form", metrics=dict(power_kw=360))
    view["resources"].append(fast)
    op = view["processes"]["operations"][0]
    op["parameters"]["resource_cycle_s"] = {"machine-form": 30, "fast-form": 12}
    if auxiliary:
        crew = dict(deepcopy(first), resource_id="operator", dimension="human", role="crew", metrics=dict(power_kw=36))
        view["resources"].append(crew)
        op["required_roles"].append("crew")
    return view


def setup_cut(count=2, horizon=90):
    view = _base(count, horizon)
    view["resources"][0]["initial_setup"] = "red"
    for index, unit in enumerate(view["units"]):
        unit["attributes"]["form"] = "red" if index == 0 else "blue"
    stay = dict(duration_s=0, cost=0)
    view["processes"]["sequence_setup"] = {"form": {
        "red": {"red": dict(stay), "blue": dict(duration_s=7, cost=3)},
        "blue": {"blue": dict(stay), "red": dict(duration_s=11, cost=5)}}}
    return view


def intake_cut(count=2, horizon=90, *, width=20, limit=1, quantity=1):
    view = _base(count, horizon, buffered=True)
    zone = view["buffers"][0]
    capacity = count * quantity
    zone.update(intake_window_s=width, intake_limit=limit, kind="random_access", capacity=capacity,
                resequence_policy=dict(allow_resequence=True, max_swap_window=capacity))
    zone["lanes"][0]["capacity"] = capacity
    for resource in view["resources"]:
        resource["capacity"] = count
    for index, order in enumerate(view["orders"]):
        order["quantity"] = quantity
        source = view["units"][index]
        for n in range(1, quantity):
            view["units"].append(dict(deepcopy(source), unit_id=f"batch-{index}-unit-{n}"))
    return view


def discrete_graph(view):
    validate_wire("1.1", "snapshot", view)
    return graph_from_cut(view, 78, 10)


def candidate(view, second=0, objective="makespan", **options):
    view["captured_at"] = view["as_of"] = stamp(view, second)
    return plan_schedule(discrete_graph(view), objective=objective, as_of=view["as_of"],
                         approval_lead_seconds=0, **options)


def actual(view, index=0, *, start=0, end=None, rid="machine-form", resources=None, duration=10, operation="form"):
    order = view["orders"][index]
    row = dict(execution_id=f"fact-{operation}-{index}", order_id=order["order_id"], operation_id=operation,
               resource_id=rid, state="running", completed_quantity=0, actual_starts_at=stamp(view, start),
               starts_at=stamp(view, start), ends_at=stamp(view, start + duration))
    if end is not None:
        row.update(state="completed", completed_quantity=order["quantity"], actual_ends_at=stamp(view, end))
    view["executions"].append(row)
    if resources:
        view["schedules"].append(dict(allocation_id=f"booking-{operation}-{index}", order_id=order["order_id"],
                                      operation_id=operation, resource_ids=resources, starts_at=row["starts_at"],
                                      ends_at=row["ends_at"], quantity=order["quantity"]))
    return row
