"""Offline scenario boundary, source lineage and physical replay prerequisites."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from iuos.app.what_if_api import assess_hardening
from iuos.app._scenarios import hardened_copy, solve_copy
from tests.fakes.slot_fixture import slot_cut
from tests.unit.test_verified_replay import signed
from twin_hub.simulation import cut_binding


def decision(w):
    return dict(selected_by="planner-7", source_binding=cut_binding(w), rule_version="reserve-window.v1",
                resource_id="machine-form", start_s=0, end_s=3, reason="inspection margin")


class ScenarioBoundary(TestCase):
    def test_selected_window_never_becomes_dispatchable(self):
        w = slot_cut()
        w["processes"]["operations"][0]["duration_s"] = 45
        before = deepcopy(w)
        derived, lineage = hardened_copy(w, decision(w))
        plan, cert = solve_copy(derived)
        self.assertTrue(cert.verified, cert.violations)
        self.assertFalse(plan.dispatch_executable)
        self.assertTrue(all(op.start_s >= 3 for op in plan.operations))
        self.assertEqual(w, before)
        self.assertNotEqual(derived["snapshot_id"], w["snapshot_id"])
        self.assertEqual(lineage["source"], cut_binding(w))
        self.assertEqual(lineage["derived"], cut_binding(derived))
        self.assertNotIn("selected_by", derived)

    def test_bypass_requests_rejected(self):
        w = slot_cut()
        for patch_ in (dict(selected_by=""), dict(resource_id="missing"), dict(start_s=True),
                       dict(end_s=0), dict(start_s=-1), dict(max_wait_s=5), dict(source_binding={}),
                       dict(rule_version="arbitrary.v1")):
            with self.subTest(change=patch_), self.assertRaises(ValueError):
                hardened_copy(w, dict(decision(w), **patch_))

    def test_both_arms_require_exact_replay(self):
        w = slot_cut()
        args = signed(w)
        with patch("iuos.app.what_if_api.verify_no_disturbance", return_value={"passed": False}):
            with self.assertRaises(ValueError):
                assess_hardening(w, *args, decision(w), seeds=[1, 2])

    def test_end_to_end_paired_sample_without_operator_write(self):
        w = slot_cut()
        w["processes"]["operations"][0]["duration_s"] = 45
        args = signed(w)
        result = assess_hardening(w, *args, decision(w), seeds=[7, 8, 9], duration_bp=0)
        self.assertEqual(result["status"], "COMPLETE", result)
        self.assertEqual(result["completed_pairs"], 3)
        self.assertFalse(result["dispatch_executable"])
        self.assertEqual(result["lineage"]["source"], cut_binding(w))
        self.assertNotIn("plan", result)

    def test_tight_source_cannot_claim_unverified_margin(self):
        w = slot_cut()
        result = assess_hardening(w, *signed(w), decision(w), seeds=[1])
        self.assertEqual(result["solver_status"], "INFEASIBLE")
        self.assertNotIn("samples", result)
