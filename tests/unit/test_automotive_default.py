"""Exercise the default seed and read-only export entry points."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = ROOT / "deploy/bootstrap"
with patch.object(sys, "path", [str(BOOTSTRAP), *sys.path]):
    import seed_stack


class AutomotiveDefaultTests(TestCase):
    def test_default_seed_loads_complete_automotive_data_without_hardware(self):
        with (
            patch.object(sys, "argv", ["seed_stack.py", "--seed-scenario", "--config",
                                      str(ROOT / "iuos.toml.example")]),
            patch.object(seed_stack, "bootstrap_automotive", create=True) as prepare,
            patch.object(seed_stack, "find_compiler",
                         side_effect=AssertionError("Default data seeding must run without a PLC toolchain")),
            redirect_stdout(StringIO()),
        ):
            seed_stack.main()

        scenario = prepare.call_args.args[2]
        self.assertEqual(scenario["planning_model"], "automotive-sequence")
        self.assertEqual(scenario["timezone"], "Asia/Shanghai")
        self.assertEqual([o["quantity"] for o in scenario["orders"]], [4, 5, 5, 4])
        self.assertEqual(len(scenario["vehicles"]), 18)
        self.assertEqual(sum(v["initial"] != "raw" for v in scenario["vehicles"]), 4)
        self.assertEqual(set(scenario["lines"]), {"W1", "W2", "P", "A"})
        self.assertEqual(scenario["setup"]["P"]["black"]["white"], {"seconds": 120, "cost": 26})
        self.assertTrue(prepare.call_args.kwargs["seed"])

    def test_native_export_uses_read_only_path(self):
        path = ROOT / ".tmp/native/automotive-roundtrip-test.json"
        with (
            patch.object(sys, "argv", ["seed_stack.py", "--export-scenario", str(path), "--config",
                                      str(ROOT / "iuos.toml.example")]),
            patch.object(seed_stack, "DEFAULT_SCENARIO", path.with_suffix(".missing")),
            patch.object(seed_stack, "bootstrap_automotive", create=True) as prepare,
            redirect_stdout(StringIO()),
        ):
            seed_stack.main()

        self.assertFalse(prepare.call_args.kwargs["seed"])
        self.assertEqual(prepare.call_args.args[3], path)
        self.assertEqual(prepare.call_args.args[2], {"plant_namespace": "plant.default.automotive"})

    def test_explicit_machining_seed_still_configures_lab_hardware(self):
        with TemporaryDirectory(dir=ROOT / ".tmp") as scratch, redirect_stdout(StringIO()):
            temp = Path(scratch)
            config = ROOT / "iuos.toml.example"
            fixture = ROOT / "deploy/scenarios/sample_shift.json"
            with (
                patch.object(sys, "argv", ["seed_stack.py", "--seed-scenario", str(fixture), "--config", str(config)]),
                patch.object(seed_stack, "NATIVE", temp),
                patch.object(seed_stack, "find_compiler", return_value=temp),
                patch.object(seed_stack, "seed_erp", return_value={"SHIFT-301": "WO-1"}),
                patch.object(seed_stack, "seed_frepple"),
                patch.object(seed_stack, "seed_plc") as plc,
                patch.object(seed_stack, "seed_fuxa") as fuxa,
            ):
                seed_stack.main()
            saved = json.loads((temp / "connections.json").read_text(encoding="utf-8"))

        self.assertTrue(plc.call_args.kwargs["run_lab"])
        self.assertEqual(fuxa.call_args.args[1]["resources"][0]["resource_id"], "mill-east")
        self.assertEqual(saved["erpnext"]["work_orders"], ["WO-1"])

