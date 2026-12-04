"""Cross-check observation clocks, scope and physical storage independently of dispatch."""

from collections import Counter, defaultdict

from southbound_kit.mock_receiver.wire import operation_instance_id
from twin_hub.common import second


def integer(value):
    if type(value) is not int:
        raise ValueError("Expected an integer second or count")
    return value


def check_horizon(cut, track, offset):
    stop = offset + integer(cut["plant"]["horizon_s"])
    horizon = max(0, stop)
    if (integer(track["shift_end_s"]) != stop or integer(track["horizon_s"]) != horizon
            or integer(track["end_s"]) < horizon):
        raise ValueError("Inconsistent shift clock or early termination")
    for key in ("violations", "unmet", "spare_units"):
        if track[key] != []:
            raise ValueError(f"Replay contains {key}")
    last = None
    for event in track["events"]:
        at = integer(event["offset_s"])
        if (last is not None and at < last) or at > track["end_s"]:
            raise ValueError("Out-of-order or truncated trace")
        last = at


def check_scope(cut, selected):
    for group, field in (("orders", "order_id"), ("units", "unit_id"), ("resources", "resource_id"),
                         ("buffers", "buffer_id")):
        keys = [r[field] for r in cut.get(group, ())]
        if len(set(keys)) != len(keys) or any(not isinstance(k, str) or not k for k in keys):
            raise ValueError(f"Duplicate or missing {field}")
    orders = {r["order_id"] for r in cut["orders"]}
    if (not isinstance(selected, (list, tuple)) or not selected or len(set(selected)) != len(selected)
            or not set(selected) <= orders or any(u["order_id"] not in orders for u in cut["units"])):
        raise ValueError("Invalid selected order scope")


def outside_key(cut, row):
    oid = row["order_id"]
    uid = row.get("unit_id")
    op = row["operation_id"]
    index = integer(row.get("visit_index", 1))
    instance = row.get("operation_instance_id")
    if not uid:
        uid, = [u["unit_id"] for u in cut["units"] if u["order_id"] == oid]
        if instance == operation_instance_id(op, "", index):
            instance = None
        if integer(row.get("quantity", 1)) != 1:
            raise ValueError("Ambiguous unselected schedule")
    return (oid, instance or operation_instance_id(op, uid, index)), uid


class Storage:
    """Follow one physical position per unit and recompute every post-event quantity."""
    def __init__(self, cut):
        self.positions, self.lanes, self.limits, self.capacity = {}, {}, {}, {}
        self.count = defaultdict(int)
        self.fixed = set()
        self.origin = second(cut["as_of"])
        known = {u["unit_id"] for u in cut["units"]}
        for zone in cut.get("buffers", ()):
            bid = zone["buffer_id"]
            self.capacity[bid] = integer(zone["capacity"])
            if zone["kind"] in ("random_access", "soak_rack"):
                self.fixed.add(bid)
            for lane in zone["lanes"]:
                key = bid, lane["lane_id"]
                if key in self.lanes:
                    raise ValueError("Duplicate lane")
                self.lanes[key] = {}
                self.limits[key] = integer(lane["capacity"])
                for unit in lane["units"]:
                    uid = unit["unit_id"]
                    if uid not in known or unit.get("entered_at") and second(unit["entered_at"]) > self.origin:
                        raise ValueError("Unwitnessed opening stock")
                    self._put(key, uid, integer(unit["position_index"]))

    def _put(self, key, uid, pos):
        bid, _ = key
        lane = self.lanes[key]
        if (uid in self.positions or pos in lane or not 0 <= pos < self.limits[key]
                or self.count[bid] >= self.capacity[bid] or bid not in self.fixed and pos != len(lane)):
            raise ValueError("Duplicate or over-capacity buffer admission")
        self.positions[uid] = key
        lane[pos] = uid
        self.count[bid] += 1

    def apply(self, row):
        uid, bid = row["unit_id"], row["buffer_id"]
        key = bid, row["lane_id"]
        pos = integer(row["position_index"])
        lane = self.lanes[key]
        if row["kind"] == "buffer_enter":
            if "entered_at" in row and second(row["entered_at"]) != self.origin + row["offset_s"]:
                raise ValueError("Inconsistent admission timestamp")
            self._put(key, uid, pos)
        else:
            if self.positions.pop(uid) != key or lane.pop(pos) != uid or bid not in self.fixed and pos:
                raise ValueError("Wrong withdrawal position")
            if bid not in self.fixed:
                self.lanes[key] = {i-1: name for i, name in lane.items()}
            self.count[bid] -= 1
        return self.count[bid]

def check_isolated(cut, track, isolated, visit):
    """A held visit is omitted from dispatch, but its observed history is mandatory."""
    origin = second(cut["as_of"])
    expected, clocks = Counter(), {}
    for fact in cut.get("executions", ()):
        if fact.get("unit_id") not in isolated or fact["state"] not in ("running", "completed"):
            continue
        row = dict(fact, locked=True, resource_ids=[fact["resource_id"]])
        if not row.get("slot_id"):
            row.pop("segment_id", None)
        identity = visit(row)
        start = second(fact["actual_starts_at"]) - origin
        expected["operation_start", identity, start] += 1
        end = None
        if fact["state"] == "completed":
            end = second(fact["actual_ends_at"]) - origin
            expected["operation_complete", identity, end] += 1
        clocks[identity] = start, end, end
    for row in track["operations"]:
        if row["unit_id"] not in isolated:
            continue
        actual = row["start_s"], row["end_s"], row["release_s"]
        if not row["locked"] and actual == (None, None, None):
            continue
        if clocks.pop(visit(row)) != actual:
            raise ValueError("Held operation does not match MES clocks")
    observed = Counter((r["kind"], visit(r), r["offset_s"]) for r in track["events"] if r["unit_id"] in isolated)
    if clocks or expected != observed:
        raise ValueError("Missing or extra held operation history")
