"""Regression tests for off-shift calendars, mid-write WAL recovery, and industrial.ps1."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from iuos.adapters import FreppleApsAdapter, HttpResponse
from iuos.domain import ApprovalStatus, OperationalState, SagaStatus, ScheduledOperation, WorkOrder
from iuos.engine import ApprovalCoordinator, ApprovalHistory, SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.ring0 import RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.unit.test_adapters import APS, MemoryHttp, ORIGIN, PLAN
from tests.unit.test_audit_bug_fixes import _make_frepple


class OffShiftCalendarTests(unittest.TestCase):
    def test_frepple_calendar_off_shift_blocks_cpsat_and_z3(self):
        with snapshots_at_shift_start() as shift:
            http = MemoryHttp({
                ("GET", APS + "resource/"): [
                    {"name": "M1", "category": "cutting", "available": "short_shift", "maximum": 1, "capabilities": "precision"},
                    {"name": "M3", "category": "inspection", "maximum": 1, "capabilities": "measure"},
                ],
                ("GET", APS + "resourceskill/"): [],
                ("GET", APS + "calendar/"): [{"name": "short_shift", "defaultvalue": "0"}],
                ("GET", APS + "calendarbucket/"): [{
                    "calendar": "short_shift", "priority": 1, "value": "1",
                    "starttime": "08:00:00", "endtime": "08:10:00",
                }],
            })
            aps = FreppleApsAdapter(ORIGIN, transport=http)
            fake_dt = type("FixedDatetime", (datetime,), {"now": classmethod(lambda cls, tz=None: shift.astimezone(tz) if tz else shift)})
            with patch("iuos.adapters._frepple_resources.datetime", fake_dt):
                resources = {r.resource_id: r for r in aps.read_resources()}

            self.assertEqual(resources["M1"].state, OperationalState.IDLE)
            self.assertTrue(resources["M1"].unavailable_windows)

            adapters = build_fake_bundle()
            adapters.schedule.resources = resources
            graph = sync_semantic_graph("plant", adapters)

            # Operation 'cut' takes 20 min, so it cannot fit inside M1's 08:00-08:10 window.
            infeasible = solve_schedule(graph, ["ORD-A"])
            self.assertFalse(infeasible.feasible)

            # A candidate plan crossing the 08:10 off-shift boundary (08:03-08:23) must be rejected by Z3.
            crossing = replace(
                infeasible, feasible=True,
                operations=(
                    ScheduledOperation("ORD-A", "cut", ("M1",), (shift + timedelta(minutes=3)).isoformat(),
                                       (shift + timedelta(minutes=23)).isoformat(), 3, 23, 20),
                    ScheduledOperation("ORD-A", "inspect", ("M3",), (shift + timedelta(minutes=23)).isoformat(),
                                       (shift + timedelta(minutes=33)).isoformat(), 23, 33, 10),
                ),
            )
            cert = verify_plan(crossing, graph)
            self.assertEqual(cert.smt_status, "SAT")
            self.assertEqual(cert.counterexample["invariant"], "resource_available")
            self.assertEqual(cert.counterexample["resource_id"], "M1")
            self.assertIn("unavailable_window", cert.counterexample)

            # An operation finishing within 08:00-08:10 (10 min) must still be feasible and verified.
            short_proc = replace(adapters.process.processes["PROC-A"], operations=(
                replace(adapters.process.processes["PROC-A"].operations[0], duration_min=10),
                adapters.process.processes["PROC-A"].operations[1],
            ))
            adapters.process.processes["PROC-A"] = short_proc
            short_graph = sync_semantic_graph("plant", adapters)
            short_plan = solve_schedule(short_graph, ["ORD-A"], approval_lead_seconds=0)
            self.assertTrue(short_plan.feasible)
            self.assertTrue(verify_plan(short_plan, short_graph).verified)


class MidWriteCrashRecoveryTests(unittest.TestCase):
    def test_mid_write_crash_persists_pre_write_backup_and_recovers_after_restart(self):
        with snapshots_at_shift_start():
            root = Path(__file__).resolve().parents[2]
            temp = Path(self.enterContext(TemporaryDirectory(dir=root / ".tmp")))
            wal_path = temp / "saga_wal.sqlite3"
            fake = build_fake_bundle()
            rows = {}
            aps, _ = _make_frepple(rows)
            aps.read_resources = fake.schedule.read_resources
            adapters = replace(fake, schedule=aps)

            wal = SagaWalStore(wal_path)
            ring1 = self.enterContext(RustRing0Bridge())
            hist1 = ApprovalHistory(wal_path)
            coordinator = ApprovalCoordinator(adapters, ring1, wal, "plant", history=hist1)
            graph = sync_semantic_graph("plant", adapters)
            plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
            cert = coordinator.register_cert(verify_plan(plan, graph))
            ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, reason="crash test")

            # Simulate process crash AFTER frePPLe persisted the POST, BEFORE write_allocations returns a receipt.
            real_write = aps.write_allocations

            def crash_after_remote_write(allocations, expected_versions):
                real_write(allocations, expected_versions)
                raise SystemExit("simulated abrupt kill after remote write")

            with patch.object(aps, "write_allocations", side_effect=crash_after_remote_write):
                with self.assertRaises(SystemExit):
                    coordinator.decide(ticket.approval_id, True, "operator", "go")
            hist1.close()

            self.assertTrue(rows, "remote frePPLe record was written before crash")
            tx_id = f"saga-{ticket.approval_id}"
            crashed_tx = wal.get_transaction(tx_id)
            self.assertEqual(crashed_tx.steps[0].status, SagaStatus.RUNNING)
            self.assertIsNotNone(crashed_tx.steps[0].receipt)
            self.assertEqual(crashed_tx.steps[0].receipt.after_versions, {})

            # Simulate kernel restart: interrupted ticket becomes RECOVERY_REQUIRED and recovers cleanly.
            ring2 = self.enterContext(RustRing0Bridge())
            hist2 = ApprovalHistory(wal_path)
            self.addCleanup(hist2.close)
            restarted = ApprovalCoordinator(adapters, ring2, wal, "plant", history=hist2)
            self.assertEqual(restarted.get_ticket(ticket.approval_id).status, ApprovalStatus.RECOVERY_REQUIRED)
            recovery = restarted.stage_recovery(tx_id, reason="clean crashed write", reconcile_records=True)
            self.assertIn("schedule", recovery.record_reconciliation)
            recovered = restarted.decide(recovery.approval_id, True, "operator", "reconcile")
            self.assertEqual(recovered.status, ApprovalStatus.ROLLED_BACK)
            self.assertFalse(rows, "leftover frePPLe record must be deleted after recovery")
            self.assertEqual(wal.get_transaction(tx_id).status, SagaStatus.ROLLED_BACK)


class IndustrialScriptTests(unittest.TestCase):
    def _run_script(self, existing_rows, services, runtime=""):
        root = Path(__file__).resolve().parents[2]
        temp = Path(self.enterContext(TemporaryDirectory(dir=root / ".tmp")))
        log = temp / "docker.log"
        runner = temp / "run_industrial.ps1"
        config = temp / "iuos.toml"
        config.write_text("[runtime]\n" + runtime, encoding="utf-8")
        runner.write_text(
            f"$global:LogPath = '{log}'\n"
            "function global:docker {\n"
            "  Add-Content -Path $global:LogPath -Value ($args -join ' ')\n"
            "  $global:LASTEXITCODE = 0\n"
            "  if ($args[0] -eq 'info') { return '27.0.0' }\n"
            "  if ($args[0] -eq 'ps') {\n"
            + "".join(f"    Write-Output '{row}'\n" for row in existing_rows)
            + "    return\n  }\n"
            "  if ($args[0] -eq 'compose' -and ($args -contains '--services')) {\n"
            + "".join(f"    Write-Output '{svc}'\n" for svc in services)
            + "    return\n  }\n"
            "}\n"
            f"& '{root / 'scripts/industrial.ps1'}' -Action Start -Config '{config}'\n",
            encoding="utf-8",
        )
        env = {**os.environ, "IUOS_NATIVE_COMPOSE_PROJECT": "testproj"}
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
            cwd=root, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return log.read_text(encoding="utf-8").splitlines()

    def test_start_recreates_missing_containers_when_partial_project_exists(self):
        calls = self._run_script(
            ["cid1|com.docker.compose.project=testproj,com.docker.compose.service=erpnext|running"],
            ["erpnext", "erpnext-init", "frepple", "fuxa", "openplc"],
        )
        self.assertTrue(any("compose" in c and "up -d --no-recreate" in c for c in calls), calls)
        self.assertFalse(any(c.startswith("start ") for c in calls), calls)

    def test_start_only_starts_stopped_containers_when_all_services_present(self):
        calls = self._run_script(
            [
                "cid1|com.docker.compose.project=testproj,com.docker.compose.service=erpnext|running",
                "cid2|com.docker.compose.project=testproj,com.docker.compose.service=frepple|exited",
            ],
            ["erpnext", "erpnext-init", "frepple"],
        )
        self.assertIn("start cid2", calls)
        self.assertTrue(any("config --no-interpolate --services" in c for c in calls), calls)
        self.assertFalse(any("up -d" in c for c in calls), calls)

    def test_automotive_start_limits_compose_to_planning_services(self):
        calls = self._run_script([], [], 'planning_model = "automotive-sequence"\ncompose_project = "automotive"\n')
        startup = next(call for call in calls if "up -d" in call)
        self.assertIn("--project-name automotive", startup)
        self.assertTrue(startup.endswith("erpnext erpnext-worker frepple"), calls)
