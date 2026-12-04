"""Self-consistent candidate mutations and tiny whole-batch oracle comparisons."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from math import ceil
from unittest import TestCase

from iuos.domain import canonical_json
from iuos.domain.plan_identity import candidate_id
from iuos.engine.verifier import verify_flow_plan, verify_plan
from tests.fakes.batch_fixture import batch_cut, batch_graph, candidate, report
from tests.helpers.oracle_batch import Batch, optimum
from tests.fakes.coverage_cases import stamp


def changed(plan, **fields):
    altered = replace(plan, **fields)
    return replace(altered, plan_id=candidate_id(altered))


def edit_clock(plan, op, begin, end):
    origin = datetime.fromisoformat(plan.shift_started_at)
    return replace(op, start_s=begin, end_s=end, duration_s=end-begin, start_min=ceil(begin/60),
                   end_min=ceil(end/60), duration_min=ceil((end-begin)/60),
                   starts_at=(origin + timedelta(seconds=begin)).isoformat(),
                   ends_at=(origin + timedelta(seconds=end)).isoformat())


def move(plan, index, delta, cutoff=0):
    """Move an entire batch, every member, each timestamp and every reported total."""
    raw = json.loads(canonical_json(plan.flow_result))
    batch = raw["batches"][index]
    for key in ("load_start_s", "load_end_s", "start_s", "end_s", "unload_start_s", "release_s"):
        batch[key] += delta
    ops = [edit_clock(plan, op, op.start_s+delta, op.end_s+delta) if op.batch_id == batch["batch_id"] else op
           for op in plan.operations]
    span = max(0, max([r["release_s"] for r in raw["batches"]] + [op.end_s for op in ops])-cutoff)
    return changed(plan, operations=ops, flow_result=raw, objective_score=span, makespan_s=span, makespan_min=ceil(span/60))


class BatchVerification(TestCase):
    def solve(self, view, second=0):
        plan = candidate(view, second)
        graph = batch_graph(view)
        self.assertTrue(plan.feasible, plan.status)
        self.assertFalse(plan.dispatch_executable)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        return plan, graph

    def reject(self, graph, plan, reason=None):
        cert = verify_plan(plan, graph)
        self.assertFalse(cert.verified)
        self.assertTrue(cert.violations)
        if reason:
            self.assertIn(reason, [v["invariant"] for v in cert.violations], cert.violations)

    def test_exhaustive_single_and_competing_handlers(self):
        for count in (1, 2):
            view = batch_cut(groups=count, horizon=24)
            plan, graph = self.solve(view)
            jobs = [Batch(f"oven{i}", 2) for i in range(count)]
            self.assertEqual(plan.makespan_s, optimum(jobs, 24))
            if count == 2:
                rows = plan.flow_result["batches"]
                self.reject(graph, move(plan, 1, rows[0]["load_start_s"]-rows[1]["load_start_s"]), "non_overlap")

    def test_membership_and_common_clock_cannot_be_rewritten(self):
        plan, graph = self.solve(batch_cut())
        for field, value in (("recipe_family", "other"), ("stock_uom", "other"), ("segment_id", "new"),
                             ("resource_id", "handler"), ("handling_resource_id", "machine-form"),
                             ("load_start_s", False), ("release_s", 14), ("end_s", 12)):
            with self.subTest(field=field):
                raw = json.loads(canonical_json(plan.flow_result))
                raw["batches"][0][field] = value
                self.reject(graph, changed(plan, flow_result=raw))
        ids = plan.flow_result["batches"][0]["member_instance_ids"]
        for members in (ids[:1], (*ids, "late"), (ids[0], ids[0])):
            raw = json.loads(canonical_json(plan.flow_result))
            raw["batches"][0]["member_instance_ids"] = members
            self.reject(graph, changed(plan, flow_result=raw))
        op, other = plan.operations
        for bad in (replace(op, batch_id="other"), replace(op, route_version="new"), replace(op, quantity=2),
                    replace(op, visit_index=2), edit_clock(plan, op, op.start_s-1, op.end_s-1)):
            self.reject(graph, changed(plan, operations=(bad, other)))

    def test_no_flow_or_dispatch_downgrade(self):
        plan, graph = self.solve(batch_cut())
        self.assertFalse(verify_flow_plan(plan, {}, graph, plan.flow_result)[0].verified)
        for change in (dict(flow_result={}), dict(dispatch_executable=True), dict(constraint_coverage_version="k0.v1"),
                       dict(order_ids=()), dict(objective="energy"), dict(allow_tardiness=True)):
            self.reject(graph, changed(plan, **change))

    def test_wait_clock_includes_delayed_unload(self):
        for maximum in (6, 9):
            view = batch_cut(horizon=30, suffix=True, size=1)
            cycle = view["topology"]["batches"][0]["cycle"]
            cycle.update(load_windows_s=[[0, 3]], unload_windows_s=[[19, 23]])
            view["processes"]["operations"][1]["parameters"]["max_wait_s"] = maximum
            best = optimum([Batch("oven", 1, loading=((0, 3),), unloading=((19, 23),))], 30,
                           suffix=4, maximum=maximum)
            if best is None:
                self.assertFalse(candidate(view).feasible)
            else:
                plan, graph = self.solve(view)
                self.assertEqual(plan.makespan_s, best)
                ops = [op if op.batch_id else edit_clock(plan, op, 20, 24) for op in plan.operations]
                self.reject(graph, changed(plan, operations=ops), "precedence")

    def test_final_deadline_uses_release_not_processing_end(self):
        view = batch_cut(horizon=30)
        view["orders"][0].update(due_s=15, due_at=stamp(view, 15))
        plan, graph = self.solve(view)
        self.reject(graph, move(plan, 0, 1), "deadline")

    def test_immutable_phase_prefix(self):
        for state, second in (("loading", 1), ("running", 7), ("unloading", 14), ("completed", 15)):
            with self.subTest(state=state):
                view = batch_cut(horizon=30)
                report(view, state)
                plan, graph = self.solve(view, second)
                self.reject(graph, move(plan, 0, 1, second), "execution_progress")

    def test_both_shared_handling_windows_and_entire_machine_residency_are_enforced(self):
        for rid, machine, window in (("handler", "handler", (0, 2)), ("machine-form", "oven", (12, 16))):
            view = batch_cut(horizon=35)
            resource = next(r for r in view["resources"] if r["resource_id"] == rid)
            resource["unavailable_windows"] = [[stamp(view, t) for t in window]]
            plan, graph = self.solve(view)
            best = optimum([Batch("oven", 2)], 35, outages=[(machine, *window)])
            self.assertEqual(plan.makespan_s, best)
            self.reject(graph, move(plan, 0, -plan.flow_result["batches"][0]["load_start_s"]), "unavailable_windows")

    def test_loading_and_unloading_must_fit_inside_one_declared_window(self):
        view = batch_cut(horizon=30)
        cycle = view["topology"]["batches"][0]["cycle"]
        cycle.update(load_windows_s=[[2, 5]], unload_windows_s=[[18, 20]])
        plan, graph = self.solve(view)
        self.assertEqual(plan.makespan_s, 20)
        self.reject(graph, move(plan, 0, -1), "batch_window")
        self.reject(graph, move(plan, 0, 1), "batch_window")

    def test_cross_shift_running_and_waiting_are_distinct(self):
        for waiting, start in ((False, -4), (True, -16)):
            view = batch_cut(horizon=24)
            report(view, "running", start=start, waiting=waiting)
            plan, graph = self.solve(view)
            row, = plan.flow_result["batches"]
            self.assertEqual((row["load_start_s"], row["end_s"]), (start, start+13))
            self.assertEqual(row["release_s"], max(0, start+13)+2)
            self.reject(graph, move(plan, 0, 1), "execution_progress")

    def test_caps_on_downstream_occupancy_and_wait(self):
        view = batch_cut(horizon=35, suffix=True)
        view["processes"]["operations"][1].update(min_lag_s=3, parameters=dict(max_wait_s=9))
        plan, graph = self.solve(view)
        self.assertEqual(plan.makespan_s, optimum([Batch("oven", 2)], 35, suffix=4, lag=3, maximum=9))
        suffix = sorted((op for op in plan.operations if not op.batch_id), key=lambda op: op.start_s)
        first, second = suffix
        for start, reason in ((first.start_s, "non_overlap"), (23, "max_wait")):
            ops = [edit_clock(plan, op, start, start+4) if op == second else op for op in plan.operations]
            self.reject(graph, changed(plan, operations=ops), reason)

    def test_waiting_to_unload_blocks_the_whole_machine(self):
        from tests.fakes.batch_fixture import membership
        view = batch_cut(groups=2, horizon=42)
        left, right = view["topology"]["batches"]
        right["resource_id"] = left["resource_id"]
        right["cycle"]["membership_sha256"] = membership(right)
        report(view, "running", waiting=True)
        left["cycle"]["unload_windows_s"] = [[20, 22]]
        plan, graph = self.solve(view, 14)
        index = next(i for i, row in enumerate(plan.flow_result["batches"]) if row["batch_id"] == right["batch_id"])
        start = plan.flow_result["batches"][index]["load_start_s"]
        self.assertEqual(start, 22)
        self.reject(graph, move(plan, index, 14-start, 14), "non_overlap")

    def test_calendar_on_suffix_and_quota_cannot_be_evaded(self):
        view = batch_cut(horizon=38, suffix=True)
        suffix = view["resources"][-1]
        suffix["unavailable_windows"] = [[stamp(view, 15), stamp(view, 18)]]
        suffix["shift_quota"] = 2
        plan, graph = self.solve(view)
        self.assertEqual(plan.makespan_s, optimum([Batch("oven", 2)], 38, suffix=4, outages=[("suffix", 15, 18)]))
        first = next(op for op in plan.operations if not op.batch_id)
        ops = [edit_clock(plan, op, 15, 19) if op == first else op for op in plan.operations]
        self.reject(graph, changed(plan, operations=ops), "unavailable_windows")
        for rid in ("machine-form", "machine-finish"):
            resources = dict(graph.resources)
            resources[rid] = replace(resources[rid], shift_quota=1)
            self.reject(replace(graph, resources=resources), plan, "shift_quota")

    def test_physical_clocks_and_certificate_scope_are_bound(self):
        view = batch_cut()
        plan, graph = self.solve(view, 2)
        self.reject(graph, changed(plan, shift_start="00:00"))
        self.reject(graph, changed(plan, as_of=stamp(view, 1)))
        self.reject(graph, changed(plan, makespan_s=14, objective_score=14), "makespan")
        self.assertFalse(verify_plan(plan, graph, include_plc_codegen=True).verified)
        self.reject(graph, replace(plan, plan_id="stale-id"))

    def test_historical_record_survives_later_stop_but_future_use_does_not(self):
        from iuos.domain import OperationalState
        view = batch_cut()
        report(view, "completed")
        historic, graph = self.solve(view, 15)
        pending, base = self.solve(batch_cut())
        for rid in ("handler", "machine-form"):
            for candidate_plan, source, expected in ((historic, graph, True), (pending, base, False)):
                resources = dict(source.resources)
                resources[rid] = replace(resources[rid], state=OperationalState.STOPPED)
                self.assertEqual(verify_plan(candidate_plan, replace(source, resources=resources)).verified, expected)
