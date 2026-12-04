"""Regression tests for the self-audit security, safety, persistence and adapter fixes."""

from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from deploy.bootstrap.compile_openplc import DEFAULT_MODBUS
from iuos.adapters import ERPNextMesAdapter, FreppleApsAdapter, HttpResponse, OpenPlcAdapter, ReadBackMismatchError
from iuos.app.mcp_server import McpRouter
from iuos.domain import ApprovalStatus, ExecutionRecord, OperationalState, ScheduleAllocation, TelemetrySample
from iuos.engine import ApprovalCoordinator, SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine._approval_history import ApprovalHistory
from iuos.ring0 import RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.unit import test_adapters

IDLE_PROGRAM = "PROGRAM IdleCell\nVAR Idle : BOOL; END_VAR\nIdle := TRUE;\nEND_PROGRAM\n"


def _package(files):
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return buf.getvalue()


def _load_plc(server, source, extras=None):
    def compiled(text, _prior):
        return _package({"conf/modbus_slave.json": json.dumps(DEFAULT_MODBUS), "program.st": text})

    clean = compiled(source, None)
    installed = _package({"conf/modbus_slave.json": json.dumps(DEFAULT_MODBUS), "program.st": source, **extras}) if extras else clean
    server.snapshot = b64encode(_package({"program.st": source, "program.zip": installed})).decode()
    return compiled


class StandbyAndPlcGuardTests(unittest.TestCase):
    def setUp(self):
        self.shift = self.enterContext(snapshots_at_shift_start())
        self.server = test_adapters.OpenPlcTests()
        self.server.setUp()

    def _plc(self, resource_ids=("M1", "M2", "M3")):
        return OpenPlcAdapter(test_adapters.ORIGIN, transport=self.server.http,
                              modbus=self.server.modbus, resource_ids=resource_ids)

    def _coordinator(self, adapters):
        ring0 = self.enterContext(RustRing0Bridge())
        root = Path(__file__).resolve().parents[2]
        temp = Path(self.enterContext(TemporaryDirectory(dir=root / ".tmp")))
        return ApprovalCoordinator(adapters, ring0, SagaWalStore(temp / "saga.sqlite3"), "plant")

    def test_standby_running_or_overlapping_schedule_blocks_partial_plc_dispatch(self):
        plc = self._plc(("M1", "M2", "M3"))
        compiler = _load_plc(self.server, IDLE_PROGRAM)
        adapters = replace(build_fake_bundle(), control=plc)
        graph = sync_semantic_graph("plant", adapters)
        plan = solve_schedule(graph, ["ORD-A"])

        # Standby M2 running (and not overheated) must be rejected.
        running_m2 = replace(adapters.telemetry.samples["M2"], state=OperationalState.RUNNING)
        running_graph = replace(graph, telemetry=tuple(
            running_m2 if s.resource_id == "M2" else s for s in graph.telemetry
        ))
        refuted = verify_plan(plan, running_graph, include_plc_codegen=True)
        self.assertEqual(refuted.smt_status, "SAT")
        self.assertEqual((refuted.counterexample["invariant"], refuted.counterexample["resource_id"]), ("standby_stopped", "M2"))

        # Overheated M2 (safety trip) may still be stopped to re-route onto M1.
        hot_m2 = replace(running_m2, measurements={**running_m2.measurements, "spindle_temp_c": 88.0})
        hot_graph = replace(graph, telemetry=tuple(hot_m2 if s.resource_id == "M2" else s for s in graph.telemetry))
        self.assertTrue(verify_plan(plan, hot_graph, include_plc_codegen=True).verified)

        # Standby M2 with an overlapping external schedule must be rejected; non-overlapping later schedule passes.
        busy = ScheduleAllocation("alloc-m2", "ORD-B", "cut", ("M2",),
                                  self.shift.isoformat(), (self.shift + timedelta(minutes=20)).isoformat(), 0, 20)
        busy_graph = replace(graph, schedules={"alloc-m2": busy})
        overlap = verify_plan(plan, busy_graph, include_plc_codegen=True)
        self.assertEqual(overlap.smt_status, "SAT")
        self.assertEqual((overlap.counterexample["invariant"], overlap.counterexample["resource_id"]), ("standby_stopped", "M2"))

        later_start = self.shift + timedelta(minutes=240)
        later = ScheduleAllocation("alloc-m2-later", "ORD-B", "cut", ("M2",),
                                   later_start.isoformat(), (later_start + timedelta(minutes=20)).isoformat(), 240, 260)
        self.assertTrue(verify_plan(plan, replace(graph, schedules={"alloc-m2-later": later}), include_plc_codegen=True).verified)

        # Standby M2 starting between stage and decide aborts before any writes.
        coordinator = self._coordinator(adapters)
        coordinator.register_plan(plan)
        cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
        with patch.object(plc._program, "compile", side_effect=compiler):
            ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
            adapters.telemetry.samples["M2"] = running_m2
            aborted = coordinator.decide(ticket.approval_id, True, "operator", "go")
        self.assertEqual(aborted.status, ApprovalStatus.ROLLED_BACK)
        self.assertIn("standby_stopped", aborted.decision_note)
        self.assertFalse(self.server.uploads)

    def test_full_cell_dispatch_also_rejects_custom_io_and_hidden_package_files(self):
        plc = self._plc(("M1", "M3"))
        for source, extras in (("PROGRAM Custom\nVAR out AT %QX0.0 : BOOL; END_VAR\nEND_PROGRAM\n", {}),
                               (IDLE_PROGRAM, {"plugins/fieldbus.json": "{}"})):
            with self.subTest(source=source, extras=extras), patch.object(
                plc._program, "compile", side_effect=_load_plc(self.server, source, extras)
            ):
                adapters = replace(build_fake_bundle(), control=plc)
                graph = sync_semantic_graph("plant", adapters)
                coordinator = ApprovalCoordinator(adapters, Mock(), Mock(), "plant")
                plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
                cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
                self.assertEqual(cert.standby_resources, ())
                with self.assertRaisesRegex(ValueError, "Partial dispatch|partial dispatch"):
                    coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
                self.assertFalse(self.server.uploads)

    def test_mcp_verify_plan_syncs_standby_siblings_for_plc_codegen(self):
        plc = self._plc(("M1", "M2", "M3"))
        _load_plc(self.server, IDLE_PROGRAM)
        adapters = replace(build_fake_bundle(), control=plc)
        adapters.telemetry.samples["M2"] = replace(adapters.telemetry.samples["M2"], state=OperationalState.RUNNING)
        coordinator = self._coordinator(adapters)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        runtime = Mock(coordinator=coordinator, plans={plan.plan_id: plan}, config=Mock(max_spindle_temp_c=78.0),
                       adapters=adapters)
        runtime.sync_snapshot.side_effect = lambda order_ids=None, resource_ids=None: sync_semantic_graph(
            "plant", adapters, order_ids=order_ids, resource_ids=resource_ids
        )
        mcp = McpRouter(runtime)
        cert = mcp._verify_plan(plan.plan_id, include_plc_codegen=True)
        self.assertEqual(cert.smt_status, "SAT")
        self.assertEqual(cert.counterexample["invariant"], "standby_stopped")


class PersistenceAndLockTests(unittest.TestCase):
    def setUp(self):
        self.shift = self.enterContext(snapshots_at_shift_start())
        root = Path(__file__).resolve().parents[2]
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=root / ".tmp")))

    def test_failed_dispatch_record_marks_rolled_back_not_stuck_dispatching(self):
        adapters = build_fake_bundle()
        ring0 = self.enterContext(RustRing0Bridge())
        history = ApprovalHistory(self.temp / "approvals.sqlite3")
        self.addCleanup(history.close)
        coordinator = ApprovalCoordinator(adapters, ring0, SagaWalStore(self.temp / "saga.sqlite3"), "plant", history=history)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)

        real_record = history.record

        def fail_dispatching(bridge, actor, action, entry):
            if action == "approval.dispatching":
                raise OSError("disk full")
            return real_record(bridge, actor, action, entry)

        with patch.object(history, "record", side_effect=fail_dispatching):
            with self.assertRaises(OSError):
                coordinator.decide(ticket.approval_id, True, "operator", "go")
        self.assertEqual(coordinator.get_ticket(ticket.approval_id).status, ApprovalStatus.ROLLED_BACK)
        with self.assertRaisesRegex(ValueError, "already resolved"):
            coordinator.decide(ticket.approval_id, True, "operator", "retry")

    def test_approval_history_rolls_back_sqlite_row_when_ring0_extend_fails(self):
        adapters = build_fake_bundle()
        ring0 = self.enterContext(RustRing0Bridge())
        history = ApprovalHistory(self.temp / "approvals.sqlite3")
        self.addCleanup(history.close)
        coordinator = ApprovalCoordinator(adapters, ring0, SagaWalStore(self.temp / "saga.sqlite3"), "plant", history=history)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))

        with patch.object(ring0, "extend_audit", side_effect=OSError("ring0 ipc broken")):
            with self.assertRaises(OSError):
                coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        # Subsequent stage must succeed without UNIQUE constraint failure on approval_events.seq.
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertEqual(ticket.status, ApprovalStatus.PENDING)
        self.assertTrue(ring0.verify_audit_chain())

    def test_on_resolved_runs_outside_coordinator_lock(self):
        adapters = build_fake_bundle()
        ring0 = self.enterContext(RustRing0Bridge())
        acquired = []

        def on_resolved(_ticket):
            result = []

            def probe():
                got = coordinator._lock.acquire(timeout=0.5)
                if got:
                    coordinator._lock.release()
                result.append(got)

            worker = Thread(target=probe)
            worker.start()
            worker.join(1.0)
            acquired.append(result == [True])

        coordinator = ApprovalCoordinator(adapters, ring0, SagaWalStore(self.temp / "saga.sqlite3"), "plant")
        coordinator.on_resolved = on_resolved
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))
        t1 = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, ttl_seconds=60)
        coordinator.decide(t1.approval_id, False, "operator", "no")
        clock = {"now": self.shift.timestamp()}
        with patch("iuos.engine.approval.time", side_effect=lambda: clock["now"]):
            t2 = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, ttl_seconds=10)
            clock["now"] += 20.0
            self.assertEqual(coordinator.get_ticket(t2.approval_id).status, ApprovalStatus.EXPIRED)
        self.assertEqual(acquired, [True, True])


class AdapterAndSolverEdgeCaseTests(unittest.TestCase):
    def test_erpnext_mes_write_readback_applies_resource_aliases(self):
        card = {"name": "JC-1", "work_order": "ORD-A", "operation": "cut", "status": "Open",
                "total_completed_qty": 0, "workstation": "mill", "modified": "2026-12-01 08:00:00",
                "custom_iuos_process_version": "v1"}

        def put(_, body):
            # Simulate ERPNext storing the native alias name even when written with canonical ID.
            card.update(workstation="mill", custom_iuos_process_version=body["custom_iuos_process_version"],
                        modified="2026-12-01 08:01:00")
            return {"data": dict(card)}

        http = test_adapters.MemoryHttp({
            ("GET", test_adapters.PING): {"message": "pong"},
            ("GET", test_adapters.CARDS): {"data": [card]},
            ("GET", test_adapters.CARDS + "/JC-1"): lambda *_: {"data": dict(card)},
            ("PUT", test_adapters.CARDS + "/JC-1"): put,
        })
        mes = ERPNextMesAdapter(test_adapters.ORIGIN, transport=http, resource_aliases={"mill": "erp-mill"})
        expected = mes.read_versions(("ORD-A",))
        record = ExecutionRecord("JC-1", "ORD-A", "cut", "scheduled", 0, "erp-mill", "v2")
        receipt = mes.write_executions((record,), expected)
        self.assertEqual(receipt.adapter, "execution")

    def test_frepple_refreshes_revision_after_removing_extra_resource_links(self):
        row1 = {"reference": "A1", "source": "ORD-A", "operation": "cut", "status": "approved", "quantity": "1",
                "startdate": "2026-12-01T08:00:00+00:00", "enddate": "2026-12-01T08:20:00+00:00",
                "resources": [{"resource": "M1", "quantity": 1}], "lastmodified": "rev-0"}
        row2 = {"reference": "A2", "source": "ORD-A", "operation": "inspect", "status": "approved", "quantity": "1",
                "startdate": "2026-12-01T08:20:00+00:00", "enddate": "2026-12-01T08:30:00+00:00",
                "resources": [{"resource": "M3", "quantity": 1}], "lastmodified": "rev-0"}
        rows = {"A1": deepcopy(row1), "A2": deepcopy(row2)}
        links = [{"id": 99, "operationplan": "A1", "resource": "OLD"}]
        revs = {"n": 0}

        def next_rev():
            revs["n"] += 1
            return f"rev-{revs['n']}"

        def dispatch(method, url, headers=None, json_body=None, timeout=10.0):
            from urllib.parse import unquote, urlsplit
            path = unquote(urlsplit(url).path)
            if path == test_adapters.APS + "operationplanresource/":
                return HttpResponse(200, json.dumps(list(links)).encode(), {})
            if method == "DELETE" and path == test_adapters.APS + "operationplanresource/99/":
                links.clear()
                rows["A1"]["lastmodified"] = next_rev()
                return HttpResponse(204, b"", {})
            if path == test_adapters.PLAN:
                return HttpResponse(200, json.dumps(list(rows.values())).encode(), {})
            if path.startswith(test_adapters.PLAN) and len(path) > len(test_adapters.PLAN):
                key = path[len(test_adapters.PLAN):].strip("/")
                if method == "GET":
                    return HttpResponse(200, json.dumps(rows[key]).encode(), {})
                if method == "PUT":
                    updated = deepcopy(json_body)
                    if key == "A2" and updated["resources"][0]["resource"] == "M2":
                        updated["resources"] = [{"resource": "WRONG", "quantity": 1}]
                    updated["lastmodified"] = next_rev()
                    rows[key] = updated
                    return HttpResponse(200, json.dumps(updated).encode(), {})
            raise AssertionError(f"Unexpected {method} {path}")

        http = test_adapters.MemoryHttp({})
        http.request = dispatch
        aps = FreppleApsAdapter(test_adapters.ORIGIN, transport=http)
        versions = aps.read_versions(("ORD-A",))
        a1 = ScheduleAllocation("A1", "ORD-A", "cut", ("M2",), "2026-12-01T08:00:00+00:00", "2026-12-01T08:20:00+00:00", 0, 20)
        a2 = ScheduleAllocation("A2", "ORD-A", "inspect", ("M2",), "2026-12-01T08:20:00+00:00", "2026-12-01T08:30:00+00:00", 20, 30)
        with self.assertRaises(ReadBackMismatchError) as failed:
            aps.write_allocations((a1, a2), versions)
        self.assertFalse(getattr(failed.exception, "recovery_required", False))
        self.assertEqual(rows["A1"]["resources"], [{"resource": "M1", "quantity": 1}])
        self.assertEqual(rows["A2"]["resources"], [{"resource": "M3", "quantity": 1}])

    def test_solver_validates_positive_finite_time_limit(self):
        with snapshots_at_shift_start():
            graph = sync_semantic_graph("plant", build_fake_bundle())
            for bad in (0, -1.0, float("nan"), float("inf")):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "time limit"):
                    solve_schedule(graph, ["ORD-A"], max_solve_seconds=bad)
            self.assertTrue(solve_schedule(graph, ["ORD-A"], max_solve_seconds=2.0).feasible)
