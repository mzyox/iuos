"""Flow isolation, truthful stock and physical occupancy on native model entry points."""

from dataclasses import replace
from copy import deepcopy
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.engine.solver import solve_flow_schedule
from iuos.engine._flow_rules import verify_flow_rules
from tests.fakes.coverage_cases import FLOW, cut, parallel, stamp
from tests.fakes.k0_snapshots import translate


def positioned(status="hold", position=None):
    view = cut(FLOW, 2)
    view["units"][0].update(status=status, current_position=position)
    return view


class FlowIsolationTests(TestCase):
    def test_station_is_reserved_in_native_model_and_raw_verifier(self):
        view = positioned(position={"kind": "station", "ref_id": "machine-form", "lane_id": None, "position_index": None})
        graph = translate(view)
        scene = graph.planning.flow
        self.assertEqual(scene.units[0].status, "hold")
        failed = solve_flow_schedule(scene)
        self.assertEqual(failed["status"], "INFEASIBLE")
        self.assertIn(view["units"][0]["unit_id"], str(failed["infeasibility_explanation"]["conflict_set"]))
        parallel(view)
        graph = translate(view)
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual({row.unit_id for row in plan.operations}, {view["units"][1]["unit_id"]})
        self.assertEqual({row.resource_ids[0] for row in plan.operations}, {"parallel-form", "machine-finish"})
        clean = solve_flow_schedule(translate(cut(FLOW, 2)).planning.flow)
        self.assertFalse(verify_flow_rules(graph.planning.flow, clean)["ok"])

    def test_orphaned_scrap_and_replacement_in_direct_native_solver(self):
        view = positioned(status="scrapped")
        scene = translate(view).planning.flow
        raw = solve_flow_schedule(scene)
        self.assertEqual(raw["status"], "INFEASIBLE")
        self.assertIn("order_shortfall", str(raw["infeasibility_explanation"]))
        view["units"].append(dict(view["units"][1], unit_id="replacement"))
        graph = translate(view)
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertNotIn(view["units"][0]["unit_id"], {row.unit_id for row in plan.operations})
        damaged = replace(graph, planning=replace(graph.planning, flow=replace(graph.planning.flow,
                          units=(replace(graph.planning.flow.units[0], status="normal"), *graph.planning.flow.units[1:]))))
        with self.assertRaises(FidelityError):
            verify_input_fidelity(view, damaged)

    def test_direct_model_refuses_rework_and_repair(self):
        for status in ("rework", "repair"):
            graph = translate(positioned(status=status))
            with self.assertRaises(CoverageError) as failure:
                solve_flow_schedule(graph.planning.flow)
            self.assertIn("unit_rework_repair", failure.exception.unsupported)

    def test_held_downstream_oven_redirects_onto_two_parallel_qualified_ovens(self):
        view = cut(FLOW, 3)
        first, final = view["resources"]
        first["capacity"] = 1
        view["units"][0].update(status="hold", current_position=dict(kind="station", ref_id=final["resource_id"],
                                                                     lane_id=None, position_index=None))
        view["processes"]["operations"][1]["duration_s"] = 300
        for suffix in ("A", "B"):
            alternate = dict(deepcopy(final), resource_id="oven-" + suffix)
            view["resources"].append(alternate)
            view["buffers"][0]["downstream_ids"].append(alternate["resource_id"])
        view["processes"]["sliding_window_caps"] = [{"option": "coat", "window": 2, "limit": 1}]
        view["units"][-1]["options"] = ["coat"]
        graph = translate(view)
        plan = plan_schedule(graph, objective="makespan")
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual({op.resource_ids[0] for op in plan.operations if op.operation_id.startswith("finish/")},
                         {"oven-A", "oven-B"})

    def test_running_held_mes_fact_is_preserved_without_an_estimated_end(self):
        view = positioned(position=dict(kind="station", ref_id="machine-form", lane_id=None, position_index=None))
        parallel(view)
        uid = view["units"][0]["unit_id"]
        view["executions"] = [dict(execution_id="frozen-held", order_id=view["orders"][0]["order_id"],
                                   operation_id="form", unit_id=uid, state="running", actual_starts_at=stamp(view, 0),
                                   resource_id="machine-form", completed_quantity=0)]
        graph = translate(view)
        plan = plan_schedule(graph, as_of=stamp(view, 12))
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertNotIn(uid, {op.unit_id for op in plan.operations})
        self.assertEqual(graph.executions["frozen-held"].state, "running")

    def test_embedded_legacy_unit_id_binds_isolated_history_to_its_own_order(self):
        view = positioned()
        parallel(view)
        uid = view["units"][0]["unit_id"]
        graph = translate(view)
        from iuos.domain import ExecutionRecord
        record = ExecutionRecord("embedded-jc", view["orders"][0]["order_id"], "form/" + uid, "running", 0,
                                 resource_id="machine-form", actual_starts_at=stamp(view, 0))
        graph = replace(graph, executions={record.execution_id: record})
        plan = plan_schedule(graph, objective="makespan", as_of=stamp(view, 10))
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertTrue(all("machine-form" not in op.resource_ids for op in plan.operations))
        self.assertEqual(graph.executions["embedded-jc"].unit_id, "")

    def test_scrapped_unit_with_no_remaining_route_consumes_no_dispatch_slot(self):
        view = positioned("scrapped")
        view["units"][0]["route"] = []
        view["units"].append(dict(view["units"][1], unit_id="replacement"))
        graph = translate(view)
        plan = plan_schedule(graph)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertNotIn(view["units"][0]["unit_id"], {row.unit_id for row in plan.operations})

    def test_held_unit_leaves_one_usable_slot_on_a_two_slot_line(self):
        view = cut(FLOW, 3)
        line = view["resources"][0]
        line["capacity"] = 2
        view["units"][0].update(status="hold", current_position=dict(kind="station", ref_id=line["resource_id"],
                                                                     lane_id=None, position_index=None))
        graph = translate(view)
        plan = plan_schedule(graph, objective="makespan")
        self.assertTrue(verify_plan(plan, graph).verified)
        rows = plan.flow_result["stages"][line["resource_id"]]
        self.assertEqual(len(rows), 2)
        self.assertLessEqual(rows[0]["end_s"], rows[1]["start_s"])
        line["capacity"] = 3
        with self.assertRaises(CoverageError):
            solve_flow_schedule(translate(view).planning.flow)

    def test_two_started_replacements_keep_both_actuals_and_only_one_new_delivery(self):
        view = cut(FLOW, 3)
        view["orders"][0]["quantity"] = 1
        view["units"][0]["status"] = "scrapped"
        view["buffers"][0]["capacity"] = view["buffers"][0]["lanes"][0]["capacity"] = 3
        view["buffers"][0].update(kind="random_access", resequence_policy={"allow_resequence": True, "max_swap_window": 3})
        rows = []
        for index, unit in enumerate(view["units"][1:]):
            rows.append(dict(execution_id=f"actual-form-{index}", order_id=unit["order_id"], unit_id=unit["unit_id"],
                             operation_id="form", resource_id="machine-form", state="completed", completed_quantity=1,
                             actual_starts_at=stamp(view, index * 60), actual_ends_at=stamp(view, (index + 1) * 60)))
        view["executions"] = rows
        graph = translate(view)
        plan = plan_schedule(graph, objective="makespan", as_of=stamp(view, 120))
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        self.assertTrue(verify_plan(plan, graph).verified, verify_plan(plan, graph).violations)
        self.assertEqual(sum(op.operation_id.startswith("finish/") for op in plan.operations), 1)
        self.assertEqual({r.execution_id for r in graph.executions.values()}, {"actual-form-0", "actual-form-1"})

    def test_scrapped_historical_visit_keeps_machine_setup_and_changeover_clock(self):
        view = positioned("scrapped")
        view["orders"][0]["quantity"] = 1
        scrap, normal = view["units"]
        scrap["attributes"]["form"] = "red"
        view["resources"][0]["capabilities"].append("red")
        view["processes"]["sequence_setup"]["form"] = {a: {b: dict(duration_s=180 if (a, b) == ("red", "type") else 0,
                                     cost=0) for b in ("red", "type")} for a in ("red", "type")}
        view["executions"] = [dict(execution_id="actual-red", order_id=scrap["order_id"], unit_id=scrap["unit_id"],
                                   operation_id="form", resource_id="machine-form", state="completed", completed_quantity=1,
                                   actual_starts_at=stamp(view, 0), actual_ends_at=stamp(view, 60))]
        graph = translate(view)
        plan = plan_schedule(graph, objective="makespan", as_of=stamp(view, 60))
        row, = plan.flow_result["stages"]["machine-form"]
        self.assertEqual((row["unit"], row["setup_from"], row["start_s"]), (normal["unit_id"], "red", 240))
        self.assertTrue(verify_plan(plan, graph).verified)
