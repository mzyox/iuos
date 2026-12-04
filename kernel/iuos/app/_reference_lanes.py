"""Snapshot inventory and physical positions for independently projected buffer events."""


class _Inventory:
    def __init__(self, zone):
        self.zone = zone
        self.lanes = {r["lane_id"]: {e["unit_id"]: e["position_index"] for e in r["units"]} for r in zone["lanes"]}
        self.capacity = {r["lane_id"]: r["capacity"] for r in zone["lanes"]}
        self.fixed = zone["kind"] in ("random_access", "soak_rack")
        if zone["kind"] not in ("random_access", "fifo_lane", "multi_lane", "soak_rack"):
            raise ValueError("Unsupported flow buffer discipline")
        self.count = len(zone["occupants"])

    def _record(self, uid, row, at, lane, position, delta):
        self.count += delta
        return dict(order_id=row["order_id"], operation_instance_id=row["operation_instance_id"],
                    unit_id=uid, at_s=at, buffer_id=self.zone["buffer_id"], lane_id=lane,
                    position_index=position, quantity_after=self.count, kind="buffer_enter" if delta > 0 else "buffer_exit")

    def admit(self, uid, row, at):
        available = [(len(lane), k) for k, lane in self.lanes.items() if len(lane) < self.capacity[k]]
        if not available or self.count >= self.zone["capacity"] or any(uid in lane for lane in self.lanes.values()):
            raise ValueError("No physical slot for the planned admission")
        _, name = min(available)
        lane = self.lanes[name]
        pos = next(i for i in range(self.capacity[name]) if i not in lane.values()) if self.fixed else len(lane)
        lane[uid] = pos
        return self._record(uid, row, at, name, pos, 1)

    def withdraw(self, uid, row, at):
        name, = [k for k, lane in self.lanes.items() if uid in lane]
        lane = self.lanes[name]
        pos = lane.pop(uid)
        if not self.fixed:
            for unit in lane:
                lane[unit] -= int(lane[unit] > pos)
        return self._record(uid, row, at, name, pos, -1)
