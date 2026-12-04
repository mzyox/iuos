"""Unit-specific discrete work, immutable histories, and held physical capacity."""
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_records import executions as read_executions, outgoing, allocations as read_schedules
from iuos.engine import plan_schedule, verify_plan
from iuos.engine.saga import _change_records
from tests.fakes.coverage_cases import JOB, cut, parallel, stamp
from tests.fakes.k0_snapshots import translate


def isolated(status="hold", kind="station", *, normal=1, limit=2):
    raw = cut(JOB, 1)
    unit = raw["units"][0]
    extra = dict(deepcopy(unit), unit_id="quarantined", status=status)
    raw["units"].append(extra)
    for i in range(1, normal):
        raw["units"].append(dict(deepcopy(unit), unit_id=f"active-{i}"))
    raw["orders"][0]["quantity"] = normal
    zone = raw["buffers"][0]
    zone.update(capacity=limit, kind="random_access", resequence_policy={"allow_resequence": True, "max_swap_window": 100})
    lane = zone["lanes"][0]
    lane["capacity"] = limit
    if kind == "buffer":
        zone.update(occupants=["quarantined"], opening_occupants=["quarantined"], occupancy=1, initial_occupancy=1)
        lane["units"] = [dict(unit_id="quarantined", position_index=0, entered_at=stamp(raw, 0))]
    if kind:
        extra["current_position"] = dict(kind=kind, ref_id="machine-form" if kind=="station" else zone["buffer_id"],
                                         lane_id=lane["lane_id"] if kind=="buffer" else None,
                                         position_index=0 if kind=="buffer" else None)
    return raw


class DiscreteIsolationTests(TestCase):
    def test_held_station_consumes_one_concurrent_slot_for_the_whole_shift(self):
        raw = isolated()
        p = plan_schedule(translate(raw))
        self.assertEqual(p.status, "INFEASIBLE")
        self.assertIn("quarantined", str(p.infeasibility_explanation["conflict_set"]))
        parallel(raw)
        g = translate(raw)
        p = plan_schedule(g)
        self.assertTrue(p.feasible, p.infeasibility_explanation)
        self.assertTrue(verify_plan(p, g).verified)
        work = next(op for op in p.operations if op.operation_id == "form")
        self.assertEqual(work.resource_ids, ("parallel-form",))
        wrong = replace(work, resource_ids=("machine-form",))
        forged = replace(p, operations=tuple(wrong if op==work else op for op in p.operations))
        self.assertFalse(verify_plan(forged, g).verified)

    def test_permanent_full_buffer_refuses_even_a_zero_dwell_transfer(self):
        graph = translate(isolated(kind="buffer", limit=1))
        p = plan_schedule(graph)
        self.assertEqual(p.status, "INFEASIBLE")
        self.assertIn("quarantined", str(p.infeasibility_explanation["conflict_set"]))

    def test_replacement_jobs_have_unit_identity_and_dispatch_single_unit_quantities(self):
        raw = isolated("scrapped", None, normal=2)
        g = translate(raw)
        p = plan_schedule(g)
        self.assertTrue(p.feasible)
        self.assertTrue(verify_plan(p, g).verified)
        self.assertEqual(len(p.operations), 4)
        self.assertEqual({op.unit_id for op in p.operations}, {"active-1", raw["units"][0]["unit_id"]})
        self.assertTrue(all(op.quantity == 1 for op in p.operations))
        allocations, records = _change_records(p, g)
        self.assertEqual({r.unit_id for r in records}, {op.unit_id for op in p.operations})
        self.assertTrue(all(a.quantity == 1 for a in allocations))
        wire = dict(raw, schedules=outgoing(allocations, raw, "schedule"), executions=outgoing(records, raw, "execution"))
        expected = {op.operation_instance_id for op in p.operations}
        self.assertEqual({r.operation_instance_id for r in read_schedules(wire).values()}, expected)
        self.assertEqual({r.operation_instance_id for r in read_executions(wire).values()}, expected)
        forged = replace(p, operations=tuple(op for op in p.operations if op.unit_id != "active-1"))
        self.assertFalse(verify_plan(forged, g).verified)

    def test_scrapped_history_remains_frozen_while_replacement_runs_both_visits(self):
        raw = isolated("scrapped", None)
        order = raw["orders"][0]["order_id"]
        raw["executions"] = [dict(execution_id="historic", unit_id="quarantined", order_id=order, operation_id="form",
                                  completed_quantity=1, state="completed", resource_id="machine-form",
                                  actual_starts_at=stamp(raw, -70), actual_ends_at=stamp(raw, -10))]
        original = translate(raw)
        p = plan_schedule(original, objective="makespan")
        self.assertTrue(p.feasible, p.rejected_candidates)
        self.assertTrue(verify_plan(p, original).verified, verify_plan(p, original).violations)
        history, = (op for op in p.operations if op.unit_id == "quarantined")
        self.assertEqual((history.operation_id, history.start_s, history.end_s), ("form", -70, -10))
        active = [op for op in p.operations if op.unit_id == raw["units"][0]["unit_id"]]
        self.assertEqual({op.operation_id for op in active}, {"form", "finish"})
        _, mes = _change_records(p, original)
        self.assertIn(original.executions["historic"], mes)

    def test_sole_held_order_can_defer_its_work_while_other_orders_produce(self):
        raw = isolated("hold", None)
        q = raw["units"].pop()
        q["order_id"] = "separate"
        raw["orders"].append(dict(raw["orders"][0], order_id=q["order_id"]))
        raw["units"].append(q)
        g = translate(raw)
        p = plan_schedule(g, objective="makespan", allow_tardiness=True)
        self.assertTrue(p.feasible, p.rejected_candidates)
        self.assertEqual({op.order_id for op in p.operations}, {raw["orders"][0]["order_id"]})
        self.assertTrue(verify_plan(p, g).verified, verify_plan(p, g).violations)
    def test_extra_started_normal_unit_keeps_its_mes_fact_without_overproducing(self):
        raw = isolated("scrapped", None, normal=2)
        raw["orders"][0]["quantity"] = 1
        rows = []
        for i, uid in enumerate(("active-1", raw["units"][0]["unit_id"])):
            rows.append(dict(execution_id="fact-" + uid, operation_id="form", operation_instance_id=f"form/{uid}",
                             order_id=raw["orders"][0]["order_id"], unit_id=uid, state="completed",
                             completed_quantity=1, resource_id="machine-form",
                             actual_starts_at=stamp(raw, -180 + i*60), actual_ends_at=stamp(raw, -120 + i*60)))
        raw["executions"] = rows
        graph = translate(raw)
        plan = plan_schedule(graph, objective="makespan")
        self.assertTrue(plan.feasible, plan.rejected_candidates)
        self.assertTrue(verify_plan(plan, graph).verified, verify_plan(plan, graph).violations)
        self.assertEqual(len([op for op in plan.operations if op.operation_id == "finish"]), 1)
        _, mes = _change_records(plan, graph)
        self.assertTrue(all(row in mes for row in graph.executions.values()))
    def test_replacement_selection_uses_frozen_wait_clocks(self):
        raw = isolated("scrapped", None, normal=2)
        order = raw["orders"][0]
        order["quantity"] = 1
        raw["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 1
        for uid, end in ((raw["units"][0]["unit_id"], -70), ("active-1", -1)):
            raw["executions"].append(dict(execution_id="fact-" + uid, operation_id="form",
                                          operation_instance_id="form/" + uid, order_id=order["order_id"], unit_id=uid,
                                          state="completed", completed_quantity=1, resource_id="machine-form",
                                          actual_starts_at=stamp(raw, end-60), actual_ends_at=stamp(raw, end)))
        graph = translate(raw)
        p = plan_schedule(graph, objective="makespan", approval_lead_seconds=0)
        self.assertTrue(p.feasible, p.infeasibility_explanation)
        self.assertTrue(verify_plan(p, graph).verified, verify_plan(p, graph).violations)
        finish, = (op for op in p.operations if op.operation_id == "finish")
        self.assertEqual((finish.unit_id, finish.start_s), ("active-1", 0))
    def test_native_mes_unit_cannot_be_borrowed_from_another_order(self):
        from iuos.domain import ExecutionRecord
        from iuos.engine import CoverageError

        raw = isolated("scrapped", None)
        main = raw["orders"][0]["order_id"]
        other = "other-order"
        raw["orders"].append(dict(raw["orders"][0], order_id=other))
        raw["units"].append(dict(deepcopy(raw["units"][0]), order_id=other, unit_id="other-unit"))
        graph = translate(raw)
        clean = plan_schedule(graph)
        for order_id, uid in ((main, "other-unit"), (other, "quarantined"), (main, "unknown-unit")):
            with self.subTest(order=order_id, uid=uid):
                rec = ExecutionRecord("wrong-owner", order_id, "form", "completed", 1, "machine-form", unit_id=uid,
                                      actual_starts_at=stamp(raw, -90), actual_ends_at=stamp(raw, -30))
                broken = replace(graph, executions={rec.execution_id: rec})
                with self.assertRaises(CoverageError) as exc:
                    plan_schedule(broken)
                self.assertIn("ambiguous_operation_instance", exc.exception.unsupported)
                self.assertFalse(verify_plan(clean, broken).verified)
