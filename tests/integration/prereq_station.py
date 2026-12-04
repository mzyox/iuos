"""Real workstation and Ring-0 fixture, with explicit test-only adapter injection."""

from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import time

from iuos.app.prerequisite_station import WorkstationSource
from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.http_api import create_http_server
from scripts.operator_station import Station
from tests.fakes.coverage_cases import JOB
from tests.fakes.industrial import build_fake_bundle
from tests.fakes.prerequisite_site import WMS, MES, capabilities
from tests.helpers.substitute_cases import substitute_view
from tests.helpers.warehouse_cases import warehouse_view


def join_cut(*, warehouse=True, assembly=True):
    view = substitute_view(JOB)
    view.update(plant_namespace="plant", protocol_version="1.1", schema_version="1.1", consistency="revision_checked")
    view["plant"]["plant_namespace"] = "plant"
    view["orders"][0].update(order_id="O")
    for u in view["units"]:
        u.update(order_id="O", route_version="r")
        if u["unit_id"] == "VIN":
            u.update(unit_id="P")
        if u["parent_unit_id"]:
            u.update(parent_unit_id="P")
    visit = view["assemblies"][0]
    visit["parent_unit_id"] = "P"
    if not assembly:
        visit["kitting_ready"] = True
        visit["slots"][0]["bound_unit_ids"] = ["battery-01"]
        view["units"][0]["parent_unit_id"] = "P"
    if warehouse:
        stock = warehouse_view(JOB, [(1, ("W",))], [("S", "W", 1, 0, {})])["materials"]
        stock["requirements"][0].update(order_id="O", operation_id="marriage", requires_warehouse_lock=True)
        stock["supplies"][0]["available_at"] = view["plant"]["shift_start"]
        view["materials"] = stock
    view["revisions"] = {"execution:O": "0", "schedule:O": "0"}
    return view


def native_catalog():
    base = dict(unit_id="P", operation_id="marriage", operation_instance_id="marriage/P", visit_index=1,
                route_version="r", segment_id="", order_id="O", sales_order="enroll", quantity=1)
    children = [dict(unit_id=name + "-01", family=name, status="normal") for name in ("battery", "chassis")]
    slots = [dict(base, slot_id=c["family"], compatible_family=c["family"],
                  binding_policy="hard" if i else "unbound", child_unit_id=c["unit_id"] if i else None)
             for i, c in enumerate(children)]
    return slots, children


def apply_binding(view, state):
    view["revisions"].update(state["revisions"])
    view["assembly_bindings"] = state["assembly_bindings"]
    visit, = state["assemblies"]
    kit, = view["assemblies"]
    kit["kitting_ready"] = visit["kitting_ready"]
    for slot in kit["slots"]:
        live, = [s for s in visit["slots"] if s["slot_id"] == slot["slot_id"]]
        slot.update(bound_unit_ids=live["bound_unit_ids"], binding_policy=live["binding_policy"])
    for unit in view["units"]:
        if child := state["children"].get(unit["unit_id"]):
            unit.update(parent_unit_id=child["parent_unit_id"], status=child["status"])


class Workstation:
    def __init__(self, capture, ports, *, model=JOB):
        self.model = model
        self.machine_specs = None
        self.capture, self.ports = capture, ports
        self.adapters = build_fake_bundle()
        self.source = WorkstationSource(capture, ports, capabilities, stale_seconds=300, approval_lead_seconds=0)

    def stage(self, *, include_plc_codegen=False):
        plan, cert = self.replan(None, include_plc_codegen=include_plc_codegen)
        self.runtime.coordinator.register_plan(plan)
        self.runtime.coordinator.register_cert(cert)
        return self.station.stage("prepare", plan_id=plan.plan_id, cert_id=cert.cert_id, owner="factory-supervisor",
                                  retain_until_unix=int(time())+1800)

    @contextmanager
    def open(self, folder):
        root = next(d for d in Path(__file__).resolve().parents if (d / "iuos.toml.example").is_file())
        base = load_config(root / "iuos.toml.example")
        config = replace(base, planning_model=self.model, plant_namespace="plant", state_dir=Path(folder), connections_file=None,
                         ring0_dll=Path(os.environ.get("IUOS_RING0_DLL", base.ring0_dll)))
        if self.machine_specs is not None:
            config = replace(config, raw_config={**config.raw_config, "control_machine": {"specs": self.machine_specs}})
        runtime = self.runtime = build_runtime(config, adapters=self.adapters)
        self.replan = self.source.attach(runtime)
        try:
            with create_http_server(runtime, host="127.0.0.1", port=0) as server:
                self.station = Station(server.server_port, runtime.approval_secret)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    yield self.station
                finally:
                    server.shutdown()
                    thread.join(10)
        finally:
            runtime.close()


def exercise(test, fixture, *, restart=False):
    with TemporaryDirectory() as folder:
        with fixture.open(folder) as station:
            first = fixture.stage()
            aid = first["approval_id"]
            test.assertEqual(station.review(aid)["status"], "pending")
            test.assertFalse(fixture.adapters.schedule.records)
            accepted = station.decide(aid, True, "operator")
            test.assertEqual(accepted["status"], "committed", accepted["decision_note"])
            test.assertFalse(fixture.adapters.schedule.records)
            test.assertFalse(accepted["receipts"])
            if not restart:
                return dispatch(test, fixture, station, aid)
        with fixture.open(folder) as station:
            test.assertEqual(station.review(aid)["status"], "committed")
            return dispatch(test, fixture, station, aid)


def dispatch(test, fixture, station, aid):
    linked = station.stage("dispatch", approval_id=aid)
    test.assertEqual(linked["record_reconciliation"]["prerequisite"], aid)
    test.assertFalse(fixture.adapters.schedule.records)
    result = station.decide(linked["approval_id"], True, "operator")
    test.assertEqual(result["status"], "committed", result["decision_note"])
    test.assertEqual([r["adapter"] for r in result["receipts"]], ["schedule", "execution"])
    test.assertTrue(fixture.adapters.schedule.records and fixture.adapters.execution.records)
    return result
