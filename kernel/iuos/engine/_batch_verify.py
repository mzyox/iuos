"""Independent whole-batch proof over physical visits, closed membership and phase clocks."""

from collections import Counter, defaultdict
from datetime import datetime
from itertools import pairwise
from math import ceil

from iuos.domain import VerificationCertificate, sha256_hex
from iuos.domain.plan_identity import plan_digest
from iuos.domain.plant_time import plant_zone
from iuos.domain.telemetry import exceeds_temperature, latest_telemetry, telemetry_rejection
from ._execution_windows import shift_second
from ._schedule_time import effective_due_seconds, interval_window, job_clock


_CLOCK = ("load_start_s", "load_end_s", "start_s", "end_s", "unload_start_s", "release_s")
_COLUMNS = {*_CLOCK, "batch_id", "segment_id", "resource_id", "handling_resource_id", "member_instance_ids",
            "recipe_family", "stock_uom"}


def _unique(rows, field):
    result = {}
    for row in rows:
        key = getattr(row, field) if hasattr(row, field) else row[field]
        if not isinstance(key, str) or not key or key in result:
            raise ValueError(f"Invalid or duplicate {field}: {key}")
        result[key] = row
    return result


class _Audit:
    result_fields = {"batches"}

    def __init__(self, z3, graph, plan, segment=None):
        self.z3, self.graph, self.plan = z3, graph, plan
        self.origin, self.cut = job_clock(graph, plan.shift_start, plan.plant_timezone, plan.as_of)
        if segment is None:
            segment, = graph.topology.segments
        self.segment = segment
        self.visit_ids = set(segment.operation_instance_ids)
        self.capacity = {}
        self.slot_by_visit = {}
        self.snapshot = datetime.fromisoformat(graph.batch_as_of)
        self.checks, self.members, self.loads = [], {}, defaultdict(list)
        self.ops = _unique(plan.operations, "operation_instance_id")
        self.ends = []
        self.quota = Counter()

    def check(self, name, valid, **details):
        condition = self.z3.BoolVal(valid) if type(valid) is bool else valid
        self.checks.append((condition, dict(invariant=name, **details)))

    def contract(self):
        plan, graph = self.plan, self.graph
        exact = (plan.dispatch_executable is False and plan.order_ids == tuple(sorted(graph.orders)) and plan.objective == "makespan"
                 and plan.allow_tardiness is False and not plan.tardiness_s and plan.total_tardiness_s == 0
                 and not plan.assembly_rebindings and not plan.pending_external_actions and not plan.disabled_resources
                 and not plan.material_lot_allocations and not plan.freeze_horizon_s and not plan.baseline_plan_id
                 and not plan.baseline_operations and plan.total_cost == 0 and set(plan.flow_result) == self.result_fields
                 and plan.wall_clock_bound is graph.planning.wall_clock_bound
                 and plan.plant_timezone == graph.planning.plant_timezone
                 and shift_second(plan.shift_started_at, self.origin) == 0
                 and plan.shift_start == self.origin.astimezone(plant_zone(plan.plant_timezone)).strftime("%H:%M")
                 and datetime.fromisoformat(plan.as_of) >= self.snapshot
                 and type(plan.horizon_s) is int and 0 < plan.horizon_s <= graph.planning.horizon_s)
        self.check("plan_scope", exact and type(plan.total_cost) is int and type(plan.total_tardiness_s) is int)
        supplied = _unique(plan.flow_result["batches"], "batch_id")
        expected = _unique(graph.topology.batches, "batch_id")
        self.check("production_batch", expected.keys() == supplied.keys())
        for bid, batch in expected.items():
            self.batch(batch, supplied[bid])

    def batch(self, batch, row):
        bid, rid, cycle = batch.batch_id, batch.resource_id, batch.cycle
        handler = cycle["handling_resource_id"]
        members = sorted(batch.member_instance_ids)
        digest = sha256_hex([bid, rid, batch.stock_uom, batch.recipe_family, members])
        valid = (set(row) == _COLUMNS and row["resource_id"] == rid and row["handling_resource_id"] == handler
                 and handler != rid and row["segment_id"] == self.segment.segment_id
                 and row["stock_uom"] == batch.stock_uom == "ea" and row["recipe_family"] == batch.recipe_family
                 and sorted(row["member_instance_ids"]) == members and len(set(members)) == len(members)
                 and cycle["min_load"] <= len(members) <= cycle["max_load"] and cycle["membership_sha256"] == digest)
        self.check("batch_membership", valid, batch_id=bid)
        if any(type(row[k]) is not int for k in _CLOCK):
            raise ValueError(f"Noninteger whole-batch phase on {bid}")
        z3 = self.z3
        a, b, c, d, e, f = (z3.IntVal(row[k]) for k in _CLOCK)
        self.check("batch_timing", z3.And(b-a == cycle["load_s"], c == b, d-c == cycle["process_s"],
                   e >= d, f-e == cycle["unload_s"], f <= self.plan.horizon_s), batch_id=bid)
        for left, right, name in ((a, b, "load_windows_s"), (e, f, "unload_windows_s")):
            self.check("batch_window", z3.Or(*(z3.And(left >= lo, right <= hi) for lo, hi in cycle[name])),
                       batch_id=bid, window=name)
        self.progress(bid, cycle, row)
        self.loads[rid].append((bid, a, f))
        self.loads[handler].extend(((bid+"/load", a, b), (bid+"/unload", e, f)))
        if row["end_s"] > 0:
            self.quota[rid] += len(members)
        for vid in members:
            if vid in self.members:
                raise ValueError(f"Visit in two batches: {vid}")
            self.members[vid] = batch, c, d, f

    def progress(self, bid, cycle, row):
        state, actual = cycle["state"], cycle["actual"]
        count = {"formed": 0, "loading": 1, "running": 4 if "end_s" in actual else 3,
                 "unloading": 5, "completed": 6}[state]
        snapshot_cut = (self.snapshot - self.origin).total_seconds()
        same = (set(actual) == set(_CLOCK[:count]) and
                all(type(t) is int and t == row[k] and t <= snapshot_cut for k, t in actual.items()))
        if state == "formed":
            same &= row["load_start_s"] >= self.cut
        if state == "loading":
            same &= row["load_end_s"] > self.cut
        if state == "running":
            same &= row["unload_start_s"] >= self.cut and (count == 4 or row["end_s"] > self.cut)
        if state == "unloading":
            same &= row["release_s"] > self.cut
        self.check("execution_progress", same, batch_id=bid, state=state)

    def routes(self):
        seen, orders = set(), Counter()
        for unit in self.graph.units:
            oid = unit["order_id"]
            order = self.graph.orders[oid]
            orders[oid] += 1
            process = self.graph.processes[order.process_key]
            catalog = _unique(process.operations, "operation_instance_id")
            route = unit["operation_instances"]
            direct = (len(route) == len(unit["route"]) and all(ref in (v["operation_id"], v["operation_instance_id"])
                      for v, ref in zip(route, unit["route"]))
                      and {v["operation_instance_id"] for v in route} == catalog.keys())
            self.check("operation_coverage", direct, order_id=oid)
            prior, previous = None, None
            for binding in route:
                vid, stage = binding["operation_instance_id"], binding["operation_id"]
                if vid in seen:
                    raise ValueError(f"Repeated physical visit {vid}")
                seen.add(vid)
                spec = catalog[vid]
                bound = (spec.operation_id == stage and spec.unit_id == unit["unit_id"]
                         and spec.route_version == binding["route_version"] and spec.visit_index == binding["visit_index"]
                         and spec.predecessor_ids == ((previous,) if previous else ())
                         and (previous is not None or not spec.min_lag_s and not spec.parameters))
                self.check("operation_instance_id", bound, operation=vid)
                prior = self.visit(self.ops[vid], spec, binding, unit, prior)
                previous = vid
            due = effective_due_seconds(order, self.origin, self.plan.plant_timezone)
            if due is not None:
                self.check("deadline", prior[1] <= due, order_id=oid, unit_id=unit["unit_id"], due_s=due)
            self.ends.append(prior[1])
        self.check("operation_coverage", seen == set(self.ops) == self.visit_ids
                   and set(self.members) <= seen and orders == {oid: o.quantity for oid, o in self.graph.orders.items()})

    def location(self, op, batch):
        return op.segment_id == self.segment.segment_id and not getattr(op, "slot_id", "")

    def visit(self, op, spec, binding, unit, prior):
        vid = binding["operation_instance_id"]
        rid, = op.resource_ids
        resource = self.graph.resources[rid]
        batch = self.members.get(vid)
        valid = (op.order_id == unit["order_id"] and op.unit_id == unit["unit_id"] and op.quantity == 1
                 and self.location(op, batch)
                 and getattr(op, "batch_id", "") == (batch[0].batch_id if batch else "")
                 and all(getattr(op, k) == v for k, v in binding.items()))
        self.check("operation_instance_id", valid, operation=vid)
        roles = set(spec.required_roles)
        self.check("resource_qualified", resource.dimension == "equipment" and len(roles) == 1
                   and all(resource.matches_role(r) for r in roles)
                   and resource.capabilities.issuperset(spec.required_capabilities), operation=vid, resource_id=rid)
        if any(type(getattr(op, name)) is not int for name in (
                "visit_index", "quantity", "start_s", "end_s", "duration_s", "start_min", "end_min", "duration_min")):
            raise ValueError(f"Noninteger batch visit fields: {vid}")
        a, b = [shift_second(t, self.origin) for t in (op.starts_at, op.ends_at)]
        start, end = self.z3.IntVal(a), self.z3.IntVal(b)
        typed = ((a, b, b-a) == (op.start_s, op.end_s, op.duration_s) and a < b <= self.plan.horizon_s and
                 (op.start_min, op.end_min, op.duration_min) == (ceil(a/60), ceil(b/60), ceil((b-a)/60)))
        self.check("timing", typed, operation=vid)
        if batch:
            group, left, right, release = batch
            valid = (prior is None and rid == group.resource_id and resource.dimension == "equipment"
                     and spec.processing_s == group.cycle["process_s"] and
                     unit["attributes"][op.operation_id] == group.recipe_family)
            self.check("batch_membership", self.z3.And(valid, start == left, end == right), operation=vid)
            return end, release
        previous, release = prior
        self.check("timing", self.z3.And(end-start == spec.processing_s, start >= self.cut), operation=vid)
        self.check("precedence", self.z3.And(start >= release, start >= previous+spec.min_lag_s), operation=vid)
        if "max_wait_s" in spec.parameters:
            self.check("max_wait", start-previous <= spec.parameters["max_wait_s"], operation=vid)
        self.loads[rid].append((vid, start, end))
        self.quota[rid] += 1
        return end, end

    def resources(self, limit):
        z3 = self.z3
        samples = latest_telemetry(self.graph.telemetry)
        for rid, rows in self.loads.items():
            resource = self.graph.resources[rid]
            sample = samples.get(rid)
            healthy = (resource.capacity == self.capacity.get(rid, 1) and resource.is_available()
                       and not telemetry_rejection(resource, sample, as_of=self.graph.synced_at)
                       and not exceeds_temperature(resource.metrics.get("spindle_temp_c"), limit))
            for key, _, end in rows:
                self.check("resource_available", z3.Or(healthy, end <= self.cut), resource_id=rid, visit=key)
            if resource.shift_quota is not None:
                self.check("shift_quota", self.quota[rid] <= resource.shift_quota, resource_id=rid)
            # These are pinned intervals. In start order, adjacent separation proves all pairwise disjunctions.
            lanes = defaultdict(list)
            for item in rows:
                lanes[self.slot_by_visit.get((rid, item[0]))].append(item)
            for lane in lanes.values():
                lane.sort(key=lambda item: item[1].as_long())
                for (x, _, end), (y, begin, _) in pairwise(lane):
                    self.check("non_overlap", end <= begin, resource_id=rid, visits=(x, y))
            for left, right in resource.unavailable_windows:
                lo, hi = interval_window(left, right, self.origin, self.plan.plant_timezone)
                for key, a, b in rows:
                    self.check("unavailable_windows", z3.And(lo < hi, z3.Or(b <= lo, hi <= a)),
                               resource_id=rid, visit=key)
        span = self.plan.makespan_s
        exact = (all(type(x) is int for x in (span, self.plan.makespan_min, self.plan.objective_score))
                 and span == self.plan.objective_score and self.plan.makespan_min == ceil(span/60))
        ends = [z3.IntVal(0), *(end-self.cut for end in self.ends)]
        self.check("makespan", z3.And(exact, *(span >= t for t in ends), z3.Or(*(span == t for t in ends))))


def verify_batch(z3, graph, plan, limit):
    return _prove(_Audit(z3, graph, plan), limit)


def _prove(audit, limit):
    z3, graph, plan = audit.z3, audit.graph, audit.plan
    audit.contract()
    audit.routes()
    audit.resources(limit)
    prover = z3.Solver()
    prover.add(z3.Or(*(z3.Not(condition) for condition, _ in audit.checks)))
    result = prover.check()
    violations = []
    if result == z3.sat:
        model = prover.model()
        violations = [why for valid, why in audit.checks if z3.is_false(model.eval(valid, model_completion=True))]
    elif result != z3.unsat:
        violations.append(dict(invariant="production_batch", reason=prover.reason_unknown()))
    content = plan_digest(plan)
    change = sha256_hex((content, graph.topology, graph.version_tokens, graph.source_constraints_digest))
    status = str(result).upper()
    return VerificationCertificate("cert-" + sha256_hex((change, status)), plan.plan_id, content, change,
                                   verified=result == z3.unsat, smt_status=status, violations=tuple(violations),
                                   counterexample={**violations[0], "violations": violations} if violations else None,
                                   checked_invariants=tuple(sorted({why["invariant"] for _, why in audit.checks})))
