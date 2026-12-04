"""Isolated real applications, approved dispatch and independently read plant baselines."""

from dataclasses import replace
from datetime import UTC, datetime
import os
from pathlib import Path
from time import perf_counter
from unittest import TestCase

from deploy.bootstrap import seed_discrete
from deploy.bootstrap.seed_config import load_seed_config
from iuos.adapters._openplc_program import program_version
from iuos.adapters.shift_erp import erp_client
from iuos.app.config import load_config
from iuos.engine.st_codegen import prove_st_interlocks, split_plc_programs
from tests.integration.test_native_stack_e2e import NativeStackE2E


class NativeOtFixture(TestCase):
    def setUp(self):
        from deploy.bootstrap import seed_ot
        self.seed = seed_ot
        root = Path(__file__).resolve().parents[2]
        path = Path(os.environ.get("IUOS_OT_CONFIG", root / ".tmp/native/automotive-check/ot.toml"))
        self.config_path = path
        raw, credentials = load_seed_config(path)
        config = load_config(path)
        project = raw["runtime"]["compose_project"]
        self.assertEqual((project, config.plant_namespace), ("iuos-auto-validation", seed_discrete.PLANT))
        self.assertEqual(raw["openplc"]["base_url"], "https://127.0.0.1:38443")
        self.assertEqual(raw["fuxa"]["base_url"], "http://127.0.0.1:38881")
        self.anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        raw["runtime"]["shift_started_at"] = self.anchor.isoformat()
        self.erp = erp_client(raw["erpnext"], credentials["erpnext"])
        self.addCleanup(seed_ot.reset_plant, self.erp, credentials["frepple"])
        self.data = seed_ot.seed_plant(self.erp, credentials["frepple"], project, self.anchor)
        seed_discrete.receipt(self.erp, self.data)
        self.driver = NativeStackE2E()
        self.driver.config_override = replace(config, raw_config=raw)
        self.addCleanup(self.driver.doCleanups)
        self.driver.setUp()
        self.tool, self.runtime = self.driver._tool, self.driver.runtime
        self.ports, self.wal = self.runtime.adapters, self.runtime.wal_store
        self.control, self.fuxa = self.ports.control, self.ports.telemetry
        self.ids = tuple(sorted(self.data["resources"]))
        self.orders = self.data["orders"]
        self.seed.check_points(self.fuxa, self.control)
        self.baseline = self.project()
        self.assertEqual(self.baseline[2], "RUNNING")
        self.assertTrue(self.baseline[3])
        self.assertFalse(any(self.baseline[3].values()))
        self.addCleanup(self.restore_plc)
        self.original = self.rows()

    def project(self):
        client = self.control._program
        headers = client.authenticate()
        source, package = client.snapshot(headers)
        rows = self.control.read_control()
        self.assertEqual({row.resource_id for row in rows}, set(self.ids))
        version = program_version(source, package)
        for row in rows:
            self.assertEqual((row.program_version, set(row.project_resources)), (version, set(self.ids)))
            self.assertEqual(row.registers, rows[0].registers)
        return source, package, client.status(headers), dict(rows[0].registers)

    def restore_plc(self):
        self.seed.seed_points()
        self.assertEqual(self.project(), self.baseline)

    def rows(self):
        return ({row.allocation_id: row for row in self.ports.schedule.read_allocations(self.orders)},
                {row.execution_id: row for row in self.ports.execution.read_executions(self.orders)})

    def stage(self, *, plc=True, **args):
        plan = self.tool("iuos_plan_schedule", **args)
        self.assertTrue(plan["feasible"], plan.get("infeasibility_explanation"))
        proof = self.tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=plc)
        self.assertTrue(proof["verified"], proof.get("counterexample"))
        self.assertEqual(proof["smt_status"], "UNSAT")
        self.assertTrue(proof["materials"])
        if plc:
            self.assertTrue(proof["st_interlocks_proved"])
            for rid, program in split_plc_programs(proof["structured_text"], self.ids):
                self.assertEqual(prove_st_interlocks(program, require_stopped=rid in proof["standby_resources"]),
                                 (True, None))
        pending = self.tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        self.assertEqual(pending["status"], "pending")
        return pending["approval_id"], plan, proof

    def state(self):
        start = perf_counter()
        _, state = self.driver._request("GET", "/api/v1/state")
        elapsed = perf_counter() - start
        self.assertFalse(state["snapshot_cached"])
        return state, elapsed

    def check_wal(self, ticket, statuses):
        tx = self.wal.get_transaction("saga-" + ticket)
        self.assertEqual(tuple(step.adapter for step in tx.steps), ("schedule", "execution", "control"))
        self.assertEqual(tuple(step.status.value for step in tx.steps), statuses)
        return tx
