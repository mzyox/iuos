"""Exact search or bounded decomposition with a full joint solve before publication."""

from time import perf_counter

from ._batch_solver import _Batches
from ._hybrid_windows import propose


_INCUMBENT = ("OPTIMAL", "FEASIBLE")


class _Upstream(_Batches):
    """Closed-batch subproblem with necessary release and waiting-time boundaries."""

    def _route(self, unit):
        order = self.graph.orders[unit["order_id"]]
        source, target, *_ = self.graph.processes[order.process_key].operations
        edge = self.edges[source.operation_instance_id]
        phase = self.phases[self.members[source.operation_instance_id].batch_id]
        self.model.add(phase["release_s"] + edge.transfer_s <= edge.available_s)
        if "max_wait_s" in target.parameters:
            arrival = edge.available_s + self.graph.buffers[0]["min_lag_s"]
            self.model.add(phase["end_s"] + target.parameters["max_wait_s"] >= arrival)
        return phase["release_s"]


class HybridSearch:
    def __init__(self, cp, schedule, search, mode):
        self.cp, self.schedule, self.search, self.mode = cp, schedule, search, mode
        self.solves, self.attempts, self.phase_fix, self.slot_fix, self.start_fix = [], [], [], [], []
        self.hints = 0
        self.upper_size = {}

    def _solve(self, model, share, *, first=False):
        remaining = self.deadline - perf_counter()
        if remaining <= 0:
            return None, "UNKNOWN"
        solver = self.cp.CpSolver()
        solver.parameters.max_time_in_seconds = share * remaining
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = self.search.random_seed
        solver.parameters.stop_after_first_solution = first
        status = solver.status_name(solver.solve(model))
        self.solves.append(solver.wall_time)
        return solver, status

    def _phases(self):
        joint = self.schedule
        upper = _Upstream(self.cp.CpModel(), joint.graph, joint.as_of, joint.limit)
        upper.edges = {h.source_instance_id: h for h in joint.handoffs}
        upper.build()
        solver, status = self._solve(upper.model, .25, first=True)
        self.upper_size = dict(variables=len(upper.model.proto.variables),
                               constraints=len(upper.model.proto.constraints), status=status)
        if status in _INCUMBENT:
            for batch_id, values in upper.phases.items():
                for name, var in values.items():
                    self.phase_fix.append((joint.phases[batch_id][name], solver.value(var)))

    def _proposal(self):
        joint = self.schedule
        if self.mode == "decomposed":
            self._phases()
        if self.search.use_warm_start or self.mode == "decomposed":
            clocks = {var.index: value for var, value in self.phase_fix}
            for start, at, choices, sid in propose(joint, clocks):
                self.start_fix.append((start, at))
                self.slot_fix.append((choices[sid], 1))
        if self.search.use_warm_start:
            for var, value in (*self.phase_fix, *self.slot_fix, *self.start_fix):
                joint.model.add_hint(var, value)
                self.hints += 1

    def _repair(self):
        # First try the full proposal. A conflict frees the boundary clocks, then all choices.
        joint = self.schedule.model
        steps = (("proposal", self.phase_fix + self.slot_fix + self.start_fix, .4),
                 ("retime", self.slot_fix, .5), ("unrestricted", (), 1))
        previous = None
        for kind, fixes, share in steps:
            if kind != "unrestricted" and (not fixes or len(fixes) == previous):
                continue
            if perf_counter() >= self.deadline:
                break
            model = joint.clone() if fixes else joint
            previous = len(fixes)
            for var, value in fixes:
                model.add(var == value)
            solver, status = self._solve(model, share, first=True)
            self.attempts.append(dict(phase=kind, fixed=len(fixes), local_status=status))
            if status in _INCUMBENT:
                return solver, "FEASIBLE"
            if status == "MODEL_INVALID":
                return solver, status
        return None, "UNKNOWN"

    def run(self, seconds, elapsed):
        started = perf_counter()
        self.deadline = started + seconds
        self._proposal()
        if self.mode == "exact":
            solver, status = self._solve(self.schedule.model, 1)
            self.attempts.append(dict(phase="unrestricted", fixed=0, local_status=status))
        else:
            solver, status = self._repair()
        runtime = sum(self.solves)
        built = elapsed + max(0, perf_counter() - started - runtime)
        metrics = self._metrics(solver, status, built, runtime)
        return solver, status, runtime, metrics

    def _metrics(self, solver, status, built, runtime):
        proto = self.schedule.model.proto
        has_bound = self.mode == "exact" and status in _INCUMBENT
        bound = solver.best_objective_bound if has_bound else None
        value = solver.objective_value if has_bound else None
        gap = 100 * abs(value - bound) / max(1, abs(value)) if has_bound else None
        data = dict(mode=self.mode, variables=len(proto.variables), constraints=len(proto.constraints), arcs=0,
                    assignment_literals=sum(map(len, self.schedule.choices.values())), model_seconds=built,
                    solve_seconds=runtime, has_global_bound=has_bound, best_bound=bound, gap_pct=gap,
                    iterations=len(self.attempts), attempts=self.attempts, upper_model=self.upper_size,
                    hint_count=self.hints, pruned_assignments=self.schedule.pruned)
        return dict(model_build_ms=1000*built, solve_ms=1000*runtime, cp_solve_calls=len(self.solves), hybrid=data)
