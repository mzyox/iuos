"""Physical stock issues, per-lot reservations and receipt-time equivalence across both strategies."""

from dataclasses import replace
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.app.what_if_api import _plan_rows
from iuos.engine import ApprovalCoordinator, SagaWalStore, plan_schedule, verify_plan
from iuos.ring0 import RustRing0Bridge
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut, materials, stamp
from tests.fakes.coverage_mutations import project, retime, schedule_rows
from tests.fakes.industrial import build_fake_bundle
from tests.helpers.exhaustive_oracle import MaterialNeed, Problem, Slot, Station, StockLot, Task, Unit, feasible, solve
from tests.helpers.warehouse_cases import oracle_problem, warehouse_view, z3_optimum
from twin_hub.simulation import RunStore


ROOT = Path(__file__).resolve().parents[2]
FIELDS = {"demand_id", "supply_id", "item_id", "warehouse_id", "allocated_quantity",
          "consume_at", "consume_s", "order_id", "operation_id", "unit_id"}


def warehouse(warehouse_id, quantity, at=0, *, lot=None, order=None):
    return (lot or "lot-" + warehouse_id, warehouse_id, quantity, at, {"order_id": order} if order else {})


def competitive_view(model):
    view = warehouse_view(model, [(4, ("WH-A", "WH-B")), (4, ("WH-B", "WH-C"))],
                          [warehouse("WH-A", 2), warehouse("WH-B", 3), warehouse("WH-C", 3, order="ORD-2")])
    view["orders"][0].update(due_at=stamp(view, 2), due_s=2)
    return view


def candidate(graph):
    return plan_schedule(graph, objective="makespan", approval_lead_seconds=0)


def with_claims(plan, rows):
    fields = dict(material_lot_allocations=tuple(rows))
    if plan.flow_result:
        fields["flow_result"] = {**plan.flow_result, **fields}
    return replace(plan, **fields)


def replacement_case(model, order_quantity, available):
    view = warehouse_view(model, [(1, ("W",))], [warehouse("W", available)])
    view["orders"][0]["quantity"] = order_quantity
    unit, = view["units"]
    view["units"] = [dict(deepcopy(unit), unit_id=uid, options=options, status=status)
                     for uid, options, status in (("A-coated", ["coat"], "normal"), ("B-plain", [], "normal"),
                                                  ("H-held", ["coat"], "hold"))]
    req, = view["materials"]["requirements"]
    del req["order_id"]
    req["option_code"] = "coat"
    units = tuple(Unit(u["unit_id"], u["order_id"], u["status"]) for u in view["units"])
    tasks = tuple(Task(unit.id, unit.order, 2, ("machine-finish",), unit=unit.id) for unit in units)
    needs = tuple(MaterialNeed(u["unit_id"], "finish", "RESIN", 1, ("W",)) for u in view["units"] if "coat" in u["options"])
    oracle = Problem(tasks, (), {"machine-finish": Station()}, 12, units=units, quantities={"ORD-1": order_quantity},
                     material_needs=needs, stock_lots=(StockLot("lot-W", "RESIN", "W", available, 0),))
    return view, oracle


class SupplyLotTests(TestCase):
    def triangle(self, view, expected):
        problem = oracle_problem(view)
        result = solve(problem)
        self.assertEqual(result.makespan if result else None, expected)
        self.assertEqual(z3_optimum(view), expected)
        graph = checked_graph(view)
        plan = candidate(graph)
        self.assertEqual(plan.status, "INFEASIBLE" if expected is None else "OPTIMAL", plan.infeasibility_explanation)
        if result:
            self.assertEqual(plan.makespan_s, expected)
            slots = {op.order_id: Slot(op.resource_ids[0], op.start_s, op.end_s) for op in plan.operations}
            self.assertTrue(feasible(problem, slots))
            certificate = verify_plan(plan, graph)
            self.assertTrue(certificate.verified, certificate.violations)
            self.assertEqual(certificate.smt_status, "UNSAT")
            for row in plan.material_lot_allocations:
                self.assertTrue(FIELDS <= row.keys(), row)
                self.assertEqual(row["consume_s"], getattr(slots[row["order_id"]], row["consume_at"]))
        else:
            explanation = plan.infeasibility_explanation
            self.assertEqual(explanation["conflict_set"], explanation["sufficient_conflict_set"])
            self.assertRegex(str(explanation["conflict_set"]).lower(), r"material|stock|inventory")
        return graph, plan

    def test_zero_opening_balance_cannot_borrow_from_0820_for_an_0810_issue(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                stocks = [warehouse("W", 0, lot="opening"), warehouse("W", 10, at=1200)]
                args = dict(cycle=60, opens=600, horizon=1260)
                need = [(5, ("W",))]
                self.triangle(warehouse_view(model, need, stocks, due=660, **args), None)
                unlocked = warehouse_view(model, need, stocks, **args)
                graph, delayed = self.triangle(unlocked, 1260)
                row, = delayed.material_lot_allocations
                self.assertEqual((row["supply_id"], row["allocated_quantity"], row["consume_s"]), ("lot-W", 5, 1200))
                raw, operations = schedule_rows(graph, delayed)
                retime(operations[0], 600)
                premature = with_claims(project(graph, delayed, raw, operations), ({**row, "consume_s": 600},))
                self.assertFalse(feasible(oracle_problem(unlocked), {"ORD-1": Slot("machine-finish", 600, 660)}))
                cert = verify_plan(premature, graph)
                self.assertFalse(cert.verified)
                self.assertEqual(cert.smt_status, "SAT", cert.violations)
                self.assertRegex(str(cert.violations).lower(), r"material|lot|inventory")

    def test_same_second_is_eligible_and_one_second_late_is_not(self):
        for model in (JOB, FLOW):
            for phase, deadline, receipt, expected in (("start", 6, 4, 6), ("start", 6, 5, None),
                                                       ("end", 6, 6, 6), ("end", 6, 7, None)):
                with self.subTest(model=model, phase=phase, receipt=receipt):
                    view = warehouse_view(model, [(1, ("W",))], [warehouse("W", 1, at=receipt)],
                                          phase=phase, opens=4, due=deadline)
                    self.triangle(view, expected)

    def test_mid_operation_receipt_allows_an_earlier_start_only_for_end_issue(self):
        for model in (JOB, FLOW):
            for phase, start, end in (("start", 2, 6), ("end", 0, 4)):
                with self.subTest(model=model, phase=phase):
                    view = warehouse_view(model, [(3, ("W",))], [warehouse("W", 3, at=2)], phase=phase, cycle=4)
                    _, plan = self.triangle(view, end)
                    self.assertEqual(plan.operations[0].start_s, start)
                    self.assertTrue(plan.dispatch_executable)
                    self.assertEqual(plan.pending_external_actions, ())

    def test_overlapping_warehouse_choices_share_each_lot_exactly_once_and_require_reservation(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, plan = self.triangle(competitive_view(model), 4)
                actual = {(r["order_id"], r["supply_id"]): r["allocated_quantity"] for r in plan.material_lot_allocations}
                self.assertEqual(actual, {("ORD-1", "lot-WH-A"): 2, ("ORD-1", "lot-WH-B"): 2,
                                          ("ORD-2", "lot-WH-B"): 1, ("ORD-2", "lot-WH-C"): 3})
                self.assertEqual(plan.material_lot_allocations, candidate(graph).material_lot_allocations)
                self.assertFalse(plan.dispatch_executable)
                self.assertIn("warehouse_lot_reservation", {a["kind"] for a in plan.pending_external_actions})
                self.assert_blocked(graph, plan)
                bypass = replace(plan, dispatch_executable=True, pending_external_actions=())
                self.assertFalse(verify_plan(bypass, graph).verified)

    def assert_blocked(self, graph, plan):
        with TemporaryDirectory(dir=ROOT / ".tmp") as temp, RustRing0Bridge() as ring:
            coord = ApprovalCoordinator(build_fake_bundle(), ring, SagaWalStore(Path(temp) / "wal.sqlite3"),
                                        graph.plant_namespace, sync_graph=lambda *_: graph)
            coord.register_plan(plan)
            cert = coord.register_cert(verify_plan(plan, graph))
            with self.assertRaises(ValueError):
                coord.stage_dispatch(plan.plan_id, cert.cert_id)
            self.assertEqual(coord.list_tickets(), ())
            self.assertEqual(ring.list_audit(), ())

    def test_earmarks_and_warehouse_whitelists_prevent_apparent_inventory_from_covering_shortage(self):
        needs = [(4, ("WH-A", "WH-B")), (4, ("WH-B", "WH-C"))]
        stocks = [warehouse("WH-A", 1), warehouse("WH-B", 2), warehouse("WH-B", 4, lot="reserved", order="ORD-2"),
                  warehouse("WH-X", 50)]
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                self.triangle(warehouse_view(model, needs, stocks), None)
                stocks_ok = [warehouse("WH-A", 1, order="ORD-1"), warehouse("WH-B", 3, order="ORD-1"),
                             warehouse("WH-C", 4, order="ORD-2")]
                _, plan = self.triangle(warehouse_view(model, needs, stocks_ok), 4)
                self.assertTrue(plan.dispatch_executable)
                self.assertEqual(plan.pending_external_actions, ())

    def test_lot_capacity_and_earmark_are_checked_even_if_aggregate_stock_is_sufficient(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                needs = [(1, ("W",)), (1, ("W",))]
                lots = [warehouse("W", 1, lot="free"), warehouse("W", 1, lot="reserved", order="ORD-2")]
                graph, plan = self.triangle(warehouse_view(model, needs, lots), 4)
                claims = sorted(plan.material_lot_allocations, key=lambda r: r["order_id"])
                one, two = claims
                self.assertEqual([one["supply_id"], two["supply_id"]], ["free", "reserved"])
                for wrong in ((one, {**two, "supply_id": "free"}),
                              ({**one, "supply_id": "reserved"}, {**two, "supply_id": "free"})):
                    cert = verify_plan(with_claims(plan, wrong), graph)
                    self.assertFalse(cert.verified)
                    self.assertEqual(cert.smt_status, "SAT", cert.violations)
                    self.assertRegex(str(cert.violations).lower(), r"material|lot|inventory")

    def test_operation_earmark_cannot_be_spent_by_a_different_stage_of_the_same_order(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = cut(model, 1)
                materials(view, stage="finish", by_order=True)
                supply, = view["materials"]["supplies"]
                supply["operation_id"] = "form"
                wrong = candidate(checked_graph(view))
                self.assertEqual(wrong.status, "INFEASIBLE")
                supply["operation_id"] = "finish"
                graph = checked_graph(view)
                right = candidate(graph)
                self.assertTrue(verify_plan(right, graph).verified)
                row, = right.material_lot_allocations
                self.assertEqual((row["operation_id"], row["supply_id"]), ("finish", supply["supply_id"]))

    def test_flexible_issue_leaves_limited_source_for_restricted_order(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = warehouse_view(model, [(2, ("A", "B")), (2, ("A",))], [warehouse("A", 2), warehouse("B", 2)])
                _, plan = self.triangle(view, 4)
                measured = {(r["order_id"], r["warehouse_id"], r["allocated_quantity"]) for r in plan.material_lot_allocations}
                self.assertEqual(measured, {("ORD-1", "B", 2), ("ORD-2", "A", 2)})
                self.assertFalse(plan.dispatch_executable)

    def test_shared_flow_order_claims_its_net_quantity_once_over_distinct_unit_instances(self):
        for scoped in (True, False):
            with self.subTest(order_scope=scoped):
                view = cut(FLOW, 2)
                materials(view, by_order=scoped)
                demand, = view["materials"]["requirements"]
                quantity = 4 if scoped else 2
                demand.update(quantity=quantity, gross_quantity=quantity)
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assertTrue(verify_plan(plan, graph).verified)
                rows = plan.material_lot_allocations
                self.assertCountEqual([(r["unit_id"], r["allocated_quantity"], r["demand_id"]) for r in rows],
                                      [(u["unit_id"], 2, demand["demand_id"]) for u in view["units"]])
                self.assertEqual(len({r["consume_s"] for r in rows}), 2)

    def test_option_requirement_only_debits_units_admitted_from_the_surplus_pool(self):
        for model in (JOB, FLOW):
            for quantity, stock, selected, billed in ((1, 0, {"B-plain"}, []),
                                                      (2, 1, {"A-coated", "B-plain"}, [("A-coated", 1)])):
                with self.subTest(model=model, quantity=quantity):
                    view, reference = replacement_case(model, quantity, stock)
                    optimum = solve(reference)
                    self.assertEqual((set(optimum.schedule), optimum.makespan), (selected, 2 * quantity))
                    graph = checked_graph(view)
                    plan = candidate(graph)
                    self.assertEqual(plan.status, "OPTIMAL", plan.infeasibility_explanation)
                    self.assertEqual(plan.makespan_s, optimum.makespan)
                    slots = {o.unit_id: Slot(o.resource_ids[0], o.start_s, o.end_s) for o in plan.operations}
                    self.assertTrue(feasible(reference, slots))
                    self.assertEqual(set(slots), selected)
                    self.assertEqual([(r["unit_id"], r["allocated_quantity"]) for r in plan.material_lot_allocations], billed)
                    certificate = verify_plan(plan, graph)
                    self.assertTrue(certificate.verified, certificate.violations)

    def test_order_issue_keeps_held_units_share_deferred_in_solver_verifier_and_twin(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = warehouse_view(model, [(4, ("W",))], [warehouse("W", 2)])
                view["orders"][0]["quantity"] = 2
                active, = view["units"]
                view["units"].append(dict(deepcopy(active), unit_id="H-held", status="hold"))
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assertEqual(plan.status, "OPTIMAL", plan.infeasibility_explanation)
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
                claims = [dict(r) for r in plan.material_lot_allocations]
                run = RunStore().create(view, _plan_rows(plan, view), material_lot_allocations=claims)
                for evidence in (claims, run["tracks"]["candidate"]["material_lot_allocations"]):
                    self.assertEqual([(r["unit_id"], r["allocated_quantity"]) for r in evidence], [(active["unit_id"], 2)])

    def test_midnight_receipts_keep_the_calendar_day_and_utc_offset(self):
        for model in (JOB, FLOW):
            for arrival, expected in ((3, 5), (86403, None)):
                with self.subTest(model=model, arrival=arrival):
                    view = warehouse_view(model, [(1, ("W",))], [warehouse("W", 1)])
                    view["plant"]["shift_start"] = "2026-12-03T23:59:58+08:00"
                    view["orders"][0].update(due_at=stamp(view, 12))
                    receipt = "2026-12-03T16:00:01Z" if arrival == 3 else "2026-12-04T16:00:01Z"
                    view["materials"]["supplies"][0].update(available_s=arrival, available_at=receipt)
                    self.triangle(view, expected)

    def test_an_explicit_wms_lock_is_required_even_for_one_warehouse(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = warehouse_view(model, [(1, ("W",))], [warehouse("W", 1)])
                view["materials"]["requirements"][0]["requires_warehouse_lock"] = True
                _, plan = self.triangle(view, 2)
                self.assertFalse(plan.dispatch_executable)
                self.assertIn("warehouse_lot_reservation", {a["kind"] for a in plan.pending_external_actions})

    def test_single_warehouse_competition_only_needs_confirmation_for_noninterchangeable_lots(self):
        demands = [(1, ("W",)), (1, ("W",))]
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                free = warehouse("W", 1, lot="free")
                view = warehouse_view(model, demands, [free, warehouse("W", 1, lot="second")])
                _, interchangeable = self.triangle(view, 4)
                self.assertTrue(interchangeable.dispatch_executable)
                self.assertEqual(interchangeable.pending_external_actions, ())
                view["materials"]["supplies"][1]["order_id"] = "ORD-1"
                _, constrained = self.triangle(view, 4)
                self.assertFalse(constrained.dispatch_executable)
                action, = constrained.pending_external_actions
                self.assertEqual(action["kind"], "warehouse_lot_reservation")
                self.assertEqual({(r["supply_id"], r["order_id"]) for r in action["allocations"]}, {("free", "ORD-2")})

    def test_independent_verifier_rejects_missing_duplicate_invalid_and_falsified_lot_claims(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, plan = self.triangle(competitive_view(model), 4)
                rows = tuple(plan.material_lot_allocations)
                row, *others = rows
                forged_cases = [(row, *rows), tuple(others), ()]
                for field, bad in (("supply_id", "missing"), ("allocated_quantity", -1), ("allocated_quantity", 1.5),
                                   ("allocated_quantity", row["allocated_quantity"] + 1), ("demand_id", "spurious"),
                                   ("consume_s", row["consume_s"] + 1), ("consume_at", "end"), ("item_id", "WRONG"),
                                   ("warehouse_id", "WH-X"), ("order_id", "missing"), ("operation_id", "missing"),
                                   ("unit_id", "different-unit")):
                    forged_cases.append(({**row, field: bad}, *others))
                for bad_rows in forged_cases:
                    with self.subTest(rows=bad_rows):
                        cert = verify_plan(with_claims(plan, bad_rows), graph)
                        self.assertFalse(cert.verified, bad_rows)
                        self.assertEqual(cert.smt_status, "SAT", cert.violations)
                        self.assertRegex(str(cert.violations).lower(), r"material|lot|inventory")
