"""Observation-time risk estimates, explicit right censoring and paired differences."""

from collections import Counter, defaultdict
from fractions import Fraction
from math import log, sqrt
from statistics import fmean

from southbound_kit.mock_receiver.topology import normalized_resources
from twin_hub.common import second

from .trace_guard import Storage, integer


METHOD = dict(
    interval="Two-sided Hoeffding 95% by independent seed, preserving within-sample order dependence",
    on_time="Selected orders x completed pairs. Unfinished counts as no observed on-time completion.",
    blocked="Samples with at least one full-buffer rejection, including retries within the same second.",
    blocked_s="Sum of blocked visit-seconds after as_of, clipped to the horizon, once per transfer.",
    makespan_s="Seconds after observation until last selected order completion. Incomplete samples excluded.",
    p90="Nearest rank ceil(0.90*n) on per-sample values. No extrapolation of censored completions.",
    bottleneck="Highest positive running/available slot-seconds over the observation window. Split ties equally.",
    peak_occupancy="Maximum instantaneous physical pieces including opening stock and zero-dwell moves.",
    delta="Hardened minus original. Makespan includes only pairs completing on both tracks.")


def _distribution(values):
    items = sorted(values)
    n = len(items)
    return dict(n=n, mean=fmean(items) if n else None, p90=items[(9*n-1)//10] if n else None)


def _probability(count, denominator, n):
    rate = count/denominator
    width = sqrt(log(40)/(2*n))
    return dict(numerator=count, denominator=denominator, independent_samples=n, rate=rate,
                ci95=[max(0., rate-width), min(1., rate+width)])


def _bottlenecks(cut, track):
    capacity = {r["resource_id"]: r["capacity"] for r in normalized_resources(cut)}
    free = {rid: n * track["horizon_s"] for rid, n in capacity.items()}
    running = Counter()
    for row in track["intervals"]:
        rid = row["resource_id"]
        elapsed = max(0, min(track["horizon_s"], row["end_s"])-max(0, row["start_s"]))
        if row["state"] == "down":
            free[rid] -= elapsed * (1 if row.get("slot_id") else capacity[rid])
        elif row["state"] == "running":
            running[rid] += elapsed
    if any(running[rid] > seconds for rid, seconds in free.items()):
        raise ValueError("Resource occupancy exceeded observed physical capacity")
    rates = {rid: Fraction(n, free[rid]) for rid, n in running.items() if n and free[rid] > 0}
    highest = max(rates.values(), default=0)
    return sorted(rid for rid, n in rates.items() if n == highest)


def _observed(cut, track):
    stock = Storage(cut)
    peaks = {z["buffer_id"]: stock.count[z["buffer_id"]] for z in cut.get("buffers", ())}
    complete = {}
    for event in track["events"]:
        if event["offset_s"] > track["horizon_s"]:
            raise ValueError("Sampling trace exceeded the requested observation horizon")
        if event["kind"] == "unit_complete":
            uid = event["unit_id"]
            if uid in complete:
                raise ValueError("Duplicate order completion")
            complete[uid] = event["offset_s"]
        elif event["kind"] in ("buffer_enter", "buffer_exit"):
            bid = event["buffer_id"]
            peaks[bid] = max(peaks[bid], stock.apply(event))
    return peaks, complete


def deadlines(cut, selected):
    shift = second(cut["plant"]["shift_start"])
    result = {}
    for order in cut["orders"]:
        oid = order["order_id"]
        if oid not in selected:
            continue
        due = second(order["due_at"])-shift if order.get("due_at") else integer(order["due_s"])
        if "due_s" in order and due != integer(order["due_s"]):
            raise ValueError("Inconsistent order deadline")
        result[oid] = (due, integer(order["quantity"]))
    if not result or set(result) != set(selected) or any(q < 1 for _, q in result.values()):
        raise ValueError("Missing selected order or invalid quantity")
    return result


def observe(cut, track, selected, sample, cutoff):
    if track["end_s"] != track["horizon_s"]:
        raise ValueError("Truncated sampling trace")
    peaks, complete = _observed(cut, track)
    times = defaultdict(list)
    for unit in cut["units"]:
        uid = unit["unit_id"]
        if unit.get("unit_kind", "primary") == "primary" and uid in complete:
            times[unit["order_id"]].append(complete[uid] + cutoff)
    finish, on_time = {}, 0
    for oid, (due, qty) in sorted(selected.items()):
        finished = sorted(times[oid])
        finish[oid] = finished[qty-1] if len(finished) >= qty else None
        on_time += int(finish[oid] is not None and finish[oid] <= due)
    unfinished = sorted(oid for oid, at in finish.items() if at is None)
    makespan = None if unfinished else max(0, max(finish.values())-cutoff)
    blocks = sample.finish(track["horizon_s"])
    return dict(finish_shift_s=finish, on_time=on_time, unfinished=unfinished, makespan_s=makespan,
                blocked=bool(blocks), blocked_s=sum(b["end_s"]-b["start_s"] for b in blocks),
                blocks=blocks, peak_occupancy=peaks, bottlenecks=_bottlenecks(cut, track),
                violations=track["violations"], durations=[dict(order_id=k[0], operation_instance_id=k[1], seconds=v)
                                                           for k, v in sorted(sample.durations.items())])


def summarize(rows, orders):
    frequencies, peak = Counter(), Counter()
    n = len(rows)
    for row in rows:
        tied = row["bottlenecks"]
        for rid in tied:
            frequencies[rid] += Fraction(1, len(tied))
        for bid, value in row["peak_occupancy"].items():
            peak[bid] = max(peak[bid], value)
    return dict(on_time=_probability(sum(r["on_time"] for r in rows), n*orders, n),
                blocked=_probability(sum(r["blocked"] for r in rows), n, n),
                violations=_probability(sum(bool(r["violations"]) for r in rows), n, n),
                unfinished_orders=sum(len(r["unfinished"]) for r in rows),
                censored_samples=sum(bool(r["unfinished"]) for r in rows),
                blocked_s=_distribution(r["blocked_s"] for r in rows),
                makespan_s=_distribution(r["makespan_s"] for r in rows if not r["unfinished"]),
                peak_occupancy=dict(peak), bottleneck_frequency={rid: float(k/n) for rid, k in sorted(frequencies.items())})


def difference(samples, orders):
    pairs = [(r["original"], r["hardened"]) for r in samples]
    result = {}
    for key, scale in (("on_time", orders), ("blocked", 1)):
        mean = fmean((b[key]-a[key])/scale for a, b in pairs)
        width = sqrt(2*log(40)/len(pairs))
        result[key] = dict(mean=mean, n=len(pairs), ci95=[max(-1., mean-width), min(1., mean+width)])
    result["makespan_s"] = _distribution(b["makespan_s"]-a["makespan_s"] for a, b in pairs
                                         if not a["unfinished"] and not b["unfinished"])
    result["blocked_s"] = _distribution(b["blocked_s"]-a["blocked_s"] for a, b in pairs)
    return result
