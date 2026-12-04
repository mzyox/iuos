"""K4.3 acceptance must cross the actual independent verifier and forward engine."""
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.app.what_if_api import verified_replay
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.batch_fixture import batch_cut, report
from tests.fakes.coverage_cases import stamp
from tests.fakes.discrete_fixture import cycle_cut, intake_cut, setup_cut
from tests.fakes.slot_fixture import slot_cut
from twin_hub.simulation import cut_binding


def signed(wire):
    graph = graph_from_cut(wire, 78, 10)
    plan = plan_schedule(graph, as_of=wire["as_of"])
    cert = verify_plan(plan, graph)
    assert cert.verified, cert.violations
    return plan, cert, cut_binding(wire)


class ReplayGate(TestCase):
    def test_certified_physical_inputs(self):
        for factory in (batch_cut, cycle_cut, setup_cut, intake_cut, slot_cut):
            with self.subTest(factory=factory.__name__):
                wire = factory()
                plan, cert, binding = signed(wire)
                before = deepcopy(wire)
                result = verified_replay(wire, plan, cert, binding)
                self.assertTrue(result["passed"], result)
                self.assertEqual(result["source_binding"], binding)
                self.assertEqual(result["cert_id"], cert.cert_id)
                self.assertEqual(result["visits"], len(plan.operations))
                self.assertEqual(before, wire)

    def test_running_process_and_delayed_unload(self):
        wire = batch_cut(suffix=True)
        report(wire, "running")
        wire["captured_at"] = wire["as_of"] = stamp(wire, 6)
        wire["topology"]["batches"][0]["cycle"]["unload_windows_s"] = [[18, 45]]
        result = verified_replay(wire, *signed(wire))
        self.assertTrue(result["passed"], result)

    def test_changed_cut_or_evidence_never_reaches_forward_simulation(self):
        wire = batch_cut()
        plan, cert, binding = signed(wire)
        with patch("iuos.app.what_if_api.verify_no_disturbance") as forward:
            for key, value in (("snapshot_id", "new"), ("revisions", {}), ("as_of", stamp(wire, 4)),
                               ("captured_at", stamp(wire, 2)), ("plant_namespace", "other")):
                changed = dict(wire, **{key: value})
                self.assertFalse(verified_replay(changed, plan, cert, binding)["passed"])
            for field, value in (("cert_id", "other"), ("verified", False), ("change_digest", "different"),
                                 ("plan_digest", "bad"), ("snapshot_id", "foreign"), ("checked_invariants", ())):
                altered = replace(cert, **{field: value})
                self.assertFalse(verified_replay(wire, plan, altered, binding)["passed"])
            corrupt = replace(plan, operations=plan.operations[1:])
            self.assertFalse(verified_replay(wire, corrupt, cert, binding)["passed"])
            forward.assert_not_called()

    def test_alternate_cut_cannot_reuse_the_candidate(self):
        wire = batch_cut()
        plan, cert, _ = signed(wire)
        wire["revisions"] = {key: str(value)+"2" for key, value in wire["revisions"].items()}
        self.assertFalse(verified_replay(wire, plan, cert, cut_binding(wire))["passed"])

    def test_unattributed_trace_difference_blocks_acceptance(self):
        wire = batch_cut()
        args = signed(wire)
        failure = dict(passed=False, category="trace_mismatch", difference={"field": "release_s"})
        with patch("iuos.app.what_if_api.verify_no_disturbance", return_value=failure):
            result = verified_replay(wire, *args)
        self.assertFalse(result["passed"])
        self.assertEqual(result["difference"], failure["difference"])
