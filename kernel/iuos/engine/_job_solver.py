"""Second-accurate CP-SAT strategy for independent orders with operation DAGs."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import timedelta
from math import ceil, isfinite
from time import monotonic, perf_counter

from iuos.domain import CandidatePlan, OperationSpec, ScheduledOperation
from iuos.domain.instances import instance_fields, instance_key
from iuos.domain.discrete_extensions import discrete_active
from iuos.domain.solver_status import sufficient_conflict

from ._cp_freeze import job_freezes
from ._cp_search import optimize_job, stable_quality
from ._job_extensions import add_discrete_rules, processing_intervals
from ._job_held import occupied_by_hold, reserve_stations
from ._job_isolation import split_order
from ._job_selection import select_jobs
from ._job_inventory import add_buffers, job_shortages
from ._job_lots import add_job_lots
from ._lot_model import materialize_lots
from ._shift_quota import job_quota_constraints
from ._job_fifo import add_fifo, check_fifo_entry_ties
from ._job_progress import completed_keys, job_reservations, locked_jobs
from ._job_precedence import add_precedence
from ._schedule_time import APPROVAL_WINDOW_SECONDS, effective_due_seconds, interval_window, job_clock
from .graph_sync import latest_telemetry, resource_rejection, telemetry_rejection
from ._strategy import CoverageError


@dataclass
class _Operation:
    order_id: str
    spec: OperationSpec
    start: object
    end: object
    choices: dict = field(default_factory=dict)
    locked: ScheduledOperation | None = None


class _Schedule:
    def __init__(self, model, graph, plan, shift, earliest):
        self.model, self.graph, self.plan = model, graph, plan
        self.extended = discrete_active(graph)
        self.build_started = perf_counter()
        self.shift, self.earliest = shift, earliest
        self.latest = latest_telemetry(graph.telemetry)
        self.tasks, self.due, self.assumptions, self.rejected = {}, {}, {}, {}
        self.intervals = defaultdict(list)
        self.costs = []
        self.horizon = self.assume("horizon", plan.plant_namespace, horizon_s=plan.horizon_s)

    def assume(self, constraint, object_id, **details):
        literal = self.model.new_bool_var(f"{constraint}/{object_id}")
        self.model.add_assumption(literal)
        self.assumptions[literal.index] = dict(constraint=constraint, object_id=object_id, **details)
        return literal

    def assign(self, task):
        model, operation = self.model, task.spec
        roles = sorted(set(operation.required_roles)) or [None]
        choices = {role: [] for role in roles}
        for rid, resource in sorted(self.graph.resources.items()):
            name = f"{task.order_id}/{operation.operation_instance_id}/{rid}"
            reason = resource_rejection(resource, operation) or telemetry_rejection(resource, self.latest.get(rid))
            if reason:
                self.rejected[name] = reason
                continue
            selected = model.new_bool_var(name)
            task.choices[rid] = selected
            matched = [role for role in roles if role is None or resource.matches_role(role)]
            if len(matched) == 1:
                choices[matched[0]].append(selected)
            else:
                slots = [model.new_bool_var(f"{name}/{role}") for role in matched]
                for role, slot in zip(matched, slots):
                    choices[role].append(slot)
                model.add(sum(slots) == selected)
        processing_intervals(self, task)
        for role, options in choices.items():
            if options:
                model.add_exactly_one(options)
            else:
                unavailable = self.assume("resource_assignment", f"{task.order_id}/{operation.operation_id}", role=role)
                model.add(unavailable == 0)

    def add_order(self, order_id, locked):
        order = self.graph.orders.get(order_id)
        process = self.graph.processes.get(order.process_key) if order else None
        if not process or (not process.operations and not split_order(self.graph, order_id)):
            raise ValueError(f"Missing process operations for {order_id}")
        due = effective_due_seconds(order, self.shift, self.plan.plant_timezone)
        if due is not None and type(due) is not int:
            raise ValueError(f"Invalid deadline for {order_id}: expected integer seconds")
        self.due[order_id] = due
        if due is not None and not self.plan.allow_tardiness:
            deadline = self.assume("hard_deadline", order_id, due_s=due)
        for spec in process.operations:
            key = (order_id, spec.operation_instance_id)
            name = "/".join(key)
            if type(spec.processing_s) is not int or type(spec.min_lag_s) is not int:
                raise ValueError(f"Duration and lag must be whole seconds: {name}")
            if key in self.tasks or spec.processing_s <= 0 or spec.min_lag_s < 0:
                raise ValueError(f"Duplicate operation, nonpositive duration or negative lag: {name}")
            if fixed := locked.get(key):
                if (fixed.operation_id != spec.operation_id or fixed.visit_index != spec.visit_index
                        or spec.unit_id and fixed.unit_id != spec.unit_id):
                    raise ValueError(f"Locked operation definition or visit changed: {key}")
                active = self.assume("execution_locks", name, start_s=fixed.start_s, end_s=fixed.end_s)
                task = _Operation(order_id, spec, fixed.start_s, fixed.end_s, locked=fixed)
                if due is not None and not self.plan.allow_tardiness:
                    self.model.add(fixed.end_s <= due).only_enforce_if(active, deadline)
                for rid in fixed.resource_ids:
                    if occupied_by_hold(self.graph, rid, fixed.unit_id):
                        continue
                    self.intervals[rid].append(self.model.new_optional_fixed_size_interval_var(
                        fixed.start_s, fixed.duration_s, active, name))
            else:
                upper = max(self.earliest, self.plan.horizon_s) + spec.processing_s
                start = self.model.new_int_var(self.earliest, upper, name + "/start")
                end = self.model.new_int_var(self.earliest, upper, name + "/end")
                task = _Operation(order_id, spec, start, end)
                self.model.add(end <= self.plan.horizon_s).only_enforce_if(self.horizon)
                if due is not None and not self.plan.allow_tardiness:
                    self.model.add(end <= due).only_enforce_if(deadline)
                    cycles = spec.parameters.get("resource_cycle_s", {}) if self.extended else {}
                    if due < self.earliest + min(cycles.values(), default=spec.processing_s):
                        self.rejected[order_id] = f"deadline missed ({order.due_at or due})"
                self.assign(task)
            self.tasks[key] = task

    def add_calendar(self, rid, window):
        try:
            a, b = interval_window(*window, self.shift, self.plan.plant_timezone)
            if b < a:
                raise ValueError("reversed interval")
        except (OverflowError, TypeError, ValueError):
            self.rejected[f"calendar/{rid}"] = "invalid resource unavailable window"
            a, b = self.earliest, self.plan.horizon_s
        if b == a:
            return
        available = self.assume("unavailable_windows", rid, starts_at=window[0], ends_at=window[1])
        for task in self.tasks.values():
            if rid in task.choices:
                before = self.model.new_bool_var(f"before/{rid}/{a}")
                active = [available, task.choices[rid]]
                self.model.add(task.end <= a).only_enforce_if(*active, before)
                self.model.add(task.start >= b).only_enforce_if(*active, before.Not())

    def resources(self):
        external = defaultdict(lambda: defaultdict(int))
        for booking, start, end in job_reservations(self.graph, self.tasks, self.shift, self.plan):
            if start is None or end is None or end < start:
                self.rejected[f"existing/{booking.allocation_id}"] = "invalid existing allocation window"
                start, end = self.earliest, self.plan.horizon_s
            for rid in set(booking.resource_ids) & self.intervals.keys():
                if occupied_by_hold(self.graph, rid, booking.unit_id):
                    continue
                external[rid][start] += 1
                external[rid][end] -= 1
        for rid, intervals in self.intervals.items():
            resource = self.graph.resources.get(rid)
            capacity = max(1, resource.capacity) if resource else 1
            demands = [1] * len(intervals)
            level = 0
            previous = None
            for second, delta in sorted(external[rid].items()):
                if level:
                    intervals.append(self.model.new_fixed_size_interval_var(previous, second - previous, rid))
                    demands.append(min(level, capacity))
                level += delta
                previous = second
            for window in resource.unavailable_windows if resource else ():
                self.add_calendar(rid, window)
            total = sum(demands)
            if total > capacity:
                active = self.assume("resource_non_overlap", rid, capacity=capacity)
                # Cumulative capacity is an affine expression; removing this assumption releases every slot.
                capacity = total - (total - capacity) * active
            self.model.add_cumulative(intervals, demands, capacity)

    def build(self):
        plan = self.plan
        locked = locked_jobs(self.graph, plan.order_ids, self.shift, plan.as_of)
        completed = completed_keys(self.graph)
        for order_id in plan.order_ids:
            self.add_order(order_id, locked)
        if locked.keys() - self.tasks.keys():
            raise ValueError("新工艺路线缺少已开工工序")
        if self.extended:
            add_discrete_rules(self)
        add_precedence(self, completed)
        reserve_stations(self)
        self.resources()
        job_quota_constraints(self)
        add_buffers(self.model, self.graph, self.tasks, self.assume)
        self.lots = add_job_lots(self.model, self.graph, self.tasks, self.shift, plan.as_of, self.assume)
        self.fifo = add_fifo(self.model, self.graph, self.tasks, self.shift, plan.as_of, self.assume)

    def objectives(self, approval_lead_seconds):
        model, plan = self.model, self.plan
        self.tardiness = {}
        if plan.allow_tardiness:
            for order, due in self.due.items():
                ends = [task.end for task in self.tasks.values() if task.order_id == order]
                if not ends:
                    continue
                late = model.new_int_var(0, 2**40, f"tardiness/{order}")
                model.add_max_equality(late, [0, *(end - due for end in ends)] if due is not None else [0])
                self.tardiness[order] = late
        self.weighted = sum(self.graph.orders[k].tardiness_weight * late for k, late in self.tardiness.items())
        pending = [task.start for task in self.tasks.values() if not task.locked]
        preferred = self.earliest if plan.objective == "reschedule_stable" else min(plan.horizon_s, self.earliest + approval_lead_seconds)
        self.review = None
        if pending and preferred > self.earliest:
            self.review = model.new_int_var(self.earliest, preferred, "review_until")
            model.add_min_equality(self.review, [preferred, *pending])
        origin = self.review if self.review is not None and not self.extended else self.earliest
        self.makespan = model.new_int_var(0, 2**40, "makespan")
        model.add_max_equality(self.makespan, [0, *(task.end - origin for task in self.tasks.values())])
        self.score = self.makespan
        if plan.objective == "reschedule_stable":
            self.score = self.makespan + sum(self.costs)
        if plan.objective in ("energy", "makespan_energy"):
            self.score = sum(self.costs) if plan.objective == "energy" else self.makespan * 100 + sum(self.costs) * 60

    def materialize(self, solver):
        operations = []
        for task in self.tasks.values():
            if task.locked:
                operations.append(task.locked)
                continue
            start, end = solver.value(task.start), solver.value(task.end)
            resources = tuple(rid for rid, used in task.choices.items() if solver.value(used))
            operations.append(ScheduledOperation(
                task.order_id, task.spec.operation_id, resources, (self.shift + timedelta(seconds=start)).isoformat(),
                (self.shift + timedelta(seconds=end)).isoformat(), ceil(start / 60), ceil(end / 60),
                ceil((end-start) / 60), duration_s=end-start, start_s=start, end_s=end,
                quantity=1 if task.spec.unit_id and split_order(self.graph, task.order_id) else None, **instance_fields(task.spec),
            ))
        return tuple(sorted(operations, key=lambda op: (op.start_s, instance_key(op))))


def _solve_job(cp_model, graph, order_ids=None, horizon_min=480, objective="makespan_energy",
              shift_start="08:00", plant_timezone="UTC", *, approval_lead_seconds=APPROVAL_WINDOW_SECONDS,
              max_solve_seconds=10.0, horizon_s=None, allow_tardiness=False, as_of=None, feasibility_only=False,
              anchors=None, stability=None, search=None):
    if objective not in ("makespan", "makespan_energy", "energy", "reschedule_stable"):
        raise ValueError(f"Unsupported scheduling objective: {objective}")
    if type(approval_lead_seconds) is not int or approval_lead_seconds < 0:
        raise ValueError("Review window must be nonnegative integer seconds")
    if not isfinite(max_solve_seconds) or max_solve_seconds <= 0:
        raise ValueError("Invalid solver time limit")
    started = monotonic()
    orders = tuple(sorted(set(graph.orders if order_ids is None else order_ids)))
    for oid in orders:
        order = graph.orders.get(oid)
        if order and (type(order.tardiness_weight) is not int or order.tardiness_weight <= 0):
            raise ValueError(f"Invalid tardiness_weight for {oid}: expected a positive integer")
    latest = latest_telemetry(graph.telemetry)
    disabled = tuple(sorted(rid for rid, resource in graph.resources.items()
                            if not resource.is_available() or telemetry_rejection(resource, latest.get(rid))))
    if graph.planning.shift_started_at:
        plant_timezone = graph.planning.plant_timezone
    shift, earliest = job_clock(graph, shift_start, plant_timezone, as_of)
    limit = horizon_s if horizon_s is not None else earliest + horizon_min * 60
    if graph.planning.horizon_s:
        limit = min(limit, graph.planning.horizon_s)
    plan = CandidatePlan("", graph.plant_namespace, (), graph.version_tokens, objective,
                         created_at=graph.synced_at, feasible=False, disabled_resources=disabled,
                         plant_timezone=plant_timezone, shift_start=shift_start, order_ids=orders,
                         shift_started_at=shift.isoformat(), horizon_s=limit, as_of=as_of,
                         wall_clock_bound=graph.planning.wall_clock_bound or not graph.planning.shift_started_at,
                         allow_tardiness=allow_tardiness)
    if not orders or limit <= 0:
        reason = {"constraint": "plan_scope" if not orders else "horizon", "object_id": graph.plant_namespace}
        return replace(plan, status="INFEASIBLE", infeasibility_explanation=sufficient_conflict([reason], "input_bounds"))
    schedule = _Schedule(cp_model.CpModel(), graph, plan, shift, earliest)
    try:
        schedule.build()
    except CoverageError:
        raise
    except (OverflowError, ValueError, TypeError) as exc:
        return replace(plan, status="MODEL_INVALID", rejected_candidates={"invalid_input": str(exc)})
    schedule.freeze = job_freezes(schedule, anchors or {})
    schedule.objectives(approval_lead_seconds)
    solver, status, core = optimize_job(cp_model, schedule, started + max_solve_seconds, feasibility_only, stability, search)
    plan = replace(plan, status=status, lexicographic_stages=schedule.ledger,
                   rejected_candidates=schedule.rejected, solver_seconds=monotonic() - started)
    if status == "INFEASIBLE":
        if any(index not in schedule.assumptions for index in core):
            core = ()
        reasons = [schedule.assumptions[index] for index in core] or list(schedule.assumptions.values())
        shortages = job_shortages(graph, limit, order_ids=orders, allow_tardiness=allow_tardiness,
                                  origin=shift, zone=plant_timezone)
        method = "cp_sat_assumptions" if core else "all_active_constraints"
        return replace(plan, infeasibility_explanation=sufficient_conflict(reasons, method), material_shortages=shortages)
    if status not in ("OPTIMAL", "FEASIBLE"):
        return plan
    check_fifo_entry_ties(schedule.fifo, solver)
    span = solver.value(schedule.makespan)
    return replace(plan, feasible=True, operations=schedule.materialize(solver), makespan_s=span,
                   solver_quality=stable_quality(schedule, solver),
                   total_cost=solver.value(sum(schedule.costs)) if schedule.ledger or schedule.extended else 0,
                   frozen_violations_count=solver.value(sum(schedule.freeze)),
                   material_lot_allocations=materialize_lots(schedule.lots, solver),
                   makespan_min=ceil(span / 60), objective_score=solver.value(schedule.score),
                   tardiness_s={key: solver.value(value) for key, value in schedule.tardiness.items()},
                   total_tardiness_s=solver.value(schedule.weighted))


def solve_job(cp_model, graph, order_ids=None, *args, **kwargs):
    return select_jobs(_solve_job, cp_model, graph, order_ids, args, kwargs)
