"""Business instance whitelist and bounded evidence for repair alternatives."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.app import _prescriptions as repairs
from iuos.app._scenarios import solve_copy
from iuos.app.what_if_api import cut_binding
from iuos.domain import canonical_json
from tests.helpers.oracle_prescription import top
from tests.fakes.batch_fixture import batch_cut
from tests.fakes.coverage_cases import FLOW, cut, materials, stamp
from tests.fakes.slot_fixture import slot_cut
from tests.unit.test_slot_progress import progress_cut, report, hold


def rule(kind, key, *, maximum=6, weight=1):
    return dict(kind=kind, object_id=key, authorized_by="business-owner-4", source_record="PO-42",
                unit="s", min_delta_s=1, max_delta_s=maximum, step_s=1, weight=weight)


def policy(wire, *rules):
    return dict(policy_version="business-relaxation.v1", source_binding=cut_binding(wire), rules=list(rules))


def incoming():
    w = cut(FLOW, 1)
    w.update(protocol_version="1.1", schema_version="1.1")
    materials(w, by_order=True)
    lot, = w["materials"]["supplies"]
    lot.update(source_doc="PO-42", on_hand=0, incoming_quantity=4, available_s=145, available_at=stamp(w, 145))
    w["orders"][0].update(due_s=200, due_at=stamp(w, 200))
    return w, policy(w, rule("negotiable_arrival", lot["supply_id"]), rule("commercial_due", "ORDER-A"))


def late():
    w = slot_cut()
    w["orders"][0].update(due_s=57, due_at=stamp(w, 57))
    return w, policy(w, rule("commercial_due", "ORDER-A"))


def rank(row):
    return (row["changed_instances"], row["weighted_delta"],
            tuple((a["kind"], a["object_id"], a["delta_s"]) for a in row["actions"]))


class Prescriptions(TestCase):
    def test_insufficient_source_proof_never_starts_search(self):
        w, p = late()
        plan = repairs.plan_schedule(repairs.graph_from_cut(w, 78, 10), as_of=w["as_of"])
        weak = replace(plan, infeasibility_explanation=dict(plan.infeasibility_explanation, proof_level="none"))
        weak = replace(weak, plan_id=repairs.candidate_id(weak))
        with patch.object(repairs, "plan_schedule", return_value=weak), \
                patch.object(repairs, "solve_copy", wraps=solve_copy) as solve:
            result = repairs.prescribe(w, p)
        self.assertEqual(result["status"], "UNDETERMINED")
        self.assertFalse(result["top_k_proven"])
        solve.assert_not_called()

    def test_insufficient_prefix_proves_neither_rank_nor_absence(self):
        w, p = late()

        def weaken(*args, **kwargs):
            plan, proof = solve_copy(*args, **kwargs)
            if plan.status == "INFEASIBLE":
                weak = dict(plan.infeasibility_explanation)
                weak.pop("proof_level")
                plan = replace(plan, infeasibility_explanation=weak)
                plan = replace(plan, plan_id=repairs.candidate_id(plan))
            return plan, proof

        with patch.object(repairs, "solve_copy", side_effect=weaken):
            result = repairs.prescribe(w, p, top_k=1)
            self.assertEqual(result["status"], "VERIFIED_FEASIBLE")
            self.assertFalse(result["prescriptions"][0]["rank_proven"])
            self.assertFalse(result["top_k_proven"])
            p["rules"][0]["max_delta_s"] = 2
            absent = repairs.prescribe(w, p)
            self.assertEqual(absent["status"], "UNDETERMINED")
            self.assertFalse(absent["top_k_proven"])

    def test_independent_grid_and_deterministic_top_k(self):
        w, p = incoming()
        p["rules"][0]["weight"] = 2
        original = deepcopy((w, p))
        result = repairs.prescribe(w, p, top_k=5)
        self.assertEqual(result["status"], "PROVEN_MINIMUM")
        self.assertEqual([rank(r) for r in result["prescriptions"]], top(w, p, 5))
        self.assertEqual(result["original"]["status"], "INFEASIBLE")
        self.assertTrue(result["original"]["sufficient_conflict_set"])
        self.assertTrue(result["top_k_proven"])
        self.assertEqual((w, p), original)
        self.assertFalse(result["dispatch_executable"])
        for candidate in result["prescriptions"]:
            self.assertFalse(candidate["plan"]["dispatch_executable"])
            self.assertTrue(candidate["certificate"]["verified"])
            self.assertEqual(candidate["certificate"]["smt_status"], "UNSAT")
            self.assertNotEqual(candidate["plan"]["snapshot_id"], w["snapshot_id"])
            self.assertEqual(candidate["lineage"]["source"], cut_binding(w))
            self.assertEqual(candidate["certificate"]["snapshot_id"], candidate["lineage"]["scenario_id"])
        canonical_json(result)

    def test_no_false_minimum_on_unknown_prefix(self):
        w, p = late()
        calls = 0

        def gap(*args, **kwargs):
            nonlocal calls
            calls += 1
            plan, proof = solve_copy(*args, **kwargs)
            return (replace(plan, status="UNKNOWN"), None) if calls == 1 else (plan, proof)

        with patch.object(repairs, "solve_copy", side_effect=gap):
            result = repairs.prescribe(w, p, top_k=1)
        self.assertEqual(result["status"], "VERIFIED_FEASIBLE")
        self.assertFalse(result["top_k_proven"])

    def test_bounded_absence_requires_every_legal_action(self):
        w, p = late()
        p["rules"][0]["max_delta_s"] = 2
        partial = repairs.prescribe(w, p, max_trials=1)
        self.assertEqual(partial["status"], "UNDETERMINED")
        complete = repairs.prescribe(w, p)
        self.assertEqual(complete["status"], "NO_LEGAL_PRESCRIPTION")
        self.assertEqual(complete["domain_size"], complete["evaluated"])
        self.assertEqual(complete["domain_size"], 2)

    def test_authorized_overtime_and_due_must_both_change(self):
        w, p = late()
        w["plant"]["horizon_s"] = 57
        overtime = dict(rule("authorized_overtime", w["plant_namespace"], maximum=3),
                        legal_limit_s=60, regulatory_record="working-hours-42")
        result = repairs.prescribe(w, policy(w, *p["rules"], overtime), top_k=1)
        self.assertEqual(result["status"], "PROVEN_MINIMUM")
        self.assertEqual(rank(result["prescriptions"][0])[:2], (2, 6))
        with self.assertRaises(ValueError):
            repairs.prescribe(w, policy(w, dict(overtime, legal_limit_s=59)))

    def test_only_approved_constraints_and_real_document_provenance(self):
        w, p = late()
        for bad in (dict(kind="max_wait_s"), dict(kind="maintenance"), dict(kind="freeze"),
                    dict(kind="shift_quota"), dict(kind="capacity"), dict(kind="hold"), dict(kind="actual"),
                    dict(weight=0), dict(step_s=True), dict(source_record=""), dict(authorized_by=""),
                    dict(kind="authorized_overtime"), dict(unit="min"), dict(path="orders")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                repairs.prescribe(w, policy(w, dict(p["rules"][0], **bad)))
        with self.assertRaises(ValueError):
            repairs.prescribe(w, policy(w, *p["rules"], *p["rules"]))
        with self.assertRaises(ValueError):
            repairs.prescribe(w, dict(p, source_binding={}))

    def test_physical_or_reserved_stock_cannot_be_expedited(self):
        for mutation in (dict(on_hand=4, incoming_quantity=0), dict(source_doc="unrelated"),
                         dict(reserved=1, available=3), dict(available_s=2)):
            w, p = incoming()
            w["materials"]["supplies"][0].update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                repairs.prescribe(w, policy(w, *p["rules"]))

    def test_expired_budget_or_failed_verification_returns_no_proposal(self):
        w, p = late()
        self.assertEqual(repairs.prescribe(w, p, seconds=1e-9)["status"], "UNDETERMINED")

        def unverified(*args, **kwargs):
            plan, proof = solve_copy(*args, **kwargs)
            return plan, replace(proof, verified=False) if proof else None

        with patch.object(repairs, "solve_copy", side_effect=unverified):
            result = repairs.prescribe(w, p)
        self.assertEqual(result["status"], "UNDETERMINED")
        self.assertFalse(result["prescriptions"])

    def test_no_charge_for_already_soft_deadline(self):
        w, p = late()
        result = repairs.prescribe(w, p, allow_tardiness=True)
        self.assertEqual(result["status"], "NOT_REQUIRED")
        self.assertFalse(result["prescriptions"])
        self.assertEqual(result["domain_size"], 0)

    def test_original_must_be_infeasible(self):
        w = batch_cut()
        p = policy(w, rule("commercial_due", w["orders"][0]["order_id"]))
        with patch.object(repairs, "solve_copy", side_effect=AssertionError):
            result = repairs.prescribe(w, p)
        self.assertEqual(result["status"], "NOT_REQUIRED")
        self.assertFalse(result["prescriptions"])

    def test_approved_schedule_needs_explicit_freeze_evidence(self):
        w, p = late()
        w["schedules"].append(dict(w["units"][0]["operation_instances"][0], allocation_id="approved",
                                   order_id="ORDER-A", resource_ids=["machine-form"], slot_id="A", segment_id="line",
                                   starts_at=stamp(w, 0), ends_at=stamp(w, 60), quantity=1))
        with self.assertRaisesRegex(ValueError, "freeze"):
            repairs.prescribe(w, policy(w, *p["rules"]))

    def test_held_running_visits_unchanged_and_report_is_read_only(self):
        w = progress_cut()
        hold(w, 0, "A")
        report(w, slot="A")
        w["captured_at"] = w["as_of"] = stamp(w, 10)
        w["orders"][0].update(due_s=68, due_at=stamp(w, 68))
        p = policy(w, rule("commercial_due", "ORDER-A", maximum=3))
        original = deepcopy(w)
        seen = []

        def inspect(derived, **kwargs):
            seen.append(derived)
            return solve_copy(derived, **kwargs)

        with patch.object(repairs, "solve_copy", side_effect=inspect):
            result = repairs.prescribe(w, p, top_k=1)
        self.assertEqual(original, w)
        self.assertEqual(len(seen), 2)
        for derived in seen:
            self.assertEqual({k for k in w if w[k] != derived[k]}, {"snapshot_id", "orders"})
        first, = result["prescriptions"]
        self.assertEqual(rank(first)[:2], (1, 2))
        self.assertNotIn("version_tokens", first["plan"])
        self.assertNotIn("change_digest", first["certificate"])

    def test_unknown_invalid_or_not_run_source_never_starts_search(self):
        w, p = late()
        source = repairs.plan_schedule(repairs.graph_from_cut(w, 78, 10), as_of=w["as_of"])
        for status in ("UNKNOWN", "MODEL_INVALID", "NOT_RUN"):
            with patch.object(repairs, "plan_schedule", return_value=replace(source, status=status)), \
                    patch.object(repairs, "solve_copy", side_effect=AssertionError):
                result = repairs.prescribe(w, p)
            self.assertEqual(result["status"], "UNDETERMINED")
            self.assertEqual(result["original"]["status"], status)
            self.assertFalse(result["trials"])

    def test_expired_recheck_cannot_supply_a_false_absence_proof(self):
        w, p = late()
        p["rules"][0]["max_delta_s"] = 1
        clock = [0]

        def slow(*args, **kwargs):
            clock[0] = 6
            return solve_copy(*args, **kwargs)

        with patch.object(repairs, "perf_counter", side_effect=lambda: clock[0]), \
                patch.object(repairs, "solve_copy", side_effect=slow):
            result = repairs.prescribe(w, p)
        self.assertTrue(result["wall_budget_exhausted"])
        self.assertEqual(result["status"], "UNDETERMINED")

    def test_large_bounded_domain_checks_lower_neighbors_independently(self):
        w, p = late()
        p["rules"][0]["max_delta_s"] = 5000
        result = repairs.prescribe(w, p, top_k=1)
        self.assertEqual(result["proof"]["order_check"], "closed_prefix")
        self.assertTrue(result["top_k_proven"])
        with self.assertRaisesRegex(ValueError, "gap"):
            repairs.audit(result["authorized_domain"], 5000, result["trials"][1:])

    def test_equal_cost_ties_stable_and_grids_keep_physical_step_size(self):
        w, p = incoming()
        for action in p["rules"]:
            action.update(min_delta_s=2, max_delta_s=8, step_s=2)
        result = repairs.prescribe(w, p, top_k=6)
        expected = top(w, p, 6)
        self.assertEqual([rank(r) for r in result["prescriptions"]], expected)
        self.assertTrue(any(n == 2 for n, _, _ in expected))
        p["rules"].reverse()
        self.assertEqual([rank(r) for r in repairs.prescribe(w, p, top_k=6)["prescriptions"]], expected)
