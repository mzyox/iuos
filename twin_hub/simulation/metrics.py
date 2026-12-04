"""Integrate half-open station intervals and physical unit movements up to a playback second."""

from collections import Counter, defaultdict

from southbound_kit.mock_receiver.topology import normalized_resources
from twin_hub.common import second


REASONS = ("upstream_wait", "soak_wait", "marriage_wait", "material_wait")


def station_metrics(snapshot, raw, at):
    horizon = min(at, raw["horizon_s"])
    capacities = {r["resource_id"]: r["capacity"] for r in normalized_resources(snapshot)}
    rows = {rid: dict(available_s=horizon * capacity, running_s=0,
                                    blocking_time_s=0, setup_time_s=0, starvation_time_s=0)
            for rid, capacity in capacities.items()}
    for rid, history in raw["historical_utilization"].items():
        rows[rid]["available_s"] += history["available_s"]
        rows[rid]["running_s"] += history["running_s"]
    reasons = dict.fromkeys(REASONS, 0)
    buffers = Counter()
    blocked_jobs = set()
    for interval in raw["intervals"]:
        state, rid = interval["state"], interval["resource_id"]
        edge = horizon if state in ("running", "down", "starved") else at
        duration = max(0, min(edge, interval["end_s"]) - max(0, interval["start_s"]))
        row = rows[rid]
        if state == "down":
            row["available_s"] -= duration * (1 if "slot_id" in interval else capacities[rid])
        elif state == "running":
            row["running_s"] += duration
        elif state == "setup":
            row["setup_time_s"] += duration
        elif state == "blocked":
            row["blocking_time_s"] += duration
            # A fixture and a machine holding the same unit cause one delayed transfer.
            key = (interval["unit_id"], interval.get("operation_instance_id", interval["operation_id"]),
                   interval["start_s"], interval["end_s"])
            if key not in blocked_jobs:
                buffers[interval["buffer_id"]] += duration
                blocked_jobs.add(key)
        elif state == "starved":
            row["starvation_time_s"] += duration
            reasons[interval["reason"]] += duration
    total = Counter()
    for row in rows.values():
        total.update(row)
        row["utilization"] = row["running_s"] / row["available_s"] if row["available_s"] else 0.0
    metrics = {k: total[k] for k in ("blocking_time_s", "starvation_time_s", "setup_time_s")}
    metrics["blocking_time_s"] = sum(buffers.values())
    metrics["utilization"] = total["running_s"] / total["available_s"] if total["available_s"] else 0.0
    return metrics, dict(stations=rows, starvation_by_reason=reasons, blocking_by_buffer=dict(buffers))


def buffer_peaks(snapshot, events, at):
    capacities = {b["buffer_id"]: b["capacity"] for b in snapshot["buffers"]}
    counts = {b["buffer_id"]: len(b["occupants"]) for b in snapshot["buffers"]}
    peaks = {k: dict(peak_occupancy=n, offset_s=0) for k, n in counts.items()}
    for e in events:
        if e["offset_s"] > at:
            break
        if e["kind"] not in ("buffer_enter", "buffer_exit") or e["offset_s"] < 0:
            continue
        bid = e["buffer_id"]
        counts[bid] += 1 if e["kind"] == "buffer_enter" else -1
        if counts[bid] > peaks[bid]["peak_occupancy"]:
            peaks[bid] = dict(peak_occupancy=counts[bid], offset_s=e["offset_s"])
    for bid, row in peaks.items():
        row["peak_utilization"] = row["peak_occupancy"] / capacities[bid] if capacities[bid] else 0.0
    metrics = {k: max((r[k] for r in peaks.values()), default=0) for k in ("peak_occupancy", "peak_utilization")}
    return metrics, peaks


def active_waits(raw, at):
    active = {}
    shortage_wait = 0
    for w in raw["waits"]:
        when = w["offset_s"]
        if when > at:
            break
        key = (w["unit_id"], w.get("operation_instance_id", w["operation_id"]))
        previous = active.pop(key, None)
        if previous and previous["reason"] == "material_wait":
            shortage_wait += when - previous["offset_s"]
        if w.get("reason") and w.get("kind") != "wait_end":
            active[key] = w
    shortage_wait += sum(at - w["offset_s"] for w in active.values() if w["reason"] == "material_wait")
    return list(active.values()), shortage_wait


def order_metrics(snapshot, raw, at, completions):
    shift = second(snapshot["plant"]["shift_start"]) - second(snapshot["as_of"])
    primary = [u for u in snapshot["units"] if u["unit_kind"] == "primary"]
    excluded = {u["unit_id"] for u in primary if u["status"] in ("scrapped", "hold")} | set(raw.get("spare_units", ()))
    orders = defaultdict(list)
    for u in primary:
        done = completions.get(u["unit_id"]) if u["unit_id"] not in excluded else None
        orders[u["order_id"]].append(done)
    ends = [r["release_s"] for r in raw["operations"] if r["release_s"] is not None and r["release_s"] <= at]
    unfinished = [r for r in raw["operations"] if r["unit_id"] not in excluded and (r["release_s"] is None or r["release_s"] > at)]
    origin = max(0, shift) if "handoffs" in raw else shift
    makespan = max(0, max(ends, default=origin) - origin)
    if unfinished:
        makespan = max(makespan, at - origin)
    throughput = sum(1 for times in orders.values() for t in times if t is not None
                     and shift <= t <= min(raw["shift_end_s"], at))
    delayed = []
    for order in snapshot["orders"]:
        times = orders[order["order_id"]]
        finished = sorted(t for t in times if t is not None and t <= at)
        quantity = order.get("quantity", len(times))
        complete = quantity > 0 and len(finished) >= quantity
        due = (second(order["due_at"]) - second(snapshot["as_of"])
               if order.get("due_at") else shift + order["due_s"])
        late = max(0, (finished[quantity - 1] if complete else at) - due)
        if late:
            delayed.append(dict(order_id=order["order_id"], tardiness_s=late, complete=complete,
                                weighted_tardiness_s=late * order.get("tardiness_weight", 1)))
    result = dict(makespan_s=makespan, throughput_units=throughput, tardiness_s=sum(r["tardiness_s"] for r in delayed))
    return result, dict(tardy_orders=delayed, weighted_tardiness_s=sum(r["weighted_tardiness_s"] for r in delayed),
                        incomplete_operations=len(unfinished), makespan_is_lower_bound=bool(unfinished))


def wip_metrics(snapshot, raw, at, completed):
    # A finished child remains WIP until its parent's marriage operation consumes it.
    marriages = {(k["parent_unit_id"], k["operation_id"]): k for k in snapshot.get("assemblies", [])}
    consumed, opened = {}, {}
    children = {uid for k in marriages.values() for slot in k["slots"] for uid in slot["bound_unit_ids"]}
    for u in snapshot["units"]:
        if u.get("current_position"):
            opened[u["unit_id"]] = 0
    members = {r["operation_instance_id"]: r["unit_id"] for r in raw["operations"] if r.get("batch_id")}
    for e in raw["events"]:
        if e["offset_s"] > at:
            break
        uid, kind = e.get("unit_id"), e["kind"]
        if kind == "batch_load_start":
            for iid in e["member_instance_ids"]:
                opened[members[iid]] = max(0, e["offset_s"])
        if kind in ("operation_start", "setup_start", "buffer_enter"):
            opened[uid] = min(opened.get(uid, at), max(0, e["offset_s"]))
        if kind == "operation_start" and (kit := marriages.get((uid, e["operation_id"]))):
            consumed.update((child, e["offset_s"]) for slot in kit["slots"] for child in slot["bound_unit_ids"])
    for row in raw["operations"]:
        begin = row["start_s"]
        if begin is not None and begin <= at and row["unit_id"]:
            uid = row["unit_id"]
            opened[uid] = min(opened.get(uid, at), max(0, begin))
    changes = Counter()
    scrap = {u["unit_id"] for u in snapshot["units"] if u["status"] == "scrapped"}
    for uid, start in opened.items():
        if uid in scrap:
            continue
        end = consumed.get(uid) if uid in children else completed.get(uid)
        if end is None or end > start:
            changes[start] += 1
            if end is not None and end <= at:
                changes[end] -= 1
    amount = peak = total = last = 0
    for t, change in sorted(changes.items()):
        total += amount * (t - last)
        amount += change
        peak, last = max(peak, amount), t
    total += amount * (at - last)
    return dict(average_units=total / at if at else float(amount), peak_units=peak), amount


def measure(snapshot, raw, elapsed):
    # Only WIP carries the terminal inventory through the shared comparison window.
    at = min(elapsed, raw["end_s"])
    completed = {e["unit_id"]: e["offset_s"] for e in raw["events"]
                 if e["kind"] == "unit_complete" and e["offset_s"] <= at}
    metrics, details = station_metrics(snapshot, raw, at)
    order, deadlines = order_metrics(snapshot, raw, at, completed)
    metrics.update(order)
    if "total_cost" in raw:
        finished = [r for r in raw["operations"] if r["end_s"] is not None and r["end_s"] <= at]
        metrics["total_cost"] = sum(r["energy_cost"] + r.get("setup_cost", 0) for r in finished)
    details.update(deadlines)
    metrics["buffer_peak"], details["buffers"] = buffer_peaks(snapshot, raw["events"], at)
    metrics["wip"], details["current_wip"] = wip_metrics(snapshot, raw, elapsed, completed)
    waits, elapsed = active_waits(raw, min(at, raw["horizon_s"]))
    missing = (raw["unmet"] if at >= raw["horizon_s"] else
               [d for w in waits if w["reason"] == "material_wait" for d in w.get("details", [])])
    metrics["material_shortage"] = dict(shortage_wait_s=elapsed, unmet_count=len(missing))
    details.update(unmet_materials=missing, waits=waits if at <= raw["horizon_s"] else active_waits(raw, at)[0])
    return metrics, details
