"""Finite interstation storage, with separate lanes and track-local movement events."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from twin_hub.common import second, timestamp


@dataclass
class Entry:
    unit_id: str
    slot: int
    entered_s: int
    serial: int
    overtakes: int = 0


class Zone:
    def __init__(self, row, origin):
        self.id = row["buffer_id"]
        self.capacity = row["capacity"]
        self.upstream = set(row["upstream_ids"])
        self.downstream = set(row["downstream_ids"])
        self.lag = row.get("min_lag_s", 0)
        self.fixed_slots = row["kind"] in ("random_access", "soak_rack")
        policy = row.get("resequence_policy", {})
        self.window = (policy.get("max_swap_window", 0) if row["kind"] == "multi_lane"
                       and policy.get("allow_resequence") else 0)
        opening = {uid: i for i, uid in enumerate(row["occupants"])}
        self.serial = self.opening = len(opening)
        self.travel = 0
        self.lanes, self.limits = {}, {}
        for lane in row["lanes"]:
            key = lane["lane_id"]
            self.limits[key] = lane["capacity"]
            self.lanes[key] = [Entry(u["unit_id"], u["position_index"],
                                     second(u["entered_at"]) - origin if u.get("entered_at") else 0,
                                     opening[u["unit_id"]]) for u in lane["units"]]

    def free_lane(self):
        if sum(map(len, self.lanes.values())) >= self.capacity:
            return None
        return min((key for key, lane in self.lanes.items() if len(lane) < self.limits[key]),
                   key=lambda key: (len(self.lanes[key]), key), default=None)

    def older(self, entry, removed=()):
        key = (entry.entered_s, entry.serial)
        return [x for lane in self.lanes.values() for x in lane
                if x.unit_id not in removed and (x.entered_s, x.serial) < key]

    def wait(self, lane_id, entry, now, removed=(), extra=None):
        if not self.fixed_slots:
            head = next((e for e in self.lanes[lane_id] if e.unit_id not in removed), None)
            if head is not entry:
                return "upstream_wait", None
            older = self.older(entry, removed)
            if len(older) > self.window or any(
                    x.overtakes + (extra[x.unit_id] if extra else 0) >= self.window for x in older):
                return "upstream_wait", None
        ready = entry.entered_s + (self.lag if entry.serial < self.opening else self.lag - self.travel)
        return ("soak_wait", ready) if now < ready else (None, None)

    def enter(self, lane_id, uid, now):
        lane = self.lanes[lane_id]
        if self.fixed_slots:
            used = {e.slot for e in lane}
            slot = next(i for i in range(self.limits[lane_id]) if i not in used)
        else:
            for i, old in enumerate(lane):
                old.slot = i
            slot = len(lane)
        entry = Entry(uid, slot, now, self.serial)
        self.serial += 1
        lane.append(entry)
        return entry

    def pull(self, lane_id, entry):
        if not self.fixed_slots:
            for older in self.older(entry):
                older.overtakes += 1
        lane = self.lanes[lane_id]
        lane.remove(entry)
        if not self.fixed_slots:
            for i, remaining in enumerate(lane):
                remaining.slot = i


class Buffers:
    def __init__(self, snapshot, *, transport=False):
        self.origin = second(snapshot["as_of"])
        self.initial = deepcopy(snapshot.get("buffers", []))
        self.zones = {row["buffer_id"]: Zone(row, self.origin) for row in self.initial}
        if transport:
            for row in self.initial:
                zone = self.zones[row["buffer_id"]]
                if row["kind"] in ("fifo_lane", "multi_lane", "random_access"):
                    if type(zone.lag) is not int or zone.lag < 0:
                        raise ValueError("Invalid transport time")
                    zone.travel = zone.lag
        self.events = []
        self._positions = {entry.unit_id: (zone, lane_id, entry) for zone in self.zones.values()
                           for lane_id, lane in zone.lanes.items() for entry in lane}

    def target(self, resource_ids, next_resource_ids):
        """Return the storage on the actual upstream-to-downstream resource edge."""
        return next((zone.id for zone in self.zones.values() if zone.upstream.intersection(resource_ids)
                     and zone.downstream.intersection(next_resource_ids)), None)

    def feeds(self, buffer_id, resource_ids):
        return bool(self.zones[buffer_id].downstream.intersection(resource_ids))

    def location(self, unit_id):
        position = self._positions.get(unit_id)
        return position[0].id if position else None

    def matches_position(self, unit_id, reported):
        position = self._positions.get(unit_id)
        if position is None:
            return False
        zone, lane, entry = position
        return (reported["ref_id"] == zone.id and reported.get("lane_id") in (None, lane)
                and reported.get("position_index") in (None, entry.slot))

    def can_enter(self, buffer_id):
        return self.zones[buffer_id].free_lane() is not None

    def enter(self, buffer_id, unit_id, now):
        zone = self.zones[buffer_id]
        lane_id = zone.free_lane()
        if lane_id is None or unit_id in self._positions:
            raise ValueError("Cannot admit unit to occupied buffer or duplicate its position")
        entry = zone.enter(lane_id, unit_id, now)
        self._positions[unit_id] = (zone, lane_id, entry)
        self.events.append(dict(offset_s=now, kind="buffer_enter", buffer_id=zone.id, lane_id=lane_id,
                                unit_id=unit_id, position_index=entry.slot, entered_at=timestamp(self.origin + now)))

    def wait(self, unit_id, resource_ids, now):
        position = self._positions.get(unit_id)
        if position is None:
            return None, None
        zone, lane_id, entry = position
        if not self.feeds(zone.id, resource_ids):
            return "upstream_wait", None
        return zone.wait(lane_id, entry, now)

    def withdrawal(self, unit_ids, resource_ids, now):
        """Check a whole marriage kit without reserving or moving any of its units."""
        pending = [uid for uid in dict.fromkeys(unit_ids) if uid in self._positions]
        if len(pending) == 1:
            uid, = pending
            reason, wake = self.wait(uid, resource_ids, now)
            return pending, reason, wake, uid if reason else None
        pending.sort(key=lambda uid: (self._positions[uid][2].entered_s, self._positions[uid][2].serial))
        ordered, removed, extra = [], set(), Counter()
        while pending:
            waits = []
            for uid in pending:
                zone, lane_id, entry = self._positions[uid]
                if not self.feeds(zone.id, resource_ids):
                    return [], "upstream_wait", None, uid
                reason, wake = zone.wait(lane_id, entry, now, removed, extra)
                if reason:
                    waits.append((reason, wake, uid))
                    continue
                if not zone.fixed_slots:
                    extra.update(e.unit_id for e in zone.older(entry, removed))
                ordered.append(uid)
                removed.add(uid)
                pending.remove(uid)
                break
            else:
                wait = min(waits, key=lambda w: w[1] if w[1] is not None else float("inf"))
                return [], *wait
        return ordered, None, None, None

    def pull(self, unit_id, now):
        position = self._positions.get(unit_id)
        if position is None:
            return
        zone, lane_id, entry = position
        reason, _ = zone.wait(lane_id, entry, now)
        if reason:
            raise ValueError(f"Cannot pull {unit_id} from {zone.id}: {reason}")
        del self._positions[unit_id]
        self.events.append(dict(offset_s=now, kind="buffer_exit", buffer_id=zone.id,
                                lane_id=lane_id, unit_id=unit_id, position_index=entry.slot))
        zone.pull(lane_id, entry)
