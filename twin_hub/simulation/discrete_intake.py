"""Discrete arrivals are physical pieces at buffer entry, independent of downstream starts."""

from collections import Counter, defaultdict, deque

from twin_hub.common import second


class Intake:
    def __init__(self, cut, groups, choices):
        self.rules, self.history, sources = {}, defaultdict(Counter), {}
        equipment = {r["resource_id"] for r in cut["resources"] if r["dimension"] == "equipment"}
        for b in cut["buffers"]:
            if not (b.get("intake_limit") or b.get("intake_window_s")):
                continue
            bid = b["buffer_id"]
            if (any(type(b.get(k)) is not int or b[k] <= 0 for k in ("intake_window_s", "intake_limit"))
                    or b.get("initial_occupancy") or b.get("occupants") or b.get("occupancy")
                    or any(lane["units"] for lane in b["lanes"])):
                raise ValueError("Incomplete intake rule or nonempty opening stock")
            self.rules[bid] = b["intake_window_s"], b["intake_limit"]
            for field in ("upstream_ids", "downstream_ids"):
                stages = [name for name, options in choices.items()
                          if any(set(g).intersection(b[field]) for g in options)]
                if len(stages) != 1:
                    raise ValueError("Ambiguous discrete intake endpoint")
                machines = {rid for group in choices[stages[0]] for rid in group if rid in equipment}
                if not machines or machines != set(b[field]):
                    raise ValueError("Intake endpoints must cover all eligible primary machines")
                if field == "upstream_ids":
                    sources[bid] = stages[0]
        origin, facts = second(cut["as_of"]), {}
        for row in cut.get("executions", ()):
            if row["state"] != "completed":
                continue
            for bid, op in sources.items():
                if row["operation_id"] == op:
                    oid, at = row["order_id"], second(row["actual_ends_at"])
                    self.history[bid][at - origin] += len(groups[oid])
                    facts[bid, oid, op] = at, row.get("operation_instance_id", op)
        self._events(cut, groups, facts)

    def _events(self, cut, groups, facts):
        seen, ids, total = set(), set(), Counter()
        for row in cut.get("buffer_events", ()):
            oid, uid = row["order_id"], row.get("unit_id")
            key = row["buffer_id"], oid, row["operation_id"]
            qty = row["completed_quantity"]
            at, instance = facts.get(key, (None, None))
            if (row["kind"] != "buffer_enter" or at != second(row["occurred_at"])
                    or row.get("operation_instance_id", instance) != instance
                    or row["event_id"] in ids or (key, uid) in seen
                    or uid and uid not in {u["unit_id"] for u in groups[oid]}
                    or type(qty) is not int or qty != (1 if uid else len(groups[oid]))):
                raise ValueError("Unmatched or duplicate intake history")
            seen.add((key, uid))
            ids.add(row["event_id"])
            total[key] += qty
        if any(n != len(groups[key[1]]) for key, n in total.items()):
            raise ValueError("Partial buffer entry cannot witness the whole order")

    def audit(self, trace):
        peaks = {}
        for bid, (width, limit) in self.rules.items():
            counts = self.history[bid].copy()
            counts.update(e["offset_s"] for e in trace["events"]
                          if e["kind"] == "buffer_enter" and e["buffer_id"] == bid)
            active, load, peak = deque(), 0, 0
            for at, qty in sorted(counts.items()):
                while active and active[0][0] + width <= at:
                    load -= active.popleft()[1]
                active.append((at, qty))
                load += qty
                peak = max(peak, load)
            peaks[bid] = peak
            if peak > limit:
                trace["violations"].append(dict(rule="buffer_intake_window", buffer_id=bid, peak=peak,
                                                intake_window_s=width, intake_limit=limit))
        trace["intake_peak"] = peaks


def transfer_units(track, bid, uid):
    if track.discrete and bid in track.discrete.intake.rules:
        return track.discrete.parts[uid]
    return [uid]


def admit(track, task, bid):
    """Reserve enough ledger slots for the entire transfer before mutating a lane."""
    uid = task.unit["unit_id"]
    zone = track.buffers.zones[bid]
    pieces = transfer_units(track, bid, uid)
    occupied = sum(map(len, zone.lanes.values()))
    full = occupied + len(pieces) > min(zone.capacity, sum(zone.limits.values()))
    duplicate = any(track.buffers.location(piece) for piece in pieces)
    if track.sample:
        if duplicate:
            raise ValueError("Repeated physical admission")
        track.sample.admission(task, bid, track.now, full)
    if full or duplicate:
        return False
    for piece in pieces:
        track.buffers.enter(bid, piece, track.now)
        track.trace_transfer(task)
    return True
