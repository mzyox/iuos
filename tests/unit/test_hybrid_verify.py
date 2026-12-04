"""Hybrid CP witnesses independently checked under readdressed mutations."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from math import ceil
from unittest import TestCase

from iuos.domain import canonical_json
from iuos.domain.plan_identity import candidate_id
from iuos.engine.verifier import verify_flow_plan, verify_plan
from tests.fakes.hybrid_fixture import hybrid_candidate, hybrid_cut, hybrid_graph
from tests.fakes.batch_fixture import report
from tests.fakes.coverage_cases import stamp


def changed(plan, **fields):
    altered = replace(plan, **fields)
    return replace(altered, plan_id=candidate_id(altered))


def shift(op, seconds):
    a, b = op.start_s + seconds, op.end_s + seconds
    start, end = (datetime.fromisoformat(t) + timedelta(seconds=seconds) for t in (op.starts_at, op.ends_at))
    return replace(op, start_s=a, end_s=b, starts_at=start.isoformat(), ends_at=end.isoformat(),
                   start_min=ceil(a/60), end_min=ceil(b/60))


def retime(plan, times, cutoff=0):
    ops = [shift(op, times.get(op.operation_instance_id, op.start_s)-op.start_s) for op in plan.operations]
    raw = json.loads(canonical_json(plan.flow_result))
    for row in raw["handoffs"]:
        row["withdrawn_s"] = times.get(row["target_instance_id"], row["withdrawn_s"])
    span = max(0, max(op.end_s for op in ops)-cutoff)
    return changed(plan, operations=ops, flow_result=raw, objective_score=span, makespan_s=span, makespan_min=ceil(span/60))


class HybridVerification(TestCase):
    def solve(self, wire, now=0):
        plan = hybrid_candidate(wire, now)
        graph = hybrid_graph(wire)
        self.assertTrue(plan.feasible, plan.status)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        return plan, graph

    def reject(self, plan, graph, invariant=None):
        cert = verify_plan(plan, graph)
        self.assertFalse(cert.verified)
        self.assertTrue(cert.violations)
        if invariant:
            self.assertIn(invariant, [v["invariant"] for v in cert.violations], cert.violations)

    def test_cross_segment_and_physical_slot_are_mandatory(self):
        plan, graph = self.solve(hybrid_cut())
        self.assertFalse(verify_flow_plan(plan, None, graph, plan.flow_result)[0].verified)
        self.assertFalse(verify_plan(plan, graph, include_plc_codegen=True).verified)
        self.reject(changed(plan, dispatch_executable=True), graph)
        self.reject(changed(plan, disabled_resources=("machine-finish",)), graph, "plan_scope")
        self.reject(changed(plan, constraint_coverage_version="k3.batch.v1"), graph)
        left, right = [op for op in plan.operations if op.slot_id]
        for fields in (dict(slot_id=right.slot_id), dict(segment_id="prep"), dict(slot_id="missing"),
                       dict(route_version="other"), dict(batch_id="intruder")):
            ops = [replace(op, **fields) if op == left else op for op in plan.operations]
            self.reject(changed(plan, operations=ops), graph)

    def test_manifest_identity_and_quantity_cannot_be_readdressed(self):
        plan, graph = self.solve(hybrid_cut())
        for field, value in (("lot_id", "lot-1"), ("quantity", True), ("material_id", "new"),
                             ("input_quantity", 0), ("output_quantity", 2), ("stock_uom", "kg"),
                             ("source_instance_id", "bogus"), ("target_instance_id", "other"),
                             ("withdrawn_s", 0), ("available_s", 12), ("transfer_s", 0)):
            raw = json.loads(canonical_json(plan.flow_result))
            raw["handoffs"][0][field] = value
            with self.subTest(field=field):
                self.reject(changed(plan, flow_result=raw), graph, "material_handoff")
        for transform in (lambda x: x[::-1], lambda x: x[:-1], lambda x: [*x, x[0]]):
            raw = json.loads(canonical_json(plan.flow_result))
            raw["handoffs"] = transform(raw["handoffs"])
            self.reject(changed(plan, flow_result=raw), graph)

    def test_local_feasibility_does_not_establish_fifo_or_stock(self):
        plan, graph = self.solve(hybrid_cut(capacity=1))
        first, second = [r["target_instance_id"] for r in plan.flow_result["handoffs"]]
        self.reject(retime(plan, {first: 19, second: 19}), graph, "finite_buffer")
        self.reject(retime(plan, {first: 19}), graph, "fifo")
        self.reject(retime(plan, {first: 17}), graph, "handoff_timing")

    def test_slot_and_parent_windows_are_independent(self):
        for parent in (False, True):
            wire = hybrid_cut()
            obj = wire["resources"][-1] if parent else wire["topology"]["slots"][0]
            obj["unavailable_windows"] = [[stamp(wire, 18), stamp(wire, 20)]]
            plan, graph = self.solve(wire)
            tail = [op for op in plan.operations if op.slot_id]
            hit = next(op for op in tail if parent or op.slot_id == obj["slot_id"])
            fake = retime(plan, {hit.operation_instance_id: 18})
            self.reject(fake, graph, "unavailable_windows" if parent else "slot_availability")

    def test_dwell_deadline_and_maximum_wait(self):
        wire = hybrid_cut()
        wire["buffers"][0]["min_lag_s"] = 2
        wire["orders"][1].update(due_s=24, due_at=stamp(wire, 24))
        wire["processes"]["operations"][1]["parameters"]["max_wait_s"] = 7
        report(wire, "completed")
        plan, graph = self.solve(wire, 15)
        first, last = [h["target_instance_id"] for h in plan.flow_result["handoffs"]]
        self.reject(retime(plan, {first: 19}, 15), graph, "handoff_timing")
        late = retime(plan, {last: 21}, 15)
        self.reject(late, graph, "deadline")
        self.reject(late, graph, "max_wait")

    def test_locked_batch_unload_and_transfer_use_release(self):
        wire = hybrid_cut(available=23)
        report(wire, "running", waiting=True)
        plan, graph = self.solve(wire, 16)
        for unload, invariant in ((15, "execution_progress"), (20, "handoff_timing")):
            raw = json.loads(canonical_json(plan.flow_result))
            raw["batches"][0].update(unload_start_s=unload, release_s=unload+2)
            self.reject(changed(plan, flow_result=raw), graph, invariant)

    def test_handler_is_shared_by_both_segments_upstream_batches(self):
        plan, graph = self.solve(hybrid_cut(groups=2, interval=3, capacity=4))
        raw = json.loads(canonical_json(plan.flow_result))
        a, b = raw["batches"]
        delta = a["load_start_s"] - b["load_start_s"]
        for key in ("load_start_s", "load_end_s", "start_s", "end_s"):
            b[key] += delta
        ops = [shift(op, delta) if op.batch_id == b["batch_id"] else op for op in plan.operations]
        self.reject(changed(plan, operations=ops, flow_result=raw), graph, "non_overlap")

    def compare(self, wire, now=0):
        from tests.helpers.oracle_hybrid import optimum

        wire["as_of"] = wire["captured_at"] = stamp(wire, now)
        answer = optimum(wire)
        plan = hybrid_candidate(wire, now)
        self.assertEqual(plan.status, "INFEASIBLE" if answer is None else "OPTIMAL")
        self.assertEqual(plan.feasible, answer is not None)
        if answer is not None:
            self.assertEqual((plan.objective_score, plan.makespan_s), (answer, answer))
            cert = verify_plan(plan, hybrid_graph(wire))
            self.assertTrue(cert.verified, cert.violations)

    def test_raw_oracle_compares_partition_slot_flow_and_second_choices(self):
        for groups, size, slots, cap, step in ((1, 2, 2, 1, 0), (1, 3, 2, 1, 0), (1, 3, 1, 1, 0),
                                              (1, 4, 2, 1, 0), (2, 2, 2, 4, 0), (2, 2, 2, 4, 2),
                                              (2, 2, 1, 2, 5)):
            with self.subTest(groups=groups, size=size, slots=slots, capacity=cap, interval=step):
                self.compare(hybrid_cut(groups, size, horizon=28, capacity=cap, slots=slots, interval=step))
        for arrival in (16, 17):
            self.compare(hybrid_cut(horizon=24, available=arrival))

    def test_raw_oracle_with_locks_windows_quotas_and_due(self):
        for state, when in (("loading", 2), ("running", 7), ("unloading", 14), ("completed", 15)):
            wire = hybrid_cut(horizon=28)
            report(wire, state)
            self.compare(wire, when)
        for key in ("slot", "parent", "handler", "deadline", "quota", "wait", "dwell"):
            wire = hybrid_cut(horizon=27)
            if key in ("slot", "parent", "handler"):
                resources = wire["resources"]
                obj = dict(slot=wire["topology"]["slots"][0], parent=resources[-1], handler=resources[1])[key]
                a, b = (0, 3) if key == "handler" else (18, 20)
                obj["unavailable_windows"] = [[stamp(wire, a), stamp(wire, b)]]
            elif key == "deadline":
                wire["orders"][0].update(due_s=21, due_at=stamp(wire, 21))
            elif key == "quota":
                wire["resources"][-1]["shift_quota"] = 1
            elif key == "wait":
                wire["processes"]["operations"][1]["parameters"]["max_wait_s"] = 3
            else:
                wire["buffers"][0]["min_lag_s"] = 2
            with self.subTest(key=key):
                self.compare(wire)
