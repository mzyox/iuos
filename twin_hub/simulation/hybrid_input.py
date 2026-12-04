"""Validate one closed batch segment feeding a slotted line via a physical FIFO."""

from collections import defaultdict

from twin_hub.common import second

from .batch_input import BatchInput, number
from .calendar import _merged


def _profile(cut):
    topology = cut["topology"]
    a, b = topology["segments"]
    parts = {s["planning_model"]: s for s in (a, b)}
    upstream, downstream = parts["discrete_job_shop"], parts["flow_sequence"]
    if (cut["protocol_version"] != "1.1" or cut["plant"]["planning_model"] != "hybrid_plant"
            or not a["segment_id"] or not b["segment_id"] or a["segment_id"] == b["segment_id"]
            or any(cut.get(k) for k in ("schedules", "executions", "assemblies", "shared_executions",
                                        "buffer_events", "inventory_reservations", "assembly_bindings"))
            or any(cut.get("materials", {}).get(k) for k in ("requirements", "supplies"))
            or any(cut["processes"].get(k) for k in ("parameters", "sequence_setup", "run_length_bounds",
                                                     "sliding_window_caps"))
            or len({o["order_id"] for o in cut["orders"]}) != len(cut["orders"])):
        raise ValueError("Unsupported hybrid topology or external stock")
    return upstream, downstream


def _zone(cut):
    zone, = cut["buffers"]
    lane, = zone["lanes"]
    if (zone["kind"] != "fifo_lane" or not zone["buffer_id"] or not lane["lane_id"] or lane["units"]
            or zone["occupants"] or number(zone["initial_occupancy"]) or zone.get("occupancy")
            or number(zone["capacity"]) < 1 or number(lane["capacity"]) != zone["capacity"]
            or number(zone.get("min_lag_s", 0)) < 0 or set(zone) & {"intake_limit", "intake_window_s", "max_wait_s"}
            or zone.get("resequence_policy", {}).get("allow_resequence")):
        raise ValueError("Hybrid transfer requires one empty finite FIFO")
    return zone


class HybridInput(BatchInput):
    def __init__(self, cut, allocations, *, instructions_only=False):
        first, last = _profile(cut)
        self.zone = _zone(cut)
        self.origin = second(cut["as_of"])
        combined = first["operation_instance_ids"] + last["operation_instance_ids"]
        self._load(cut, dict(first, operation_instance_ids=combined))
        if (sorted(first["operation_instance_ids"]) != sorted(path[0] for path in self.paths.values())
                or any(len(path) < 2 for path in self.paths.values())):
            raise ValueError("Segment partition disagrees with the physical routes")
        self.targets = {path[0]: path[1] for path in self.paths.values()}
        self.slots, self.outages = defaultdict(list), {}
        self._resources(cut, last["segment_id"])
        self._transfers(cut["topology"]["handoffs"])
        for row in allocations:
            target = self.visits[row["operation_instance_id"]]
            rid, = target["resource_ids"]
            if not target["batch_id"]:
                if row.get("slot_id") not in self.slots[rid]:
                    raise ValueError("No physical slot for downstream visit")
                target["slot_id"] = row["slot_id"]
        self._allocations(allocations, instructions_only)

    def _resources(self, cut, segment):
        parents, sources, destinations = set(), set(), set()
        handlers = {b["cycle"]["handling_resource_id"] for b in self.batches.values()}
        for source, target in self.targets.items():
            sources.update(self.visits[source]["resource_ids"])
            destinations.update(self.visits[target]["resource_ids"])
        for visit in self.visits.values():
            if visit["batch_id"]:
                visit["slot_id"] = ""
            else:
                parents.update(visit["resource_ids"])
                visit["segment_id"] = segment
        if (not sources or len(handlers) != 1 or parents.intersection(sources | handlers)
                or sources.intersection(handlers) or sources != set(self.zone["upstream_ids"])
                or destinations != set(self.zone["downstream_ids"])):
            raise ValueError("Hybrid batch, handling and line resources must be physically distinct")
        for slot in cut["topology"]["slots"]:
            if "reservations" in slot:
                raise ValueError("External slot reservations require a standalone flow segment")
            rid, sid = slot["resource_id"], slot["slot_id"]
            if not sid or sid in self.outages or rid not in parents:
                raise ValueError("Duplicate or unbound slot")
            spans = [(second(a)-self.origin, second(b)-self.origin) for a, b in slot.get("unavailable_windows", ())]
            if any(a >= b for a, b in spans):
                raise ValueError("Invalid slot outage")
            self.outages[sid] = _merged(spans)
            self.slots[rid].append(sid)
        for rid in parents:
            if not self.slots[rid] or number(self.resources[rid]["capacity"]) != len(self.slots[rid]):
                raise ValueError("Missing named physical capacity")

    def _transfers(self, rows):
        self.handoffs = sorted(rows, key=lambda r: (number(r["available_s"]), r["lot_id"], r["handoff_id"]))
        for field in ("handoff_id", "lot_id", "source_instance_id", "target_instance_id"):
            values = {row[field] for row in rows}
            if len(values) != len(rows) or not all(values):
                raise ValueError("Duplicate or incomplete physical transfer")
        if len(rows) != len(self.targets) or len({r["material_id"] for r in rows}) != 1:
            raise ValueError("Missing transfer across segments")
        for row in self.handoffs:
            if (self.targets[row["source_instance_id"]] != row["target_instance_id"]
                    or row["buffer_id"] != self.zone["buffer_id"] or row["stock_uom"] != "ea"
                    or not row["material_id"] or number(row["transfer_s"]) < 0
                    or row["available_s"] < self.cutoff
                    or any(number(row[k]) != 1 for k in ("quantity", "input_quantity", "output_quantity"))):
                raise ValueError("Unwitnessed handoff, quantity, clock or destination")
