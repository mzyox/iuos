"""Independent dispatch evidence for a repaired APS plan and time-phased stock."""

from copy import deepcopy
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.adapters.southbound_records import outgoing
from iuos.domain import sha256_hex
from iuos.engine import plan_schedule
from southbound_kit.mock_receiver.topology import validate_topology
from tests.contract.test_twin_simulation import allocation, buffered_pair, operation, stamp
from tests.fakes.automotive_emitter.model import AutomotiveEmitter, example
from tests.fakes.twin_planning import view_for
from twin_hub.simulation import RunStore


def disrupted_cell():
    # This two-station automotive cell is within the frozen CP-SAT coverage matrix.
    # Its line-side delivery is the delayed batch from the full automotive scenario.
    snapshot = buffered_pair()
    delay = AutomotiveEmitter(seed=37, scenario="material_delay").state["materials"]
    snapshot["materials"] = deepcopy(delay)
    snapshot["materials"]["requirements"][0]["operation_id"] = "finish"
    snapshot["materials"]["supplies"][0].update(available=2, incoming_quantity=2)
    for u in snapshot["units"]:
        u["options"] = ["glass-roof"]
    snapshot["buffers"][0].update(kind="fifo_lane", min_lag_s=0)
    snapshot["telemetry"] = []
    for row in snapshot["resources"]:
        row["telemetry_required"] = False
    snapshot["resources"][1]["capacity"] = 2
    snapshot["orders"][0].update(due_at=stamp(snapshot, 3800), due_s=3800)
    snapshot["schedules"] = [allocation(snapshot, "opening", "finish", "machine-finish", 0),
                             allocation(snapshot, "VIN-02", "form", "machine-form", 0),
                             allocation(snapshot, "VIN-02", "finish", "machine-finish", 4700)]
    snapshot["snapshot_id"] = sha256_hex(snapshot)
    validate_topology(snapshot)
    return snapshot


class DispatchDisruptions(TestCase):
    def test_cp_sat_repair_measures_real_improvement_on_same_delayed_line(self):
        view = disrupted_cell()
        graph = graph_from_cut(view, 78, 10)
        candidate = plan_schedule(graph, objective="makespan", as_of=view["as_of"],
                                  approval_lead_seconds=0, allow_tardiness=True)
        self.assertTrue(candidate.feasible, candidate.status)
        self.assertEqual(candidate.snapshot_id, view["snapshot_id"])
        self.assertIn("finite_buffer", candidate.covered_constraints)
        self.assertIn("time_phased_material", candidate.covered_constraints)
        rows = outgoing(candidate.operations, view, "schedule")
        run = RunStore().create(view, rows, plan_id=candidate.plan_id)
        base, delta = run["metrics"]["baseline"], run["metrics"]["delta"]
        self.assertEqual(base["blocking_time_s"], 3540)
        self.assertEqual(base["material_shortage"]["shortage_wait_s"], 3600)
        self.assertLess(delta["blocking_time_s"], -3000)
        self.assertLess(delta["material_shortage"]["shortage_wait_s"], -3000)
        self.assertLess(delta["makespan_s"], -500)
        self.assertLess(delta["tardiness_s"], -500)
        self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 2)

    def test_external_outage_and_delayed_supply_perturb_both_tracks(self):
        view = view_for("discrete_job_shop")
        view["buffers"][0]["min_lag_s"] = 0
        material = example("assembly")["materials"]
        material["requirements"][0].update(order_id="ORDER-A", operation_id="form")
        view["materials"] = material
        assumptions = dict(material_delays=[dict(supply_id="opening-resin", delay_s=300)],
                           ad_hoc_unavailable_windows=[dict(resource_id="machine-finish",
                               starts_at=stamp(view, 350), ends_at=stamp(view, 500))], horizon_s=400)
        before = sha256_hex(view)
        store = RunStore()
        control = store.create(view, [])
        run = store.create(view, [], assumptions=assumptions)
        for track in ("baseline", "candidate"):
            self.assertEqual(operation(control, track, "VIN-02", "finish")["end_s"], 120)
            self.assertEqual(operation(run, track, "VIN-02", "form")["start_s"], 300)
            self.assertEqual(operation(run, track, "VIN-02", "finish")["start_s"], 500)
            self.assertEqual(run["metrics"][track]["throughput_units"], 0)
            self.assertEqual(run["metrics"][track]["makespan_s"], 560)
        self.assertEqual(run["metrics"]["delta"]["material_shortage"]["shortage_wait_s"], 0)
        self.assertEqual(sha256_hex(view), before)

    def test_two_stage_order_wip_covered_once_and_quarantine_cannot_finish_second_issue(self):
        snapshot = view_for("discrete_job_shop")
        snapshot["buffers"][0]["min_lag_s"] = 0
        snapshot["plant"]["horizon_s"] = 200
        ledger = example("assembly")["materials"]
        row = ledger["supplies"][0]
        row.update(warehouse_kind="wip", warehouse_id="wip", available=0, issued_unconsumed=1)
        ledger["supplies"].extend([dict(row, supply_id="qa", warehouse_id="qa", warehouse_kind="quarantine",
                                        blocked=1, issued_unconsumed=0),
                                   dict(row, supply_id="wrong", warehouse_id="other-source", warehouse_kind="source",
                                        issued_unconsumed=0, available=1),
                                   dict(row, supply_id="blocked", warehouse_id="line-side", warehouse_kind="source",
                                        blocked=1, issued_unconsumed=0)])
        req = ledger["requirements"][0]
        req.update(operation_id="form", order_id="ORDER-A", quantity=0, satisfied_quantity=1,
                   wip_claims=[dict(supply_id=row["supply_id"], quantity=1)])
        ledger["requirements"].append(dict(req, operation_id="finish", demand_id="second", quantity=1,
                                           satisfied_quantity=0, wip_claims=[]))
        snapshot["materials"] = ledger
        validate_topology(snapshot)
        run = RunStore().create(snapshot, [])
        for track in ("baseline", "candidate"):
            self.assertEqual(operation(run, track, "VIN-02", "form")["end_s"], 60)
            self.assertIsNone(operation(run, track, "VIN-02", "finish")["start_s"])
            self.assertEqual(run["metrics"][track]["material_shortage"],
                             dict(shortage_wait_s=140, unmet_count=1))
            gap, = run["tracks"][track]["unmet_materials"]
            self.assertEqual((gap["item_id"], gap["shortage_quantity"], gap["allowed_warehouse_ids"]),
                             ("RESIN", 1, ["line-side"]))

    def test_order_net_demand_splits_over_units_and_time_phased_sources(self):
        snapshot = view_for("discrete_job_shop")
        snapshot["units"].append(dict(deepcopy(snapshot["units"][0]), unit_id="next"))
        snapshot["orders"][0]["quantity"] = 2
        ledger = example("assembly")["materials"]
        ledger["requirements"][0].update(order_id="ORDER-A", operation_id="form", gross_quantity=2, quantity=2)
        ledger["supplies"].append(dict(ledger["supplies"][0], supply_id="late", available_at=stamp(snapshot, 300),
                                       available_s=300, on_hand=0, incoming_quantity=1))
        snapshot["materials"] = ledger
        validate_topology(snapshot)
        run = RunStore().create(snapshot, [])
        for track in ("baseline", "candidate"):
            starts = sorted(operation(run, track, uid, "form")["start_s"] for uid in ("VIN-02", "next"))
            self.assertEqual(starts, [0, 300])
            self.assertEqual(run["metrics"][track]["throughput_units"], 2)

    def test_horizon_shortage_is_a_physical_deficit_even_when_station_is_down(self):
        snapshot = view_for("discrete_job_shop")
        snapshot["plant"]["horizon_s"] = 200
        snapshot["resources"][0]["state"] = "fault"
        snapshot["units"].append(dict(deepcopy(snapshot["units"][0]), unit_id="next"))
        snapshot["orders"][0]["quantity"] = 2
        ledger = example("assembly")["materials"]
        ledger["requirements"][0].update(order_id="ORDER-A", operation_id="form", gross_quantity=4, quantity=4)
        ledger["supplies"].append(dict(ledger["supplies"][0], supply_id="late", available_at=stamp(snapshot, 300),
                                       available_s=300, on_hand=0, incoming_quantity=3, available=3))
        snapshot["materials"] = ledger
        validate_topology(snapshot)
        run = RunStore().create(snapshot, [])
        for track in ("baseline", "candidate"):
            self.assertEqual(run["metrics"][track]["material_shortage"], dict(shortage_wait_s=0, unmet_count=2))
            gaps = run["tracks"][track]["unmet_materials"]
            self.assertEqual({g["unit_id"] for g in gaps}, {"VIN-02", "next"})
            self.assertEqual(sum(g["shortage_quantity"] for g in gaps), 3)
