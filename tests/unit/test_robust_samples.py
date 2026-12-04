"""Hand-calculated paired observations, right censoring, and no side effects."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from tests.unit.test_p3_equivalence import flow, frozen, move, reference, visit
from twin_hub.simulation.robust import paired_samples


def scenario(start=14):
    cut = flow()
    cut["orders"][0]["due_s"] = 20
    rows = [visit("0", 0, 10, resources=["mill"], release_s=max(start, 10)),
            visit("1", start, start+3, "pack", ["tool"]), visit("0", start+3, start+6, "pack", ["tool"])]
    return cut, reference(cut, rows, [move("1", start), move("0", max(start, 10), True), move("0", start+3)])


def compare(pair, other=None, **options):
    return paired_samples(*pair, *(other or pair), **dict({"seeds": [11, 12], "duration_bp": 0}, **options))


def downtime(rid, at, seconds):
    return dict(resource_id=rid, earliest_s=at, latest_s=at, duration_s=seconds, probability_bp=10000)


class PairedRobustness(TestCase):
    def test_no_perturbation_counts_full_admission_once_and_keeps_inputs(self):
        pair = scenario()
        before = deepcopy(pair)
        result = compare(pair)
        self.assertEqual(pair, before)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["original"], result["hardened"])
        summary = result["original"]
        self.assertEqual(summary["on_time"]["denominator"], 2)
        self.assertEqual(summary["on_time"]["rate"], 1)
        self.assertEqual(summary["blocked"]["rate"], 1)
        self.assertEqual(summary["blocked_s"]["p90"], 4)
        self.assertEqual(summary["makespan_s"]["p90"], 20)
        self.assertEqual(summary["peak_occupancy"], {"b": 1})
        self.assertEqual(summary["bottleneck_frequency"], {"mill": 1.0})
        self.assertEqual(result["samples"][0]["original"]["blocked_s"], 4)

    def test_zero_time_rejected_attempt_and_later_retry_are_not_overflow(self):
        result = compare(scenario(10))
        self.assertEqual(result["original"]["blocked"]["rate"], 1)
        self.assertEqual(result["original"]["blocked_s"]["p90"], 0)
        self.assertEqual(result["original"]["peak_occupancy"], {"b": 1})

    def test_downtime_is_coalesced_and_blocked_visits_are_censored_to_the_horizon(self):
        specs = [downtime("tool", 4, 20), downtime("tool", 20, 40)]
        result = compare(scenario(), downtime=specs)
        self.assertEqual(result["status"], "COMPLETE")
        summary = result["original"]
        self.assertEqual(summary["unfinished_orders"], 2)
        self.assertEqual(summary["on_time"]["rate"], 0)
        self.assertIsNone(summary["makespan_s"]["p90"])
        self.assertEqual(summary["blocked_s"]["p90"], 50)
        self.assertEqual(result["samples"][0]["downtime"], [dict(resource_id="tool", start_s=4, end_s=60)])

    def test_common_draws_keyed_by_visit_survive_reordering(self):
        pair = scenario()
        other = deepcopy(pair)
        other[1]["operations"].reverse()
        a = compare(pair, other, duration_bp=4000, seeds=[9, 31, 108])
        b = compare(other, pair, duration_bp=4000, seeds=[108, 31, 9])
        self.assertEqual(a["status"], "COMPLETE")
        self.assertEqual(a["original"], a["hardened"])
        self.assertEqual(a["samples"], b["samples"][::-1])
        self.assertEqual(a, compare(pair, other, duration_bp=4000, seeds=[9, 31, 108]))

    def test_limits_and_bad_requests_do_not_produce_successful_empty_statistics(self):
        pair = scenario()
        self.assertEqual(compare(pair, seeds=list(range(1001)))["status"], "SAMPLE_LIMIT")
        for options in (dict(seeds=[]), dict(seeds=[1, 1]), dict(seeds=[True]), dict(budget_ms=-1),
                        dict(duration_bp=True), dict(downtime=[downtime("other", 0, 4)])):
            with self.subTest(options=options):
                self.assertNotEqual(compare(pair, **options)["status"], "COMPLETE")

    def test_budget_expiring_inside_second_track_never_publishes_an_unpaired_row(self):
        import twin_hub.simulation.robust as robust
        original = robust.simulate_track
        calls = []

        def advance(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        with patch.object(robust, "simulate_track", side_effect=advance), patch.object(
                robust, "monotonic", side_effect=lambda: 1.0 if len(calls) >= 2 else 0.0):
            result = compare(scenario(), budget_ms=100)
        self.assertEqual(result["status"], "BUDGET_EXHAUSTED")
        self.assertEqual(result["samples"], [])
        self.assertEqual(result["completed_pairs"], 0)

    def test_actual_progress_is_preserved_with_history_and_future_interruptions(self):
        from tests.fakes.coverage_cases import stamp
        from twin_hub.simulation.equivalence import cut_binding
        cut, ref = scenario()
        cut["as_of"] = stamp(cut, 3)
        cut["resources"][0]["unavailable_windows"] = [[stamp(cut, -2), stamp(cut, 1)]]
        cut["executions"] = [dict(order_id="work", unit_id="0", operation_id="cut", resource_id="mill",
                                  state="running", actual_starts_at=stamp(cut, -4))]
        ref["binding"] = cut_binding(cut)
        ref["operations"][0].update(start_s=-4, end_s=9, locked=True)
        result = compare((cut, ref), downtime=[downtime("mill", 4, 2)])
        self.assertEqual(result["status"], "COMPLETE", result)
        row = result["samples"][0]
        self.assertEqual([b["operation_instance_id"] for b in row["draws"]], ["pack/0", "pack/1"])
        self.assertEqual(row["original"]["blocked_s"], 3)
        self.assertEqual(row["original"]["blocks"], [dict(buffer_id="b", operation_instance_id="cut/0", order_id="work",
                                                         start_s=8, end_s=11, censored=False)])

    def test_order_denominator_delta_and_fractional_bottleneck_ties(self):
        cut = frozen(2)
        cut["orders"][0].update(quantity=1, due_s=10)
        cut["orders"].append(dict(order_id="other", quantity=1, due_s=25))
        cut["units"][1]["order_id"] = "other"
        original = reference(cut, [visit("0", 0, 10), dict(visit("1", 10, 20), order_id="other")])
        later = reference(cut, [visit("0", 1, 11), dict(visit("1", 11, 21), order_id="other")])
        result = compare((cut, original), (cut, later))
        self.assertEqual(result["completed_pairs"], 2)
        self.assertEqual(result["original"]["bottleneck_frequency"], {"mill": .5, "tool": .5})
        self.assertEqual(result["hardened"]["on_time"]["denominator"], 4)
        self.assertEqual(result["hardened"]["on_time"]["rate"], .5)
        self.assertEqual(result["delta"]["on_time"]["mean"], -.5)
        self.assertEqual(result["delta"]["makespan_s"]["p90"], 1)
        self.assertEqual(result["delta"]["makespan_s"]["n"], 2)
        self.assertEqual(result["original"]["on_time"]["independent_samples"], 2)

    def test_versioned_draws_half_up_rounding_and_nearest_rank(self):
        from twin_hub.simulation.robust_draws import draw_visits, duration
        from twin_hub.simulation.robust_stats import _distribution
        self.assertEqual(draw_visits(103, [("a", "b"), ("a", "c"), ("a", "d")], 1000),
                         {("a", "b"): 996, ("a", "c"): -319, ("a", "d"): -28})
        self.assertEqual([duration(5, v) for v in (-10000, -1000, 1000)], [1, 5, 6])
        self.assertEqual([_distribution(range(1, n+1))["p90"] for n in (1, 9, 10, 11)], [1, 9, 9, 10])

    def test_actual_capacity_defect_is_not_reclassified_as_a_risk(self):
        import twin_hub.simulation.robust as robust
        original = robust.simulate_track

        def corrupt(*args, **kwargs):
            track = original(*args, **kwargs)
            event = next(e for e in track["events"] if e["kind"] == "buffer_enter")
            track["events"].insert(track["events"].index(event), dict(event))
            return track

        with patch.object(robust, "simulate_track", side_effect=corrupt):
            result = compare(scenario())
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["completed_pairs"], 0)
        self.assertEqual(result["interrupted_seed"], 11)
        self.assertNotIn("original", result)

    def test_closed_batch_is_not_sampled_as_independent_member_visits(self):
        from tests.fakes.batch_fixture import batch_cut
        cut = batch_cut()
        self.assertEqual(compare((cut, {}))["status"], "UNSUPPORTED")

    def test_disturbance_can_block_a_vehicle_after_transport_without_holding_the_machine(self):
        cut = flow()
        cut["orders"][0]["due_s"] = 30
        cut["buffers"][0]["min_lag_s"] = 4
        rows = [visit("0", 0, 10, resources=["mill"]), visit("1", 7, 10, "pack", ["tool"]),
                visit("0", 14, 17, "pack", ["tool"])]
        ref = reference(cut, rows, [move("1", 7), move("0", 14, True), move("0", 14)])
        result = compare((cut, ref), downtime=[downtime("tool", 0, 20)])
        self.assertEqual(result["status"], "COMPLETE", result)
        observed = result["samples"][0]["original"]
        self.assertEqual((observed["blocked_s"], observed["makespan_s"]), (6, 26))
        self.assertEqual(observed["blocks"][0]["start_s"], 14)

    def test_certified_job_and_flow_profiles_accept_common_nonzero_draws(self):
        from iuos.adapters.southbound_graph import graph_from_cut
        from iuos.app._verified_reference import reference as projection
        from iuos.engine.solver import plan_schedule
        from iuos.engine.verifier import verify_plan
        from tests.fakes.coverage_cases import cut, FLOW, JOB
        from tests.fakes.discrete_fixture import cycle_cut, intake_cut, setup_cut
        from tests.fakes.slot_assembly_fixture import reentry_cut, assembly_cut
        from tests.fakes.slot_fixture import slot_cut
        from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
        ordinary = cut(FLOW)
        ordinary["buffers"][0]["min_lag_s"] = 2
        profiles = [ordinary, cut(JOB), slot_cut(), reentry_cut(), assembly_cut(), intake_cut(), setup_cut(), cycle_cut()]
        for i, wire in enumerate(profiles):
            with self.subTest(profile=i):
                graph = graph_from_cut(wire, 78, 10)
                plan = plan_schedule(graph, as_of=wire["as_of"])
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
                ref = dict(projection(wire, plan), binding=cut_binding(wire))
                gate = verify_no_disturbance(wire, ref)
                self.assertTrue(gate["passed"], gate)
                baseline = deepcopy((wire, ref))
                result = compare((wire, ref), seeds=[3, 7, 99], duration_bp=2500)
                self.assertEqual(result["status"], "COMPLETE", result)
                self.assertEqual(result["completed_pairs"], 3)
                for row in result["samples"]:
                    self.assertEqual(row["original"], row["hardened"])
                    self.assertEqual(len(row["draws"]), len(plan.operations))
                    self.assertTrue(any(draw["delta_bp"] for draw in row["draws"]))
                self.assertEqual((wire, ref), baseline)
