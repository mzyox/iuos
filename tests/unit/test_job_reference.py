"""Verified candidates projected independently of forward replay."""

from copy import deepcopy
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.app._job_reference import job_claims, job_reference
from iuos.app.what_if_api import verified_replay
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.batch_fixture import batch_cut, report
from tests.fakes.coverage_cases import JOB, cut, materials, stamp
from tests.fakes.discrete_fixture import actual, cycle_cut, intake_cut, setup_cut
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance


def _outside(view):
    oid = view["orders"][1]["order_id"]
    for start, op in ((0, "form"), (60, "finish")):
        view["schedules"].append(dict(allocation_id=op, order_id=oid, operation_id=op,
                                      resource_ids=["machine-"+op], quantity=1,
                                      starts_at=stamp(view, start), ends_at=stamp(view, start+60)))


class JobReferenceTests(TestCase):
    def proof(self, view, second=0, *, subset=False):
        view["as_of"] = view["captured_at"] = stamp(view, second)
        graph = graph_from_cut(view, 78, 10)
        scope = [view["orders"][0]["order_id"]] if subset else None
        plan = plan_schedule(graph, order_ids=scope, as_of=view["as_of"], approval_lead_seconds=0)
        self.assertTrue(plan.feasible, plan.status)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        before = deepcopy(view)
        ref = dict(job_reference(view, plan), binding=cut_binding(view),
                   selected_order_ids=list(plan.order_ids), material_lot_allocations=job_claims(view, plan))
        self.assertEqual(view, before)
        result = verify_no_disturbance(view, ref)
        self.assertTrue(result["passed"], result)
        return ref

    def test_batch_suffix_wait_and_phase_forgery(self):
        for state, when in (("formed", 0), ("running", 17), ("completed", 15)):
            view = batch_cut(suffix=True)
            report(view, state, waiting=state == "running")
            ref = self.proof(view, when)
            self.assertEqual(sum(r["locked"] for r in ref["operations"]), 0 if not when else 2)
            ref["batches"][0]["release_s"] += 1
            self.assertFalse(verify_no_disturbance(view, ref)["passed"])

    def test_group_energy_and_cost_tamper(self):
        for locked in (False, True):
            view = cycle_cut(count=2)
            if locked:
                actual(view, rid="fast-form", resources=["fast-form", "operator"], duration=12)
            ref = self.proof(view, 5 if locked else 0)
            self.assertEqual(ref["total_cost"], sum(r["energy_cost"] for r in ref["operations"]))
            ref["operations"][0]["energy_cost"] += 1
            self.assertFalse(verify_no_disturbance(view, ref)["passed"])

    def test_advance_changeover_and_previous_shift(self):
        view = setup_cut()
        actual(view, index=1, start=-12, end=-4)
        proof = self.proof(view)
        self.assertEqual(proof["total_cost"], 8)
        pending, = [r for r in proof["operations"] if not r["locked"]]
        self.assertEqual((pending["setup_from"], pending["setup_to"], pending["setup_start_s"]), ("blue", "red", 0))
        del pending["setup_start_s"]
        self.assertFalse(verify_no_disturbance(view, proof)["passed"])

    def test_discrete_history_not_reentered(self):
        view = intake_cut()
        actual(view, start=-16, end=-5)
        actual(view, start=-5, end=-1, operation="finish", rid="machine-finish")
        unit = view["units"][0]
        view["buffer_events"] = [dict(order_id=unit["order_id"], operation_id="form", unit_id=unit["unit_id"],
                                      event_id="record", completed_quantity=1, buffer_id="queue",
                                      occurred_at=stamp(view, -5), kind="buffer_enter")]
        proof = self.proof(view)
        self.assertEqual([e["at_s"] for e in proof["buffer_events"]], [15, 15])
        self.assertEqual(sum(r["locked"] for r in proof["operations"]), 2)

    def test_multi_piece_zero_dwell_and_full_same_second_exchange(self):
        for capacity, lag in ((4, 0), (2, 5)):
            view = intake_cut(quantity=2, limit=4)
            zone = view["buffers"][0]
            zone.update(capacity=capacity, min_lag_s=lag)
            zone["lanes"][0]["capacity"] = capacity
            proof = self.proof(view)
            events = proof["buffer_events"]
            self.assertEqual(len(events), 8)
            self.assertEqual(max(e["quantity_after"] for e in events), capacity)
            events[0], events[1] = events[1], events[0]
            self.assertFalse(verify_no_disturbance(view, proof)["passed"])

    def test_legacy_singleton_and_frozen_outside_aps(self):
        for outside in (False, True):
            view = cut(JOB)
            if outside:
                _outside(view)
            ref = self.proof(view, subset=outside)
            self.assertEqual((len(ref["operations"]), len(ref["buffer_events"])), (4, 4))
            self.assertTrue(all(r["unit_id"] for r in ref["operations"]))
            ref["operations"].pop()
            self.assertFalse(verify_no_disturbance(view, ref)["passed"])

    def test_outside_booking_superseded_by_running_or_completed_mes(self):
        for cutoff in (35, 60):
            view = cut(JOB)
            _outside(view)
            actual(view, index=1, start=0, end=60 if cutoff == 60 else None, duration=60)
            ref = self.proof(view, cutoff, subset=True)
            frozen, = [r for r in ref["operations"] if r["locked"]]
            self.assertEqual((frozen["start_s"], frozen["release_s"]), (0, 60))

    def test_strict_wire_claims_preserve_aggregate_and_singleton_identities(self):
        for aggregate in (False, True):
            view = intake_cut(horizon=1000)
            if not aggregate:
                for field in ("intake_limit", "intake_window_s"):
                    del view["buffers"][0][field]
            materials(view, by_order=True)
            view["materials"]["supplies"][0].update(available_at=stamp(view, 0), available_s=0)
            graph = graph_from_cut(view, 78, 10)
            plan = plan_schedule(graph, as_of=view["as_of"], approval_lead_seconds=0)
            result = verified_replay(view, plan, verify_plan(plan, graph), cut_binding(view))
            self.assertTrue(result["passed"], result)
            ref = self.proof(view)
            claim, = ref["material_lot_allocations"]
            instance = "finish" if aggregate else "finish/" + claim["unit_id"]
            self.assertEqual(claim["operation_instance_id"], instance)
            claim["consume_s"] += 1
            self.assertFalse(verify_no_disturbance(view, ref)["passed"])
