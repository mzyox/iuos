"""The validation fixture may own only isolated FUXA-internal tags."""

from unittest import TestCase

from tests.integration.automotive_scada import device_config, validate_unused


class AutomotiveScadaFixtureTests(TestCase):
    def test_fixture_has_no_external_fieldbus_or_script_bindings(self):
        row = device_config("plant.fixture", "W-2", "run01")
        self.assertEqual(row["type"], "FuxaServer")
        self.assertEqual(row["name"], "plant.fixture:W-2")
        self.assertFalse(row["property"])
        self.assertEqual({r["name"] for r in row["tags"].values()},
                         {"state","spindle_temp_c","alarm_code","power_kw"})
        for tag in row["tags"].values():
            self.assertEqual(set(tag), {"id","name","type","init"})
        with self.assertRaisesRegex(ValueError, "already"):
            validate_unused({row["id"]: row}, device_config("plant.fixture","W-2","run02"))
