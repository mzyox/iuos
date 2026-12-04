"""Exercise the portable five-station profile without credentials or live writes."""

from datetime import UTC, datetime
import tomllib
from unittest import TestCase

from deploy.bootstrap import battery_ot_profile as battery
from deploy.bootstrap import seed_ot_profile as discrete


class BatteryProfileContract(TestCase):
    def test_reuses_validation_credentials_with_isolated_points_and_state(self):
        source = discrete.ROOT / "iuos.toml"
        anchor = datetime(2026, 12, 3, tzinfo=UTC)
        config = {"runtime": {"compose_project": "iuos-auto-validation", "port": 8000,
                              "ring0_dll": ".tmp/rust-target/release/iuos_ring0.dll", "max_spindle_temp_c": 78},
                  "erpnext": {"base_url": "http://127.0.0.1:38080"},
                  "frepple": {"base_url": "http://127.0.0.1:38085"}}
        raw = battery.settings(source, config, anchor)
        self.assertEqual(raw["runtime"]["plant_namespace"], "plant.default.battery")
        self.assertEqual(raw["runtime"]["shift_started_at"], anchor.isoformat())
        self.assertEqual((battery.PROFILE.parent / raw["runtime"]["state_dir"]).resolve(),
                         source.parent / ".tmp/state/battery-ot")
        ids = {row["resource_id"] for row in battery.SCENARIO["resources"]}
        self.assertEqual(set(raw["resource_aliases"].values()), ids)
        self.assertEqual(set(raw["openplc"]["resource_ids"]), set(raw["resource_aliases"]))
        self.assertEqual(raw["openplc"]["register_count"], 20)
        self.assertEqual(raw["openplc"]["modbus_port"], 31502)
        self.assertEqual(raw["inventory"]["source_warehouses"], ["B5-raw - IUOS"])
        self.assertEqual(raw["inventory"]["wip_warehouse"], "B5-wip - IUOS")
        self.assertEqual({raw[k]["base_url"] for k in ("erpnext", "frepple", "fuxa", "openplc")},
                         {"http://127.0.0.1:38080", "http://127.0.0.1:38085", discrete.FUXA, discrete.PLC})
        self.assertEqual(tomllib.loads(discrete._toml(raw)), raw)
