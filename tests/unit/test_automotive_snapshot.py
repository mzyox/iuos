"""Check the kernel's native automotive snapshot boundary and credential resolution."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deploy.bootstrap.seed_automotive import bootstrap_automotive
from iuos.adapters.planning import ShiftSource, planning_model, planning_source
from iuos.adapters.shift_snapshot import read_shift_snapshot
from tests.fakes.industrial import build_fake_bundle
from tests.unit.test_automotive_erp_seed import MATERIALS


class AutomotiveSnapshotTests(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[2]
        self.template = json.loads((root / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
        self.config = {
            "runtime": {"plant_namespace": self.template["plant_namespace"]},
            "erpnext": {"base_url": "http://erp.test", "api_key_env": "ERP_KEY", "api_secret_env": "ERP_SECRET"},
            "frepple": {"base_url": "http://aps.test", "username_env": "APS_USER", "password_env": "APS_PASS"},
        }
        self.credentials = {"ERP_KEY": "saved-key", "ERP_SECRET": "saved-secret", "APS_PASS": "saved-pass"}
        inputs = ("orders", "vehicles", "horizon_s", "transport_s", "buffers", "paint_run",
                  "assembly_windows", "paint_intake", "date", "shift_start", "timezone")
        erp = {field: deepcopy(self.template[field]) for field in inputs}
        aps = {field: deepcopy(self.template[field]) for field in ("lines", "setup")}
        self.erp = self.enterContext(patch("iuos.adapters.shift_snapshot.read_shift_erp", return_value=erp))
        self.aps = self.enterContext(patch("iuos.adapters.shift_snapshot.read_shift_frepple", return_value=aps))

    def test_combines_current_inputs_from_erp_and_aps(self):
        self.erp.return_value["orders"][0]["due_s"] += 60
        self.erp.return_value["shift_start"] = "09:00:00"
        self.aps.return_value["lines"]["W1"]["cycle_s"] += 10
        plant = self.template["plant_namespace"]

        with patch.dict("os.environ", {"ERP_KEY": "live-key", "ERP_SECRET": "", "APS_USER": "live-user"}, clear=True):
            snapshot = read_shift_snapshot(self.config, self.credentials, plant)

        self.erp.assert_called_once_with(self.config["erpnext"], {
            "base_url": "http://erp.test", "api_key": "live-key", "api_secret": "saved-secret",
        }, {"plant_namespace": plant})
        self.aps.assert_called_once_with({
            "base_url": "http://aps.test", "username": "live-user", "password": "saved-pass",
        }, {"plant_namespace": plant})
        expected = {"plant_namespace": plant, "planning_model": "automotive-sequence",
                    **self.erp.return_value, **self.aps.return_value}
        self.assertEqual(snapshot, expected)

    def test_rejects_missing_aps_setup_matrix(self):
        del self.aps.return_value["setup"]["P"]

        with self.assertRaisesRegex(ValueError, "Missing frePPle shift setup matrices.*P"):
            read_shift_snapshot(self.config, self.credentials, self.template["plant_namespace"])

    def test_accepts_line_ids_from_frepple(self):
        lines = self.aps.return_value["lines"]
        lines["Replacement"] = lines.pop("W1")
        snapshot = read_shift_snapshot(self.config, self.credentials, self.template["plant_namespace"])
        self.assertEqual(set(snapshot["lines"]), set(lines))

    def test_seed_checks_configured_materials_and_export_copies_live_arrivals(self):
        scenario = {**self.template, "materials": deepcopy(MATERIALS)}
        erp_materials = self.erp.return_value["materials"] = deepcopy(MATERIALS)
        shipment = erp_materials["supplies"][1]
        shipment.update(available_at="08:41:00", available_s=2460)
        with (TemporaryDirectory() as directory,
              patch("deploy.bootstrap.seed_config.rebuild_resource_hierarchy") as refresh,
              patch("deploy.bootstrap.seed_automotive_erp.seed_automotive_erp"),
              patch("deploy.bootstrap.seed_automotive_frepple.seed_automotive_frepple")):
            output = Path(directory) / "scenario.json"
            profile = {"erpnext": {}, "frepple": {}}
            with self.assertRaisesRegex(ValueError, "native read-back: materials"):
                bootstrap_automotive(self.config, profile, scenario, output, seed=True)
            self.assertFalse(output.exists())
            refresh.assert_called_once_with(self.config.get("runtime", {}).get("compose_project"))
            bootstrap_automotive(self.config, profile, {"plant_namespace": scenario["plant_namespace"]},
                                 output, seed=False)
            actual = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(actual["materials"]["supplies"][1]["available_s"], 2460)
        self.assertEqual(actual["materials"]["supplies"][1]["source_doc"], "ASN-PACK-01")

    def test_legacy_profile_and_native_strategy_share_adapter_contract(self):
        self.assertEqual(planning_model({"automotive_scenario": "legacy.json"}), "automotive-sequence")
        for model in ("automotive-sequence", "flow_sequence"):
            profile = planning_model({"planning_model": model})
            source = planning_source(profile, self.config, self.credentials, self.template["plant_namespace"],
                                     build_fake_bundle(), default=lambda: None)
            self.assertIsInstance(source, ShiftSource)
            self.assertEqual(source.read()["vehicles"], self.template["vehicles"])
        for model in ("machining", "discrete_job_shop"):
            self.assertEqual(planning_model({"planning_model": model}), model)
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            planning_model({"planning_model": "missing-strategy"})
