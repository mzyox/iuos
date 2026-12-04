"""Build typed planning inputs from the scheduling benchmark catalog."""

from datetime import datetime, timedelta
import json
from pathlib import Path

from iuos.adapters.shift_graph import shift_graph
from iuos.domain import (
    ControlSnapshot, ExecutionRecord, InterStageBuffer, MaterialDemand, MaterialSupply,
    OperationSpec, OperationalState, PlanningSpec, ProcessSpec, Resource6RNode, ResourceDimension,
    SemanticGraph, TelemetrySample, TimePhasedMaterials, WorkOrder,
)
from iuos.domain.telemetry import observed_resource
from tests.fakes.industrial import build_fake_bundle


BOOK = json.loads((Path(__file__).resolve().parents[2] / "deploy/scenarios/scheduling_benchmarks.json")
                  .read_text(encoding="utf-8"))


def stamp(origin, seconds):
    return (datetime.fromisoformat(origin) + timedelta(seconds=seconds)).isoformat()


def records(rows, origin):
    result = {}
    for row in rows:
        order, operation = row["order"], row["operation"]
        key = f"{order}/{operation}"
        start, end = (stamp(origin, t) for t in row["planned_s"])
        actual = [stamp(origin, t) for t in row.get("actual_s", ())]
        result[key] = ExecutionRecord(key, order, operation, row["state"], int(row["state"] == "completed"),
                                      row["resource"], "v1", start, end, row.get("unit", ""), *actual)
    return result


def discrete_graph(case):
    source = BOOK["job_inputs"][case["input"]]
    origin = BOOK["shift_started_at"]
    orders = {row["id"]: WorkOrder(row["id"], "part", 1, row.get("process", "route"), "",
                                   due_s=row["due_s"], tardiness_weight=row.get("weight", 1))
              for row in case["orders"]}
    processes = {}
    for key, route in source["processes"].items():
        operations = tuple(OperationSpec(op["id"], op["id"], duration_s=op["duration_s"],
                                         required_capabilities={op["skill"]}, predecessor_ids=op.get("after", ()),
                                         min_lag_s=op.get("lag_s", 0)) for op in route)
        processes[key] = ProcessSpec(key, "v1", operations)
    resources, telemetry = {}, []
    for rid, row in source["resources"].items():
        sample = TelemetrySample(rid, origin, OperationalState.IDLE,
                                 {"spindle_temp_c": case.get("temperature_c", {}).get(rid, 30)})
        node = Resource6RNode(rid, ResourceDimension.EQUIPMENT, "machine", {row["skill"]},
                              metrics={"power_kw": row.get("power_kw", 0)})
        resources[rid] = observed_resource(node, sample, 78)
        telemetry.append(sample)
    project = tuple(case.get("plc_project", ()))
    controls = {rid: ControlSnapshot(rid, "v1", origin, project_resources=project) for rid in project}
    stock = TimePhasedMaterials(tuple(MaterialDemand(**r) for r in case.get("demand", ())),
                                tuple(MaterialSupply(**r) for r in case.get("supply", ())))
    buffers = tuple(InterStageBuffer(**row) for row in case.get("buffers", ()))
    planning = PlanningSpec(origin, "UTC", case["horizon_s"], buffers, stock)
    return SemanticGraph(BOOK["plant_namespace"], resources, orders=orders, processes=processes,
                         telemetry=telemetry, control=controls, planning=planning,
                         executions=records(case.get("events", ()), origin))


def graph_for(case):
    if case["strategy"] == "flow_sequence":
        scene = {**BOOK["flow_input"], "orders": case["orders"]}
        events = records(case.get("events", ()), BOOK["shift_started_at"])
        return shift_graph(scene, build_fake_bundle(executions=events.values()))
    return discrete_graph(case)


def options_for(graph, case):
    origin = graph.planning.shift_started_at
    options = dict(strategy=case["strategy"], objective=case["objective"],
                   allow_tardiness=case.get("allow_tardiness", False))
    if "as_of_s" in case:
        options["as_of"] = stamp(origin, case["as_of_s"])
    if "outage" in case:
        resource, start, end = case["outage"]
        options["ad_hoc_unavailable_windows"] = [dict(resource_id=resource, starts_at=stamp(origin, start),
                                                      ends_at=stamp(origin, end), reason="maintenance")]
    return options
