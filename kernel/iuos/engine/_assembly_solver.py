"""CP-SAT scheduling of statically bound assembly visits on shared plant resources."""

from dataclasses import replace
from math import ceil
from time import monotonic

from iuos.domain import CandidatePlan
from iuos.domain.assembly import binding_failures, missing_assembly_orders
from iuos.domain.assembly_rebinding import binding_gaps
from iuos.domain.slot_flow import slot_model
from iuos.domain.solver_status import sufficient_conflict
from ._assembly_buffers import add_assembly_buffers
from ._assembly_choice import choose_bindings
from ._assembly_edges import add_edges, transfers
from ._assembly_inputs import active_routes, project_assembly
from ._assembly_sequence import flow_rows, sequence_lines
from ._assembly_slots import assign_slots, selected_slots
from ._flow_model import FLOW_GOALS
from ._job_held import reserve_stations
from ._job_lots import add_job_lots
from ._job_progress import locked_jobs
from ._job_solver import _Schedule
from ._cp_search import optimize_job, stable_quality
from ._cp_freeze import job_freezes
from ._lot_model import materialize_lots
from ._schedule_time import job_clock
from ._shift_quota import job_quota_constraints
from .graph_sync import resource_rejection, telemetry_rejection
from .flow_dispatch import scheduled_flow_operations


class AssemblySchedule(_Schedule):
    def __init__(self, model, graph, plan, shift, earliest, routes, slots):
        super().__init__(model, graph, plan, shift, earliest)
        self.routes = routes
        self.slot_model = slots
        self.flow = graph.planning.flow
        self.setup_cost, self.cost_bound = 0, 0

    def assign(self, task):
        if not self.flow:
            return super().assign(task)
        for rid, line in self.flow.lines.items():
            if line.stage != task.spec.operation_id:
                continue
            resource = self.graph.resources[rid]
            if resource_rejection(resource, task.spec) or telemetry_rejection(resource, self.latest.get(rid)):
                continue
            if len(set(task.spec.required_roles)) > 1:
                continue
            name = f"{task.order_id}/{task.spec.operation_instance_id}/{rid}"
            present = self.model.new_bool_var(name)
            task.choices[rid] = present
            cycle = task.spec.parameters.get("resource_cycle_s", {}).get(rid, line.cycle_s)
            self.intervals[rid].append(self.model.new_optional_interval_var(task.start, cycle, task.end, present, name))
        guard = self.assume("resource_assignment", task.spec.operation_instance_id, unit_id=task.spec.unit_id)
        self.model.add(sum(task.choices.values()) == 1).only_enforce_if(guard)

    def build(self):
        plan = self.plan
        locked = locked_jobs(self.graph, plan.order_ids, self.shift, plan.as_of)
        for oid in plan.order_ids:
            self.add_order(oid, locked)
        if locked.keys() - self.tasks.keys():
            raise ValueError("An assembly execution no longer belongs to its physical route")
        edges = tuple(transfers(self.graph, self.routes))
        add_edges(self, edges)
        self.slot_choices = assign_slots(self)
        reserve_stations(self)
        self.resources()
        job_quota_constraints(self)
        add_assembly_buffers(self, edges, self.routes)
        self.lots = add_job_lots(self.model, self.graph, self.tasks, self.shift, plan.as_of, self.assume)
        if self.flow:
            self.setup_cost, self.cost_bound = sequence_lines(self, self.routes)

    def objectives(self, lead):
        super().objectives(0 if self.flow else lead)
        if self.flow:
            self.makespan = self.model.new_int_var(0, self.plan.horizon_s, "shift_completion")
            self.model.add_max_equality(self.makespan, [0, *(t.end for t in self.tasks.values())])
            if self.plan.objective == "reschedule_stable":
                self.score = self.makespan + self.setup_cost
            elif self.plan.objective == "changeover":
                self.score = self.setup_cost * (self.plan.horizon_s + 1) + self.makespan
            else:
                self.score = self.makespan * (self.cost_bound + 1) + self.setup_cost

    def solution(self, plan, solver):
        ops = tuple(replace(op, quantity=1) if not self.tasks[op.order_id, op.operation_instance_id].locked else op
                    for op in self.materialize(solver))
        makespan = solver.value(self.makespan)
        cost = solver.value(self.setup_cost) if self.flow else solver.value(sum(self.costs)) if self.ledger else 0
        claims = tuple(materialize_lots(self.lots, solver))
        late = {k: solver.value(v) for k, v in self.tardiness.items()}
        weighted = solver.value(self.weighted)
        score = solver.value(self.score)
        raw = {}
        if self.flow:
            raw = dict(status=plan.status, stages=flow_rows(self.graph, ops, selected_slots(self, solver)), as_of=plan.as_of,
                       goal=FLOW_GOALS[plan.objective], horizon_s=plan.horizon_s, makespan_s=makespan, total_cost=cost,
                       allow_tardiness=plan.allow_tardiness, tardiness_s=late, total_tardiness_s=weighted,
                       objective_value=score, material_lot_allocations=claims)
            ops = scheduled_flow_operations(self.flow, raw)
        return replace(plan, feasible=True, operations=ops, makespan_s=makespan, makespan_min=ceil(makespan/60),
                       frozen_violations_count=solver.value(sum(self.freeze)),
                       material_lot_allocations=claims, tardiness_s=late, total_tardiness_s=weighted,
                       total_cost=cost, objective_score=score, flow_result=raw, solver_quality=stable_quality(self, solver))


def _infeasible(plan, failures, method):
    return replace(plan, status="INFEASIBLE", infeasibility_explanation=sufficient_conflict(failures, method))


def solve_assembly(cp_model, graph, orders, horizon_min, objective, shift_start, zone, *, horizon_s, as_of,
                   allow_tardiness, max_solve_seconds, feasibility_only, approval_lead_seconds, anchors=None, stability=None, search=None):
    started = monotonic()
    flow = graph.planning.flow
    if objective not in (FLOW_GOALS if flow else ("makespan_energy", "makespan", "energy", "reschedule_stable")):
        raise ValueError(f"Unsupported assembly scheduling objective {objective}")
    ids = tuple(sorted(graph.orders if orders is None else set(orders)))
    if not ids or not set(ids) <= graph.orders.keys() or flow and set(ids) != graph.orders.keys():
        raise ValueError("Invalid order scope for assembly scheduling")
    if missing := missing_assembly_orders(graph, set(ids)):
        raise ValueError(f"Assembly handoff requires the linked orders in the planning scope: {missing}")
    shift, earliest = job_clock(graph, shift_start, zone, as_of)
    horizon = graph.planning.horizon_s or 28800
    horizon = min(horizon, horizon_s or (horizon_min * 60 if horizon_min is not None else horizon))
    plan = CandidatePlan("", graph.plant_namespace, (), graph.version_tokens, objective, feasible=False, order_ids=ids,
                         shift_started_at=graph.planning.shift_started_at, plant_timezone=zone, created_at=graph.synced_at,
                         shift_start=flow.shift_start if flow else shift_start, wall_clock_bound=graph.planning.wall_clock_bound,
                         horizon_s=horizon, as_of=as_of, allow_tardiness=allow_tardiness)
    if failures := binding_failures(graph, ids):
        return _infeasible(plan, failures, "static_assembly_bindings")
    deadline = started + max_solve_seconds
    def solve(current):
        return _bound_plan(cp_model, current, plan, shift, earliest, started, deadline, feasibility_only,
                           approval_lead_seconds, anchors, stability, search)
    if gaps := tuple(binding_gaps(graph, ids)):
        return choose_bindings(cp_model, graph, gaps, plan, solve, started, deadline, feasibility_only)
    return solve(graph)


def _bound_plan(cp_model, graph, plan, shift, earliest, started, deadline, feasibility_only,
                approval_lead_seconds, anchors, stability, search):
    routes = active_routes(graph)
    projected = project_assembly(graph, routes)
    schedule = AssemblySchedule(cp_model.CpModel(), projected, plan, shift, earliest, routes, slot_model(graph))
    schedule.build()
    schedule.freeze = job_freezes(schedule, anchors or {})
    schedule.objectives(approval_lead_seconds)
    solver, status, core = optimize_job(cp_model, schedule, deadline, feasibility_only, stability, search)
    plan = replace(plan, status=status, lexicographic_stages=schedule.ledger,
                   solver_seconds=monotonic()-started, rejected_candidates=schedule.rejected)
    if status == "INFEASIBLE":
        if any(i not in schedule.assumptions for i in core):
            core = ()
        reasons = [schedule.assumptions[i] for i in core] or list(schedule.assumptions.values())
        return _infeasible(plan, reasons, "cp_sat_assumptions" if core else "all_active_constraints")
    return schedule.solution(plan, solver) if status in ("OPTIMAL", "FEASIBLE") else plan
