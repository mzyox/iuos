"""Compare complete batch phase and visit clocks without feeding finish times into replay."""

from collections import Counter
import json

from twin_hub.common import second

from .batch_input import CLOCKS, number
from .batch_trace import batch_track
from .trace_guard import Storage, check_horizon, check_scope


def _normalize(rows, key, offset):
    indexed = {}
    for row in rows:
        ident = row[key]
        if ident in indexed:
            raise ValueError("Repeated batch or visit in replay")
        item = {k: number(v) + offset if k in CLOCKS else v for k, v in row.items()}
        if key == "batch_id":
            item["member_instance_ids"] = sorted(item["member_instance_ids"])
        else:
            item.setdefault("batch_id", "")
            item.setdefault("quantity", 1)
            if type(item["locked"]) is not bool or number(item["visit_index"]) < 1 or number(item["quantity"]) != 1:
                raise ValueError("Missing or invalid physical batch visit")
        indexed[ident] = item
    return indexed


def _instructions(ref, phases):
    rows = []
    for row in ref["operations"]:
        hint = {k: v for k, v in row.items() if k not in ("locked", "end_s", "release_s")}
        if bid := row.get("batch_id"):
            phase = phases[bid]
            hint["batch_phase"] = {k: phase[k] for k in ("batch_id", "load_start_s", "start_s", "unload_start_s")}
        rows.append(hint)
    if not rows or not phases:
        raise ValueError("A batch comparison requires every physical visit and phase")
    return rows


def _events(cut, batches, operations, offset):
    expected = Counter()
    clocks = dict(batch_load_start="load_start_s", batch_load_end="load_end_s", batch_process_start="start_s",
                  batch_process_end="end_s", batch_unload_start="unload_start_s", batch_release="release_s")
    for bid, batch in batches.items():
        for kind, clock in clocks.items():
            expected[kind, bid, batch[clock] + offset] += 1
    terminal = {u["operation_instances"][-1]["operation_instance_id"] for u in cut["units"]}
    for iid, op in operations.items():
        expected["operation_start", iid, op["start_s"] + offset] += 1
        expected["operation_complete", iid, op["end_s"] + offset] += 1
        if iid in terminal:
            expected["unit_complete", iid, op["release_s"] + offset] += 1
    return expected


def _observed(trace, phases, operations):
    observed, order = Counter(), {}
    completed = set()
    phases_in_order = ("batch_load_start", "batch_load_end", "batch_process_start", "batch_process_end",
                       "batch_unload_start", "batch_release")
    for event in trace["events"]:
        kind = event["kind"]
        if kind in ("buffer_enter", "buffer_exit"):
            continue
        if kind in phases_in_order:
            key = event["batch_id"]
            expected = phases[key]
            if phases_in_order.index(kind) != order.get(key, 0):
                raise ValueError("Batch phase order changed")
            order[key] = order.get(key, 0) + 1
        else:
            key = event["operation_instance_id"]
            expected = operations[key]
            if kind == "operation_complete":
                completed.add(key)
            if kind == "unit_complete" and key not in completed:
                raise ValueError("Premature batch member completion")
        identity = {k: v for k, v in event.items() if k not in ("offset_s", "kind")}
        reference = {k: v for k, v in expected.items() if k not in CLOCKS}
        if "member_instance_ids" in identity:
            identity["member_instance_ids"] = sorted(identity["member_instance_ids"])
        if json.dumps(identity, sort_keys=True) != json.dumps(reference, sort_keys=True):
            raise ValueError("Batch event identity mismatch")
        observed[kind, key, event["offset_s"]] += 1
    return observed


def compare_batch(cut, ref, binding):
    check_scope(cut, ref["selected_order_ids"])
    fields = {"binding", "selected_order_ids", "batches", "operations", "material_lot_allocations", "buffer_events"}
    hybrid = cut["plant"]["planning_model"] == "hybrid_plant"
    if hybrid:
        fields.add("handoffs")
    if (set(ref) != fields or ref["binding"] != binding or ref["material_lot_allocations"] != []
            or not hybrid and ref["buffer_events"] != []
            or sorted(ref["selected_order_ids"]) != sorted(o["order_id"] for o in cut["orders"])):
        raise ValueError("Incomplete or unbound batch reference")
    offset = second(cut["plant"]["shift_start"]) - second(cut["as_of"])
    phases = _normalize(ref["batches"], "batch_id", 0)
    operations = _normalize(ref["operations"], "operation_instance_id", 0)
    trace = batch_track(cut, _instructions(ref, phases), {}, instructions_only=True)
    if trace["violations"]:
        return dict(passed=False, category="simulation", difference=trace["violations"])
    check_horizon(cut, trace, offset)
    if trace["material_lot_allocations"] != []:
        raise ValueError("Unexpected batch material consumption")
    for name, key, expected in (("operations", "operation_instance_id", operations), ("batches", "batch_id", phases)):
        actual = _normalize(trace[name], key, -offset)
        if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
            return dict(passed=False, category="trace_mismatch", difference=dict(field=name))
    if hybrid:
        _compare_fifo(cut, ref, trace, operations, offset)
    elif any(e["kind"] in ("buffer_enter", "buffer_exit") for e in trace["events"]):
        raise ValueError("Unexpected batch transfer")
    observed = _observed(trace, phases, operations)
    if observed != _events(cut, phases, operations, offset):
        return dict(passed=False, category="trace_mismatch", difference=dict(field="events"))
    return dict(passed=True, category="equivalent", shift_offset_s=offset, binding=binding,
                visits=len(operations), batches=len(phases), buffer_events=len(ref["buffer_events"]),
                **({"handoffs": len(ref["handoffs"])} if hybrid else {}))

def _same(a, b):
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def _compare_fifo(cut, ref, trace, operations, offset):
    handoffs = [dict(row, available_s=number(row["available_s"]) - offset,
                     withdrawn_s=number(row["withdrawn_s"]) - offset) for row in trace["handoffs"]]
    if not _same(handoffs, ref["handoffs"]):
        raise ValueError("Handoff provenance or withdrawal clock changed")
    source = {h["handoff_id"]: h for h in handoffs}
    storage, ledger = Storage(cut), []
    withdrawn, released = set(), set()
    targets = {h["target_instance_id"] for h in handoffs}
    for event in trace["events"]:
        kind = event["kind"]
        if kind == "batch_release":
            released.update(event["member_instance_ids"])
        if kind == "operation_start" and event["operation_instance_id"] in targets:
            if event["operation_instance_id"] not in withdrawn:
                raise ValueError("Downstream start precedes physical withdrawal")
        if kind not in ("buffer_enter", "buffer_exit"):
            continue
        record = source[event["handoff_id"]]
        entering = kind == "buffer_enter"
        iid = record["source_instance_id" if entering else "target_instance_id"]
        expected = record["available_s" if entering else "withdrawn_s"]
        if (record["source_instance_id"] not in released or event["offset_s"] - offset != expected
                or record["lot_id"] != event["lot_id"] or record["buffer_id"] != event["buffer_id"]
                or event["operation_instance_id"] != iid or event["unit_id"] != operations[iid]["unit_id"]
                or event["order_id"] != operations[iid]["order_id"] or storage.apply(event) != number(event["quantity_after"])):
            raise ValueError("Invalid handoff identity, capacity or transfer time")
        if not entering:
            withdrawn.add(iid)
        ledger.append({k: event[k] for k in ("kind", "buffer_id", "handoff_id", "lot_id", "quantity_after")})
        ledger[-1]["at_s"] = expected
    if len(ledger) != 2*len(handoffs) or storage.positions or not _same(ledger, ref["buffer_events"]):
        raise ValueError("Transfer ledger mismatch or unreconciled final inventory")
