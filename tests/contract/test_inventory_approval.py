"""Inventory revisions must invalidate a certificate even when remaining stock is feasible."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.adapters import build_native_adapters
from iuos.adapters.planning import planning_model
from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.mcp_server import McpRouter
from iuos.domain import sha256_hex
from iuos.domain.planning import MaterialDemand, MaterialSupply, TimePhasedMaterials
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.unit.test_erp_inventory import StockSite

ROOT = Path(__file__).resolve().parents[2]


class Stock:
    available = 3

    def read_snapshot(self, orders, processes, executions, shift_started_at, plant_timezone):
        materials = TimePhasedMaterials((MaterialDemand("ORD-A", "cut", "part", 1),),
                                        (MaterialSupply("receipt", "part", 0, self.available),))
        return materials, {"inventory:stock": sha256_hex(materials)}


class InventoryApproval(TestCase):
    def test_explicit_job_card_requires_inventory_before_startup_or_direct_construction(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp")))
        template = (ROOT / "iuos.toml.example").read_text(encoding="utf-8")
        for section in ("runtime", "erpnext"):
            with self.subTest(section=section, entry="startup"):
                path = root / "missing-stock.toml"
                path.write_text(template.replace(f"[{section}]", f'[{section}]\nexecution_source = "job_card"'),
                                encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "inventory"):
                    load_config(path)
            with self.subTest(section=section, entry="adapter"):
                config = {"runtime": {"plant_namespace": "scope", "planning_model": "discrete_job_shop"},
                          "erpnext": {"base_url": "http://erp"}, "frepple": {"base_url": "http://aps"}}
                config[section]["execution_source"] = "job_card"
                site = StockSite()
                with self.assertRaisesRegex(ValueError, "inventory"):
                    build_native_adapters(config, transport=site.http)
                self.assertFalse(site.http.calls)

    def test_scoped_job_card_profile_excludes_foreign_orders_and_keeps_legacy_implicit_profile(self):
        site = StockSite()
        site.jobs[1]["custom_iuos_plant_namespace"] = "foreign"
        config = {"runtime": {"plant_namespace": "scope"}, "erpnext": {"base_url": "http://erp"},
                  "frepple": {"base_url": "http://aps"}}
        self.assertIsNone(build_native_adapters(config, transport=site.http).inventory)
        config["runtime"]["execution_source"] = "job_card"
        config["inventory"] = {"source_warehouses": ["source"], "wip_warehouse": "work"}
        config["resource_aliases"] = {"scope:machine": "machine"}
        ports = build_native_adapters(config, transport=site.http)
        self.assertEqual([row.order_id for row in ports.order.read_orders()], ["one"])

    def test_reject_mixed_sources_at_startup(self):
        for settings in ({"execution_source": "dispatch"}, {"execution_sources": ["dispatch", "job_card"]},
                         {"planning_model": "flow_sequence", "execution_source": "job_card"}):
            with self.assertRaisesRegex(ValueError, "execution_source"):
                planning_model(settings)
        with self.assertRaisesRegex(ValueError, "execution_source"):
            planning_model({"execution_source": "job_card"}, {"erpnext": {"execution_source": "dispatch"}})

    def test_revision_changed_before_stage_or_decision(self):
        self.enterContext(snapshots_at_shift_start())
        stock = Stock()
        ports = replace(build_fake_bundle(), inventory=stock)
        state = Path(self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp")))
        config = replace(load_config(ROOT / "iuos.toml.example"), state_dir=state, timezone="UTC")
        runtime = build_runtime(config, adapters=ports)
        self.addCleanup(runtime.close)
        router = McpRouter(runtime)
        plan = router._plan_schedule(order_ids=["ORD-A"])
        cert = router._verify_plan(plan.plan_id)
        self.assertTrue(cert.verified, cert.counterexample)
        ticket = runtime.coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        stock.available -= 1
        with self.assertRaisesRegex(ValueError, "source_revision|inventory:stock"):
            runtime.coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        result = runtime.coordinator.decide(ticket.approval_id, True, "planner")
        self.assertEqual(result.status, "rolled_back")
        self.assertIn("source_revision", result.decision_note)
        self.assertFalse(ports.schedule.read_allocations())
        self.assertFalse(ports.execution.read_executions())
