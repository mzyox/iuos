"""Closed production batches, a shared handling station and unary suffix visits."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from time import perf_counter

from iuos.domain import CandidatePlan, ScheduledOperation
from iuos.domain.instances import instance_fields
from iuos.domain.plant_time import plant_zone
from iuos.domain.solver_status import sufficient_conflict
from iuos.domain.telemetry import latest_telemetry, telemetry_rejection
from ._schedule_time import effective_due_seconds, flow_as_of, interval_window, job_clock
from ._strategy import CoverageError


_CLOCKS = ("load_start_s", "load_end_s", "start_s", "end_s", "unload_start_s", "release_s")


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchOperation(ScheduledOperation):
    batch_id: str
    segment_id: str


def _reject(key):
    raise CoverageError("discrete_job_shop", {"production_batch": [key]})


def batch_request(graph, orders, objective, as_of, freeze, baseline, lns):
    if orders is not None and (len(orders) != len(graph.orders) or set(orders) != graph.orders.keys()):
        raise CoverageError(graph.planning_model, {"production_batch": ["partial_scope"]})
    if objective != "makespan" or freeze or baseline is not None or lns:
        raise CoverageError(graph.planning_model, {"production_batch": ["planning_options"]})
    return flow_as_of(graph.batch_as_of, as_of)


def _prefix(batch, reported, cut):
    c = batch.cycle
    actual = c["actual"]
    n = len(actual)
    sizes = dict(formed=(0,), loading=(1,), running=(3, 4), unloading=(5,), completed=(6,))
    if n not in sizes.get(c["state"], ()) or set(actual) != set(_CLOCKS[:n]):
        _reject(batch.batch_id)
    if not n:
        return
    a = actual["load_start_s"] + c["load_s"]
    b = a + c["process_s"]
    u = actual.get("unload_start_s", b)
    values = (actual["load_start_s"], a, a, b, u, u + c["unload_s"])
    if (u < b or any(actual[k] != v or v > reported for k, v in zip(_CLOCKS[:n], values))
            or (n in (1, 3, 5) and values[n] <= cut)):
        _reject(batch.batch_id)


def _qualified(resource, op):
    return (resource.dimension == "equipment" and len(op.required_roles) == 1
            and resource.matches_role(op.required_roles[0])
            and resource.capabilities.issuperset(op.required_capabilities))


class _Batches:
    operation_type = BatchOperation

    def __init__(self, model, graph, as_of, horizon):
        self.model, self.graph, self.limit = model, graph, horizon
        self.zone = graph.planning.plant_timezone
        self.origin, self.cut = job_clock(graph, "", self.zone, as_of)
        self.reported = (datetime.fromisoformat(graph.batch_as_of) - self.origin) // timedelta(seconds=1)
        self.latest = latest_telemetry(graph.telemetry)
        self.segment = graph.topology.segments[0].segment_id
        self.intervals, self.usage = defaultdict(list), defaultdict(list)
        self.phases, self.members, self.visits = {}, {}, []

    def _occupy(self, rid, start, end, length):
        m, resource = self.model, self.graph.resources[rid]
        self.intervals[rid].append(m.new_interval_var(start, length, end, rid))
        if not resource.is_available() or telemetry_rejection(resource, self.latest.get(rid), as_of=self.graph.synced_at):
            m.add(end <= self.cut)
        for a, b in resource.unavailable_windows:
            left, right = interval_window(a, b, self.origin, self.zone)
            if left >= right:
                raise ValueError(f"Invalid calendar interval on {rid}")
            before = m.new_bool_var("before_outage")
            m.add(end <= left).only_enforce_if(before)
            m.add(start >= right).only_enforce_if(~before)

    def _window(self, start, end, windows):
        choices = []
        for left, right in windows:
            chosen = self.model.new_bool_var("phase_window")
            self.model.add(start >= left).only_enforce_if(chosen)
            self.model.add(end <= right).only_enforce_if(chosen)
            choices.append(chosen)
        self.model.add_bool_or(choices)

    def _batch(self, batch):
        _prefix(batch, self.reported, self.cut)
        m, c = self.model, batch.cycle
        actual, rid = c["actual"], batch.resource_id
        lower = min(0, actual.get("load_start_s", 0))
        phases = {k: m.new_int_var(lower, self.limit, f"{batch.batch_id}/{k}") for k in _CLOCKS}
        self.phases[batch.batch_id] = phases
        load, loaded, start, end, unload, release = phases.values()
        for key, value in actual.items():
            m.add(phases[key] == value)
        if not actual:
            m.add(load >= self.cut)
        if "unload_start_s" not in actual:
            m.add(unload >= self.cut)
        m.add(start == loaded)
        m.add(end == start + c["process_s"])
        m.add(unload >= end)
        self._window(load, loaded, c["load_windows_s"])
        self._window(unload, release, c["unload_windows_s"])
        self._occupy(c["handling_resource_id"], load, loaded, c["load_s"])
        self._occupy(c["handling_resource_id"], unload, release, c["unload_s"])
        self._occupy(rid, load, release, m.new_int_var(1, self.limit - lower, "occupied"))
        in_shift = m.new_bool_var("processed_this_shift")
        m.add(end > 0).only_enforce_if(in_shift)
        m.add(end <= 0).only_enforce_if(~in_shift)
        self.usage[rid].append(len(batch.member_instance_ids) * in_shift)
        for vid in batch.member_instance_ids:
            if vid in self.members:
                _reject(vid)
            self.members[vid] = batch

    def _suffix(self, op, prior_end, released):
        m = self.model
        eligible = [rid for rid, r in self.graph.resources.items() if _qualified(r, op)]
        if len(eligible) != 1:
            _reject(op.operation_instance_id)
        rid, = eligible
        start = m.new_int_var(0, self.limit, "suffix_start")
        end = m.new_int_var(0, self.limit, "suffix_end")
        m.add(start >= self.cut)
        m.add(start >= released)
        m.add(start >= prior_end + op.min_lag_s)
        if "max_wait_s" in op.parameters:
            m.add(start <= prior_end + op.parameters["max_wait_s"])
        self._assign_suffix(rid, op, start, end)
        self.usage[rid].append(1)
        return rid, start, end

    def _assign_suffix(self, rid, op, start, end):
        self._occupy(rid, start, end, op.processing_s)

    def _route(self, unit):
        order = self.graph.orders[unit["order_id"]]
        ops = self.graph.processes[order.process_key].operations
        first = ops[0]
        batch = self.members[first.operation_instance_id]
        rid = batch.resource_id
        if not _qualified(self.graph.resources[rid], first) or first.processing_s != batch.cycle["process_s"]:
            _reject(batch.batch_id)
        phase = self.phases[batch.batch_id]
        end, release = phase["end_s"], phase["release_s"]
        self.visits.append((order.order_id, first, rid, batch.batch_id, phase["start_s"], end))
        for op in ops[1:]:
            rid, start, end = self._suffix(op, end, release)
            release = end
            self.visits.append((order.order_id, op, rid, "", start, end))
        due = effective_due_seconds(order, self.origin, self.zone)
        if due is not None:
            self.model.add(release <= due)
        return release

    def build(self):
        for batch in self.graph.topology.batches:
            self._batch(batch)
        tails = [self._route(u) - self.cut for u in self.graph.units]
        for rid, intervals in self.intervals.items():
            self.model.add_no_overlap(intervals)
            quota = self.graph.resources[rid].shift_quota
            if quota is not None:
                self.model.add(sum(self.usage[rid]) <= quota)
        span = self.model.new_int_var(0, self.limit, "remaining_makespan")
        self.model.add_max_equality(span, [0, *tails])
        return span

    def result(self, solver):
        return {"batches": tuple(self.rows(solver))}

    def run(self, cp, seconds, elapsed, search, mode):
        solver = cp.CpSolver()
        solver.parameters.max_time_in_seconds = seconds
        solver.parameters.num_search_workers = 1
        status = solver.status_name(solver.solve(self.model))
        return solver, status, solver.wall_time, {}

    def conflicts(self):
        return [dict(constraint="production_batch", object_id=b.batch_id) for b in self.graph.topology.batches]

    def _identity(self, solver, op, batch_id):
        return dict(batch_id=batch_id, segment_id=self.segment)

    def operations(self, solver):
        for order, op, rid, batch_id, start, end in self.visits:
            a, b = solver.value(start), solver.value(end)
            yield self.operation_type(order, op.operation_id, (rid,),
                                      (self.origin + timedelta(seconds=a)).isoformat(),
                                      (self.origin + timedelta(seconds=b)).isoformat(),
                                      ceil(a/60), ceil(b/60), ceil((b-a)/60), quantity=1,
                                      duration_s=b-a, start_s=a, end_s=b, **instance_fields(op),
                                      **self._identity(solver, op, batch_id))

    def rows(self, solver):
        for batch in sorted(self.graph.topology.batches, key=lambda row: row.batch_id):
            clocks = {k: solver.value(v) for k, v in self.phases[batch.batch_id].items()}
            yield dict(batch_id=batch.batch_id, resource_id=batch.resource_id,
                       handling_resource_id=batch.cycle["handling_resource_id"],
                       member_instance_ids=batch.member_instance_ids, segment_id=self.segment,
                       recipe_family=batch.recipe_family, stock_uom=batch.stock_uom, **clocks)


def solve_batch(cp_model, graph, *, horizon_min, horizon_s, as_of, max_solve_seconds, feasibility_only,
                factory=_Batches, search=None, mode="exact"):
    if horizon_min is not None and (type(horizon_min) is not int or horizon_min <= 0):
        raise ValueError("horizon_min must be positive integer minutes")
    _, cut = job_clock(graph, "", graph.planning.plant_timezone, as_of)
    limit = graph.planning.horizon_s
    limit = min(limit, cut + horizon_min * 60 if horizon_min is not None else horizon_s or limit)
    if not 0 < limit < 2**60:
        _reject("horizon_s")
    started = perf_counter()
    schedule = factory(cp_model.CpModel(), graph, as_of, limit)
    try:
        span = schedule.build()
    except CoverageError as exc:
        raise CoverageError(graph.planning_model, exc.unsupported) from exc
    if not feasibility_only:
        schedule.model.minimize(span)
    elapsed = perf_counter() - started
    solver, status, runtime, metrics = schedule.run(cp_model, max_solve_seconds, elapsed, search, mode)
    feasible = status in ("OPTIMAL", "FEASIBLE")
    seconds = solver.value(span) if feasible else 0
    ops = sorted(schedule.operations(solver), key=lambda x: (x.start_s, x.unit_id, x.operation_instance_id)) if feasible else ()
    reason = {}
    if status == "INFEASIBLE":
        reason = sufficient_conflict(schedule.conflicts(), "all_active_constraints")
    return CandidatePlan(
        "", graph.plant_namespace, ops, graph.version_tokens, "makespan", created_at=graph.synced_at,
        feasible=feasible, status=status, solver_seconds=runtime, dispatch_executable=False,
        order_ids=tuple(sorted(graph.orders)), objective_score=seconds, makespan_s=seconds, makespan_min=ceil(seconds/60),
        shift_started_at=graph.planning.shift_started_at, plant_timezone=schedule.zone, as_of=as_of,
        shift_start=schedule.origin.astimezone(plant_zone(schedule.zone)).strftime("%H:%M"),
        wall_clock_bound=graph.planning.wall_clock_bound, horizon_s=limit, infeasibility_explanation=reason,
        flow_result=schedule.result(solver) if feasible else {}, search_telemetry=metrics,
    )
