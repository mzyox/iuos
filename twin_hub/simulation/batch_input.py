"""Decode a closed production cohort without relying on solver or verifier internals."""

from hashlib import sha256
import json

from twin_hub.common import second


CLOCKS = ("load_start_s", "load_end_s", "start_s", "end_s", "unload_start_s", "release_s")
PREFIX = {"formed": (0,), "loading": (1,), "running": (3, 4), "unloading": (5,), "completed": (6,)}
IDENTITY = ("batch_id", "resource_id", "stock_uom", "recipe_family", "member_instance_ids")


def number(n):
    if type(n) is not int:
        raise ValueError("Batch times and counts require integers")
    return n


def _validate_cycle(row, cutoff):
    c = row["cycle"]
    members = row["member_instance_ids"]
    key = [row[name] for name in IDENTITY[:-1]] + [sorted(members)]
    digest = sha256(json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    if (not all(key) or row["stock_uom"] != "ea" or digest != c["membership_sha256"]
            or len(set(members)) != len(members) or not 0 < number(c["min_load"]) <= len(members) <= number(c["max_load"])
            or any(number(c[k]) <= 0 for k in ("load_s", "process_s", "unload_s"))):
        raise ValueError("Invalid batch membership, load, recipe or duration")
    for name in ("load_windows_s", "unload_windows_s"):
        if not c[name] or any(number(a) >= number(b) for a, b in c[name]):
            raise ValueError("Invalid whole-phase availability window")
    actual, state = c["actual"], c["state"]
    n = len(actual)
    if (n not in PREFIX.get(state, ()) or set(actual) != set(CLOCKS[:n])
            or any(number(t) > cutoff for t in actual.values())):
        raise ValueError("Failed, partial or contradictory batch history")
    if n:
        begin = actual["load_start_s"] + c["load_s"]
        end = begin + c["process_s"]
        unload = actual.get("unload_start_s", end)
        clocks = actual["load_start_s"], begin, begin, end, unload, unload + c["unload_s"]
        if (any(actual[k] != t for k, t in zip(CLOCKS[:n], clocks)) or unload < end
                or n in (1, 3, 5) and clocks[n] <= cutoff):
            raise ValueError("Actual phase disagrees with the configured common clock")


def _visits(cut, segment):
    visits, paths, units = {}, {}, {}
    orders = {o["order_id"]: o for o in cut["orders"]}
    for unit in cut["units"]:
        uid, oid = unit["unit_id"], unit["order_id"]
        entries = unit["operation_instances"]
        if (unit["status"] != "normal" or unit["unit_kind"] != "primary" or unit.get("current_position")
                or uid in units or oid in paths or number(orders[oid]["quantity"]) != 1
                or not entries or len(entries) != len(unit["route"])):
            raise ValueError("Expected one explicit primary route per batch order")
        units[uid], paths[oid] = unit, []
        for ref, visit in zip(unit["route"], entries, strict=True):
            iid = visit["operation_instance_id"]
            if (not iid or iid in visits or visit["unit_id"] != uid or not visit["route_version"]
                    or visit["route_version"] != unit.get("route_version", visit["route_version"])
                    or number(visit["visit_index"]) < 1 or ref not in (visit["operation_id"], iid)):
                raise ValueError("Invalid batch operation identity")
            paths[oid].append(iid)
            visits[iid] = dict(visit, order_id=oid, segment_id=segment["segment_id"], quantity=1)
    if paths.keys() != orders.keys() or sorted(visits) != sorted(segment["operation_instance_ids"]):
        raise ValueError("Batch segment membership does not cover the cut")
    return visits, paths, units


def _qualified(spec, r):
    roles = {r["resource_id"], r["role"], *r.get("groups", ())}
    return (r["dimension"] == "equipment" and len(spec["required_roles"]) == 1
            and set(spec["required_roles"]) <= roles
            and set(spec["required_capabilities"]) <= set(r.get("capabilities", ())))


class BatchInput:
    def __init__(self, cut, allocations, *, instructions_only=False):
        topology, model = cut["topology"], "discrete_job_shop"
        if (cut["protocol_version"] != "1.1" or cut["plant"]["planning_model"] != model
                or len(topology["segments"]) != 1 or topology["segments"][0]["planning_model"] != model
                or topology["slots"] or topology["handoffs"] or cut.get("assemblies") or cut.get("buffers")
                or any(cut.get(k) for k in ("schedules", "executions", "shared_executions", "buffer_events",
                                             "inventory_reservations", "assembly_bindings"))
                or cut.get("materials", {}).get("requirements") or cut.get("materials", {}).get("supplies")
                or any(cut["processes"].get(k) for k in ("parameters", "run_length_bounds", "sliding_window_caps"))
                or any(r["capacity"] != 1 for r in cut["resources"])):
            raise ValueError("Unsupported batch cut")
        segment, = topology["segments"]
        self._load(cut, segment)
        self._allocations(allocations, instructions_only)

    def _load(self, cut, segment):
        topology = cut["topology"]
        self.segment = segment["segment_id"]
        self.cutoff = second(cut["as_of"]) - second(cut["plant"]["shift_start"])
        self.visits, self.paths, self.units = _visits(cut, segment)
        self.specs = {s["operation_id"]: s for s in cut["processes"]["operations"]}
        self.resources = {r["resource_id"]: r for r in cut["resources"]}
        self.orders = {o["order_id"]: o for o in cut["orders"]}
        self.batches, self.details, self.hints = {}, {}, {}
        if len(self.specs) != len(cut["processes"]["operations"]) or len(self.resources) != len(cut["resources"]):
            raise ValueError("Duplicate batch operation or machine")
        for row in topology["batches"]:
            self._bind(row)
        for path in self.paths.values():
            if "batch_id" not in self.visits[path[0]]:
                raise ValueError("Missing batch membership")
            for previous, iid in zip(path, path[1:]):
                v = self.visits[iid]
                spec = self.specs[v["operation_id"]]
                if (spec["predecessor_ids"] not in ([self.visits[previous]["operation_id"]], [previous])
                        or set(spec.get("parameters", {})) - {"max_wait_s"}):
                    raise ValueError("Batch suffix must be a single linear transfer")
                choices = [r for r in self.resources.values() if _qualified(self.specs[v["operation_id"]], r)]
                if "batch_id" in v or len(choices) != 1:
                    raise ValueError("Ambiguous downstream resource or repeated membership")
                v.update(batch_id="", resource_ids=[choices[0]["resource_id"]])

    def _allocations(self, allocations, instructions_only):
        for r in allocations:
            self._hint(r, instructions_only)
        if allocations and self.hints.keys() != self.visits.keys():
            raise ValueError("Missing batch or downstream operation")

    def _bind(self, row):
        _validate_cycle(row, self.cutoff)
        bid, rid = row["batch_id"], row["resource_id"]
        handler = row["cycle"]["handling_resource_id"]
        if (bid in self.batches or handler == rid or self.resources[handler]["capacity"] != 1
                or self.resources[handler].get("shift_quota") is not None
                or len({self.visits[i]["operation_id"] for i in row["member_instance_ids"]}) != 1
                or self.resources[rid]["capacity"] != 1):
            raise ValueError("Invalid batch resource identity")
        self.batches[bid] = row
        for iid in row["member_instance_ids"]:
            v = self.visits[iid]
            op = v["operation_id"]
            spec = self.specs[op]
            if (spec["duration_s"] != row["cycle"]["process_s"] or spec["predecessor_ids"] or spec.get("parameters")
                    or spec.get("min_lag_s") or "batch_id" in v
                    or self.units[v["unit_id"]]["attributes"][op] != row["recipe_family"]
                    or not _qualified(self.specs[op], self.resources[rid])):
                raise ValueError("Late, duplicate or incompatible batch member")
            v.update(batch_id=bid, resource_ids=[rid])

    def _hint(self, row, instructions_only):
        iid = row["operation_instance_id"]
        v = self.visits[iid]
        expected = {**row, "batch_id": row.get("batch_id", ""), "quantity": row.get("quantity", 1)}
        if (iid in self.hints or any(expected.get(k) != val for k, val in v.items())
                or type(row["visit_index"]) is not int or type(expected["quantity"]) is not int
                or ("slot_id" in row) != ("slot_id" in v) or "handoff_id" in row):
            raise ValueError("Inconsistent batch dispatch identity")
        self.hints[iid] = number(row["start_s"])
        if bid := v["batch_id"]:
            detail = row.get("batch_phase")
            if not detail or bid != detail["batch_id"] or self.details.setdefault(bid, detail) != detail:
                raise ValueError("Missing or conflicting batch phase instructions")
            if not instructions_only:
                self._check_phase(bid, detail, row)
            if self.hints[iid] != detail["start_s"]:
                raise ValueError("Individual member cannot change the batch clock")
        elif "batch_phase" in row:
            raise ValueError("Unexpected batch clock on downstream operation")

    def _check_phase(self, bid, detail, row):
        batch = self.batches[bid]
        cycle = batch["cycle"]
        load, begin, start, end, unload, release = (number(detail[k]) for k in CLOCKS)
        if (set(detail) != {*IDENTITY, *CLOCKS, "handling_resource_id", "segment_id"}
                or any(detail[k] != batch[k] for k in IDENTITY[:-1])
                or sorted(detail["member_instance_ids"]) != sorted(batch["member_instance_ids"])
                or detail["handling_resource_id"] != cycle["handling_resource_id"] or detail["segment_id"] != self.segment
                or begin != start or begin - load != cycle["load_s"] or end - start != cycle["process_s"]
                or unload < end or release - unload != cycle["unload_s"] or row.get("end_s", end) != end
                or any(detail[k] != v for k, v in cycle["actual"].items())):
            raise ValueError("Invalid projected batch identity, phase or actual prefix")
