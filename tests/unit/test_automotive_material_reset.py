"""Restore seeded arrival times through the scoped ERPNext document interface."""

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from deploy.bootstrap import seed_stack
from deploy.bootstrap import reset_automotive_materials as material_reset
from deploy.bootstrap.reset_automotive_materials import reset_material_arrivals


SCENARIO = json.loads(seed_stack.DEFAULT_SCENARIO.read_text(encoding="utf-8"))
PLANT = SCENARIO["plant_namespace"]
SUPPLY_DOC = "IUOS Automotive Material Supply"


class AutomotiveMaterialResetTests(TestCase):
    def setUp(self):
        self.erp = Mock()
        self.docs = {
            row["id"]: {"name": row["id"], "plant_namespace": PLANT, "supply_id": row["id"],
                        "item_code": row["item"], "available_time": row["available_at"],
                        "quantity": row["quantity"], "source_doc": row["source_doc"], "modified": "rev-1"}
            for row in SCENARIO["materials"]["supplies"]
        }
        self.erp.list.side_effect = lambda *_: [{"name": key} for key in self.docs]
        self.erp.document.side_effect = self.document

    def document(self, method, kind, name, payload=None):
        self.assertEqual(kind, SUPPLY_DOC)
        if method == "PUT":
            if payload.get("modified") != self.docs[name]["modified"]:
                raise ValueError("stale document")
            self.docs[name].update(payload)
        else:
            self.assertEqual(method, "GET")
        return deepcopy(self.docs[name])

    def writes(self):
        return [entry.args for entry in self.erp.document.call_args_list if entry.args[0] == "PUT"]

    def test_resets_only_the_arrival_time_and_is_idempotent(self):
        row = self.docs["MAT-ASN-01"]
        row.update(available_time="8:51:00.123456", quantity=6, source_doc="operator-note")
        self.assertEqual(reset_material_arrivals(self.erp, SCENARIO), ("MAT-ASN-01",))
        self.assertEqual(self.writes(), [
            ("PUT", SUPPLY_DOC, "MAT-ASN-01", {"available_time": "08:10:00", "modified": "rev-1"})
        ])
        self.assertEqual((row["available_time"], row["quantity"], row["source_doc"]),
                         ("08:10:00", 6, "operator-note"))
        self.assertEqual(reset_material_arrivals(self.erp, SCENARIO), ())
        self.assertEqual(len(self.writes()), 1)

    def test_validates_all_target_records_before_writing(self):
        self.docs["MAT-OPEN-01"]["available_time"] = "07:50:00"
        self.docs["MAT-ASN-01"]["item_code"] = "other-item"
        with self.assertRaisesRegex(ValueError, "MAT-ASN-01.*item"):
            reset_material_arrivals(self.erp, SCENARIO)
        self.assertEqual(self.writes(), [])

    def test_rejects_a_legacy_spaced_link_before_erp_can_rewrite_it(self):
        self.docs["MAT-ASN-01"].update(item_code="PACK-STD ", available_time="08:51:00")
        with self.assertRaisesRegex(ValueError, "MAT-ASN-01.*item"):
            reset_material_arrivals(self.erp, SCENARIO)
        self.assertEqual(self.writes(), [])

    def test_reset_command_only_calls_the_erp_arrival_handler(self):
        root = seed_stack.ROOT
        with TemporaryDirectory(dir=root / ".tmp") as work:
            config = Path(work) / "iuos.toml"
            config.write_text(
                f'[runtime]\nplant_namespace = "{PLANT}"\nplanning_model = "automotive-sequence"\n'
                '[erpnext]\nbase_url = "http://localhost:38080"\n', encoding="utf-8"
            )
            with (
                patch.object(sys, "argv", ["seed_stack.py", "--reset-materials", "--config", str(config)]),
                patch.object(material_reset, "erp_client", return_value=self.erp) as login,
                patch.object(material_reset, "reset_material_arrivals", return_value=("MAT-ASN-01",)) as reset,
                patch.object(seed_stack, "bootstrap_automotive", side_effect=AssertionError("Seed is a different command")),
                redirect_stdout(StringIO()) as output,
            ):
                seed_stack.main()
        login.assert_called_once()
        reset.assert_called_once_with(self.erp, SCENARIO)
        self.assertIn("MAT-ASN-01", output.getvalue())
