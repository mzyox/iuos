"""Forge concrete assignments, keeping flow dispatch and its wire result in agreement."""

from dataclasses import replace
from datetime import datetime, timedelta
from math import ceil

from iuos.domain.canonical import _normalize
from iuos.engine.flow_dispatch import scheduled_flow_operations


def schedule_rows(graph, plan):
    flow = graph.planning.flow
    if flow:
        raw = _normalize(plan.flow_result)
        rows = [dict(line=line, stage=flow.lines[line].stage, owner=row["unit"], wire=row)
                for line, work in raw["stages"].items() for row in work]
    else:
        raw = None
        rows = [dict(line=op.resource_ids[0], stage=op.operation_id, owner=op.order_id,
                     wire=dict(start_s=op.start_s, end_s=op.end_s), spec=op) for op in plan.operations]
    return raw, rows


def retime(row, start):
    wire = row["wire"]
    duration = wire["end_s"] - wire["start_s"]
    wire.update(start_s=start, end_s=start + duration)


def project(graph, plan, raw, rows):
    if raw is not None:
        raw["stages"] = {line: [] for line in graph.planning.flow.lines}
        for row in sorted(rows, key=lambda r: r["wire"]["start_s"]):
            raw["stages"][row["line"]].append(row["wire"])
        raw["makespan_s"] = max(row["wire"]["end_s"] for row in rows if row["stage"] == "finish")
        ops = scheduled_flow_operations(graph.planning.flow, raw)
        return replace(plan, operations=ops, flow_result=raw, makespan_s=raw["makespan_s"],
                       makespan_min=ceil(raw["makespan_s"] / 60))
    origin = datetime.fromisoformat(graph.planning.shift_started_at)
    ops = []
    for row in rows:
        start, end = row["wire"]["start_s"], row["wire"]["end_s"]
        ops.append(replace(row["spec"], resource_ids=(row["line"],), start_s=start, end_s=end,
                           starts_at=(origin + timedelta(seconds=start)).isoformat(),
                           ends_at=(origin + timedelta(seconds=end)).isoformat(),
                           start_min=ceil(start / 60), end_min=ceil(end / 60)))
    return replace(plan, operations=ops, makespan_s=max(o.end_s for o in ops),
                   makespan_min=ceil(max(o.end_s for o in ops) / 60))


def _forge_claim(plan, domain):
    claims = [dict(r) for r in plan.material_lot_allocations]
    if domain == "material_consume_at_end":
        claims[0].update(consume_at="start", consume_s=claims[0]["consume_s"] - 60)
    elif domain == "earmarked_supply":
        claims[0]["supply_id"] = "other-earmark"
    elif domain == "multi_warehouse_overlap":
        restricted = next(c for c in claims if c["demand_id"] != "overlap")
        restricted.update(supply_id="west-lot", warehouse_id="west")
    else:
        claims[0]["order_id"] = "other-order"
    projections = dict(flow_result={**plan.flow_result, "material_lot_allocations": claims}) if plan.flow_result else {}
    return replace(plan, material_lot_allocations=tuple(claims), **projections)


def forge(graph, plan, domain):
    if domain == "assembly_rebinding":
        return replace(plan, pending_external_actions=(), dispatch_executable=True)
    if domain in ("unit_rework_repair", "flow_reentry"):
        raw = _normalize(plan.flow_result)
        if raw:
            raw["stages"] = {line: [r for r in rows if r["visit_index"] != 2] for line, rows in raw["stages"].items()}
        return replace(plan, operations=tuple(op for op in plan.operations if op.visit_index != 2), flow_result=raw)
    if domain in ("assembly_kitting", "subassembly_routing"):
        return _forge_marriage(graph, plan, domain)
    if domain in ("material_consume_at_end", "earmarked_supply", "multi_warehouse_overlap", "order_scoped_material"):
        return _forge_claim(plan, domain)
    return _forge_schedule(graph, plan, domain)


def _forge_buffer(first, last, domain):
    for i, row in enumerate(first):
        retime(row, 60 * i)
    if domain == "buffer_intake_window":
        return
    positions = {row["owner"]: i for i, row in enumerate(first)}
    for row in last:
        i = positions[row["owner"]]
        start = 300 + 60 * i if domain == "finite_buffer" else 180 - 60 * i
        retime(row, start)


def _forge_schedule(graph, plan, domain):
    raw, rows = schedule_rows(graph, plan)
    stages = {stage: sorted((r for r in rows if r["stage"] == stage), key=lambda r: r["wire"]["start_s"])
              for stage in ("form", "finish")}
    first, last = stages["form"], stages["finish"]
    if domain == "unit_hold_scrapped":
        first[0]["line"] = "machine-form"
    elif domain in ("resource_assignment", "flow_operation_assignment"):
        first[0]["line"] = "parallel-form"
    elif domain == "shift_quota":
        for row in first:
            row["line"] = "machine-form"
    elif domain in ("resource_non_overlap", "multi_capacity_resource"):
        for row in first:
            retime(row, 0)
    elif domain == "unavailable_windows":
        retime(first[0], 0)
    elif domain == "max_wait_s":
        pred = next(r for r in first if r["owner"] == last[-1]["owner"])
        retime(last[-1], pred["wire"]["end_s"] + 1)
    elif domain in ("precedence", "operation_dag", "min_lag", "flow_operation_lag"):
        predecessor = "prep" if domain == "operation_dag" else "form"
        pred = next(row for row in rows if row["stage"] == predecessor and row["owner"] == last[0]["owner"])
        wait = -1 if domain in ("precedence", "operation_dag") else 74
        retime(last[0], pred["wire"]["end_s"] + wait)
    elif domain in ("finite_buffer", "buffer_fifo_order", "buffer_intake_window"):
        _forge_buffer(first, last, domain)
    elif domain == "execution_locks":
        retime(first[0], 5)
    elif domain == "hard_deadline":
        retime(last[-1], 4800)
    elif domain == "soft_deadline":
        forged = project(graph, plan, raw, rows)
        if raw:
            raw.update(tardiness_s={}, total_tardiness_s=0)
            forged = replace(forged, flow_result=raw)
        return replace(forged, tardiness_s={}, total_tardiness_s=0)
    elif domain in ("time_phased_material", "intermediate_material_issue", "bom_components"):
        group = first if domain == "intermediate_material_issue" else last
        # This is the order (or unit option) with a scheduled issue at or after receipt.
        target = next(r for r in group if r["wire"]["start_s"] >= 600 and (raw or r["owner"] == "ORDER-A"))
        retime(target, 599)
    elif domain == "unit_routing":
        rows.remove(last[0])
    elif domain == "resource_cycle_s":
        first[0]["wire"]["end_s"] += 1
    elif domain == "sequence_setup":
        retime(first[0], 0)
    elif domain in ("run_length_bounds", "sliding_window_caps"):
        units = {u.id: u for u in graph.planning.flow.units}
        if domain == "run_length_bounds":
            ordered = sorted(last, key=lambda r: units[r["owner"]].attributes["finish"])
        else:
            ordered = sorted(last, key=lambda r: bool(units[r["owner"]].options), reverse=True)
        for i, row in enumerate(ordered):
            retime(row, 600 + 60 * i)
    else:
        raise KeyError(domain)
    return project(graph, plan, raw, rows)


def _forge_marriage(graph, plan, domain):
    raw, rows = schedule_rows(graph, plan)
    if domain == "subassembly_routing":
        rows = [r for r in rows if r["stage"] != "battery"]
    else:
        retime(next(r for r in rows if r["stage"] == "marriage"), 0)
    if raw is None:
        return project(graph, plan, raw, rows)
    raw["stages"] = {line: [r["wire"] for r in rows if r["line"] == line] for line in raw["stages"]}
    ops = scheduled_flow_operations(graph.planning.flow, raw)
    return replace(plan, operations=ops, flow_result=raw)
