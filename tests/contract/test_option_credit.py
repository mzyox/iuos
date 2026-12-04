"""A frozen MES start spends the option credit only on the vehicle it covers."""

from unittest import TestCase

from southbound_kit.mock_receiver.topology import validate_topology
from tests.contract.test_twin_simulation import example, stamp, view_for
from twin_hub.simulation import RunStore
from twin_hub.simulation.materials import Materials


def option_cut(state="completed", *, wip=False):
    cut = view_for("discrete_job_shop")
    cut["buffers"][0]["min_lag_s"] = 0
    cut["plant"]["horizon_s"] = 200
    first = cut["units"][0]
    first["options"] = ["glass-roof"]
    cut["units"].append(dict(first, unit_id="VIN-03"))
    cut["orders"][0]["quantity"] = 2
    materials = cut["materials"] = example("automotive")["materials"]
    req = materials["requirements"][0]
    req.update(operation_id="form", quantity=0, satisfied_quantity=1)
    if wip:
        lot = materials["supplies"][0]
        lot.update(warehouse_id="work", warehouse_kind="wip", available=0, issued_unconsumed=1,
                   on_hand=1, incoming_quantity=0, available_s=0, available_at=cut["as_of"])
        req["wip_claims"] = [dict(supply_id=lot["supply_id"], quantity=1)]
    else:
        materials["supplies"] = []
        req["consumed_quantity"] = 1
    actual = dict(order_id=first["order_id"], execution_id="e1", unit_id=first["unit_id"],
                  operation_id="form", resource_id="machine-form", state=state,
                  actual_starts_at=stamp(cut, -30), completed_quantity=int(state == "completed"))
    if state == "completed":
        actual["actual_ends_at"] = stamp(cut, 0)
    cut["executions"] = [actual]
    return cut


class OptionCreditTests(TestCase):
    def test_pre_cut_coverage_cannot_supply_another_vehicle(self):
        for state in ("running", "completed"):
            for wip in (False, True):
                with self.subTest(state=state, wip=wip):
                    cut = option_cut(state, wip=wip)
                    validate_topology(cut)
                    run = RunStore().create(cut, [])
                    for track in ("baseline", "candidate"):
                        self.assertEqual(run["metrics"][track]["throughput_units"], 1)
                        gap, = run["tracks"][track]["unmet_materials"]
                        self.assertEqual((gap["unit_id"], gap["shortage_quantity"]), ("VIN-03", 1))

    def test_batch_start_spends_credit_only_if_the_bound_vehicle_has_the_option(self):
        for eligible in (False, True):
            with self.subTest(eligible=eligible):
                cut = option_cut()
                del cut["executions"][0]["unit_id"]
                if not eligible:
                    cut["units"][0]["options"] = []
                validate_topology(cut)
                run = RunStore().create(cut, [])
                self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 1 if eligible else 2)

    def test_frozen_issue_retires_wip_once_and_preserves_net_source(self):
        cut = option_cut(wip=True)
        lot = cut["materials"]["supplies"][0]
        lot.update(on_hand=2, issued_unconsumed=2)
        source = dict(lot, supply_id="net", warehouse_kind="source", warehouse_id="line-side",
                      on_hand=1, available=1, issued_unconsumed=0)
        cut["materials"]["supplies"].append(source)
        cut["executions"].append(dict(cut["executions"][0], execution_id="e2", unit_id="VIN-03"))
        validate_topology(cut)
        ledger = Materials(cut, {})
        self.assertEqual(ledger.balances, {lot["supply_id"]: 1, "net": 1})
        for unit in cut["units"]:
            ledger.consume(unit, "form", 0)
        self.assertEqual(ledger.balances, {lot["supply_id"]: 1, "net": 1})
