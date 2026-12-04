"""Validate physical visit identities and immutable slot evidence before replay."""

from collections import Counter, defaultdict

from twin_hub.common import second

from .slot_routes import check_kits, physical_stages, visit_tree


def _scope(snapshot, assumptions):
    topology = snapshot["topology"]
    if (snapshot.get("protocol_version") != "1.1" or snapshot["plant"]["planning_model"] != "flow_sequence"
            or len(topology.get("segments", ())) != 1 or topology.get("batches") or topology.get("handoffs")
            or snapshot.get("assembly_bindings") or snapshot.get("shared_executions")
            or snapshot.get("buffer_events") or snapshot.get("inventory_reservations")):
        raise ValueError("Slot replay requires one independently prepared flow segment")
    segment, = topology["segments"]
    parents = {r["resource_id"]: r for r in snapshot["resources"]}
    if (len(parents) != len(snapshot["resources"]) or segment["planning_model"] != "flow_sequence"
            or not segment["segment_id"] or any(p.get("shared_setup") for p in parents.values())):
        raise ValueError("Ambiguous parent, segment or shared setup")
    slots = {}
    names = set()
    for row in topology["slots"]:
        rid, sid = row["resource_id"], row["slot_id"]
        if not sid or sid in names or rid not in parents or not row.get("initial_setup"):
            raise ValueError("Invalid physical slot")
        names.add(sid)
        slots[rid, sid] = row
    counts = Counter(rid for rid, _ in slots)
    for rid, parent in parents.items():
        if not counts[rid] and parent["capacity"] == 1:
            slots[rid, None] = parent
        elif counts[rid] != parent["capacity"]:
            raise ValueError("Slot count differs from physical capacity")
    for row in (*snapshot.get("unavailable_windows", ()), *assumptions.get("ad_hoc_unavailable_windows", ()),
                *(w for p in parents.values() for w in p.get("unavailable_windows", ()))):
        if isinstance(row, dict) and "slot_id" in row:
            raise ValueError("Local slot downtime belongs on the named physical slot")
    return parents, slots, segment


def _visits(snapshot, segment):
    visits, units = {}, {}
    for unit in snapshot["units"]:
        uid = unit["unit_id"]
        if (uid in units or not unit["route"] and unit.get("unit_kind", "primary") != "subassembly"
                or len(unit.get("operation_instances", ())) != len(unit["route"])):
            raise ValueError("Slot replay requires explicit physical visits")
        units[uid] = unit
        seen = set()
        for visit in unit["operation_instances"]:
            iid = visit["operation_instance_id"]
            key = visit["operation_id"], visit["visit_index"]
            if (not iid or iid in visits or visit["unit_id"] != uid or key in seen or not visit["route_version"]
                    or visit["route_version"] != unit.get("route_version", visit["route_version"])
                    or type(key[1]) is not int or key[1] < 1):
                raise ValueError("Mismatched physical visit")
            seen.add(key)
            visits[iid] = dict(visit, order_id=unit["order_id"])
    if sorted(visits) != sorted(segment["operation_instance_ids"]):
        raise ValueError("Slot replay requires exact segment membership")
    return units, visits


class Bindings:
    def __init__(self, snapshot, assumptions):
        self.parents, self.slots, segment = _scope(snapshot, assumptions)
        self.segment = segment["segment_id"]
        self.units, self.visits = _visits(snapshot, segment)
        check_kits(snapshot, self.units)
        self.tree = visit_tree(snapshot)
        self.stages = physical_stages(snapshot)
        self.bound, self.held = {}, {}
        self.history(snapshot)
        self.records(snapshot.get("schedules", ()), source=True)

    def placement(self, row, source):
        iid = row.get("operation_instance_id")
        visit = self.visits.get(iid)
        ids = row.get("resource_ids", [row.get("resource_id")])
        key = (ids[0], row.get("slot_id")) if len(ids) == 1 else None
        if (not visit or key not in self.slots or row.get("quantity", 1) != 1 or "batch_id" in row
                or row.get("resource_id", key[0]) != key[0] or self.parents[key[0]]["role"] != visit["operation_id"]
                or any(row.get(k) != v for k, v in visit.items()) or type(row.get("visit_index")) is not int
                or row.get("segment_id") != (self.segment if source or key[1] else None)):
            raise ValueError("Missing or inconsistent slot assignment")
        return iid, key

    def records(self, rows, *, source=False):
        seen = {}
        for row in rows:
            iid, key = self.placement(row, source)
            if iid in seen or self.bound.get(iid, key) != key:
                raise ValueError("Duplicate or reassigned locked visit")
            seen[iid] = key
        return seen

    def history(self, snapshot):
        running, free = {}, {}
        cut = second(snapshot["as_of"])
        shift = second(snapshot["plant"]["shift_start"])
        facts = []
        for row in snapshot.get("executions", ()):
            iid, key = self.placement(row, True)
            if row.get("state") not in ("running", "completed"):
                continue
            start = second(row["actual_starts_at"])
            end = second(row["actual_ends_at"]) if row["state"] == "completed" else None
            if iid in self.bound or start > cut or end is not None and not start < end <= cut:
                raise ValueError("Invalid slot-bound actual interval")
            if end is not None and end <= shift and self.units[row["unit_id"]]["status"] not in ("hold", "scrapped"):
                raise ValueError("Completed visit precedes the active shift")
            if end is None and row.get("actual_ends_at"):
                raise ValueError("Running visit has contradictory actual end")
            self.bound[iid] = key
            facts.append((start, iid, key, row["unit_id"], end))
        for start, iid, key, uid, end in sorted(facts):
            if any(start < free.get(k, start) for k in (key, uid)):
                raise ValueError("Overlapping physical slot or unit history")
            free[key] = free[uid] = end if end is not None else float("inf")
            if end is None:
                running[uid] = key
        for uid, unit in self.units.items():
            pos = unit.get("current_position") or {}
            key = running.get(uid)
            if pos.get("kind") == "station":
                observed = pos["ref_id"], pos.get("slot_id")
                if observed not in self.slots or (key or unit["status"] == "normal") and key != observed:
                    raise ValueError("Missing or contradictory station position")
                key = observed
            elif pos and (key or "slot_id" in pos):
                raise ValueError("Contradictory opening positions")
            if key and unit["status"] in ("hold", "scrapped"):
                self.held[uid] = key
        occupants = {**running, **self.held}
        if len(set(occupants.values())) != len(occupants):
            raise ValueError("Multiple opening occupants on one physical slot")

    def project(self, snapshot, allocations):
        required = {iid for iid, v in self.visits.items()
                    if self.units[v["unit_id"]]["status"] not in ("hold", "scrapped")}
        if self.tree:
            required.update(self.bound)
        rows = list(allocations)
        if not rows:
            by_stage = defaultdict(list)
            for key in sorted(self.slots):
                if key not in self.held.values():
                    by_stage[self.parents[key[0]]["role"]].append(key)
            cursor = Counter()
            for iid in sorted(required - self.bound.keys()):
                stage = self.visits[iid]["operation_id"]
                choices = by_stage[stage]
                if not choices:
                    raise ValueError("No unoccupied baseline slot")
                rid, sid = choices[cursor[stage] % len(choices)]
                cursor[stage] += 1
                binding = dict(slot_id=sid, segment_id=self.segment) if sid else {}
                rows.append(dict(self.visits[iid], resource_ids=[rid], **binding))
        supplied = self.records(rows, source=bool(rows and rows == snapshot.get("schedules")))
        if supplied.keys() - required or required - self.bound.keys() - supplied.keys():
            raise ValueError("Partial or quarantined visit assignment")
        self.bound.update(supplied)
        return sorted(rows, key=lambda r: (r["unit_id"], r["operation_instance_id"]))
