"""Test automotive ERPNext seeding at the Frappe REST boundary."""

from copy import deepcopy
from datetime import UTC, datetime
from importlib import import_module
from importlib.util import find_spec
import json
import unittest
from unittest.mock import patch

from deploy.bootstrap.seed_stack import erp_path
from iuos.adapters._frappe import FrappeClient
from tests.unit.test_adapters import MemoryHttp


SCENARIO = {
    "plant_namespace": "plant.test.automotive",
    "date": "2026-12-02",
    "shift_start": "08:00:00",
    "timezone": "Asia/Shanghai",
    "orders": [{"id": "SO-01", "quantity": 2, "due_s": 2100}],
    "vehicles": [
        {"id": "V01", "order": "SO-01", "model": "A", "body": "GA",
         "color": "white", "options": ["sunroof"], "initial": "painted"},
        {"id": "V02", "order": "SO-01", "model": "B", "body": "GB",
         "color": "blue", "options": [], "initial": "white"},
    ],
    "horizon_s": 5400,
    "transport_s": {"WP": 90, "PA": 75},
    "buffers": {"WP": {"capacity": 4}, "PA": {"capacity": 5}},
    "paint_run": {"minimum": 2, "maximum": 4},
    "assembly_windows": [{"option": "sunroof", "window": 5, "limit": 2}],
    "paint_intake": {"window_s": 600, "limit": 5},
}
ANCHOR = datetime(2026, 12, 2, tzinfo=UTC)
RULES = "IUOS Automotive Planning Rules"
MATERIAL_REQUIREMENT = "IUOS Automotive Material Requirement"
MATERIAL_SUPPLY = "IUOS Automotive Material Supply"
MATERIALS = {
    "requirements": [{"option": "battery", "item": "PACK-STD", "quantity": 1,
                      "stage": "A", "consume_at": "start"}],
    "supplies": [
        {"id": "MAT-OPEN-01", "item": "PACK-STD", "quantity": 2, "available_at": "08:00:00",
         "available_s": 0, "source_doc": "OPEN-SHIFT-01"},
        {"id": "MAT-ASN-01", "item": "PACK-STD", "quantity": 3, "available_at": "08:10:00",
         "available_s": 600, "source_doc": "ASN-PACK-01"},
    ],
}


class AutomotiveErpTests(unittest.TestCase):
    def setUp(self):
        target = "deploy.bootstrap.seed_automotive_erp"
        self.assertIsNotNone(find_spec(target), "The automotive ERP seeder is missing")
        self.seed = import_module(target)
        self.routes = {}
        self.docs = {}
        for kind in ("Company", "DocType", "Client Script", "Custom Field", "Item", "Customer", "Price List",
                     "Warehouse", "Sales Order", RULES):
            self.register_resource(kind)
        self.http = FrappeClient("https://erp.test", "", "", "erp.test", MemoryHttp(self.routes))
        self.enterContext(patch.object(self.seed, "_client", return_value=self.http))

    def register_resource(self, kind):
        path = f"/api/resource/{kind}"
        records = self.docs[kind] = {}

        def find(query, body):
            filters = json.loads(query["filters"][0])
            return {"data": [
                {key: row.get(key) for key in json.loads(query["fields"][0])} for row in records.values()
                if all(operator == "=" and row.get(field) == value for field, operator, value in filters)
            ]}

        def create(query, body):
            name = body.get("name") or f"{kind}-{len(records) + 1}"
            row = records[name] = {**deepcopy(body), "name": name, "docstatus": 0}
            if kind == "Sales Order":
                row["total_qty"] = sum(item["qty"] for item in row["items"])
            self.routes["GET", f"{path}/{name}"] = lambda query, body: {"data": row}

            def update(query, body):
                row.update(deepcopy(body))
                return {"data": row}

            self.routes["PUT", f"{path}/{name}"] = update
            return {"data": row}

        self.routes["GET", path] = find
        self.routes["POST", path] = create

    def seed_shift(self, scenario=SCENARIO):
        return self.seed.seed_automotive_erp({}, {}, scenario, ANCHOR)

    def read_shift(self):
        return self.seed.read_automotive_erp({}, {}, {"plant_namespace": "plant.test.automotive"})

    def material_item_field(self, kind):
        return next(field for field in self.docs["DocType"][kind]["fields"] if field["fieldname"] == "item_code")

    def test_mixed_sales_order_preserves_both_vehicle_profiles_and_opening_buffers(self):
        order_ids = self.seed_shift()
        self.assertEqual(order_ids, {"SO-01": "Sales Order-1"})
        order = self.docs["Sales Order"]["Sales Order-1"]
        self.assertEqual(order["delivery_date"], "2026-12-02")
        self.assertEqual([item["qty"] for item in order["items"]], [1, 1])
        self.assertNotEqual(order["items"][0]["item_code"], order["items"][1]["item_code"])
        self.assertEqual([item["custom_iuos_opening_buffer"] for item in order["items"]], ["PA", "WP"])
        self.assertEqual(self.read_shift(), {key: value for key, value in SCENARIO.items()
                                            if key != "plant_namespace"})

    def test_shift_numbers_reject_fractional_and_boolean_values(self):
        self.seed_shift()
        rules = next(iter(self.docs[RULES].values()))
        order = next(iter(self.docs["Sales Order"].values()))
        window = rules["assembly_windows"][0]
        for row, field in ((order, "custom_iuos_due_s"), (order, "total_qty"), (order["items"][0], "qty"),
                           (rules, "horizon_s"), (window, "window_size"), (window, "option_limit"),
                           (rules["opening_buffer_events"][0], "event_at_s")):
            for value in (1.5, "1.00000000000000001", True, False, "NaN", "Infinity", None):
                with self.subTest(field=field, value=value), patch.dict(row, {field: value}):
                    with self.assertRaises(ValueError):
                        self.read_shift()

    def test_shift_numbers_preserve_whole_values_and_signed_deadlines(self):
        self.seed_shift()
        rules = next(iter(self.docs[RULES].values()))
        order = next(iter(self.docs["Sales Order"].values()))
        order.update(total_qty="2.0", custom_iuos_due_s="-20.00")
        order["items"][0]["qty"] = "1.0"
        rules["horizon_s"] = 5400.0
        rules["assembly_windows"][0].update(window_size="5", option_limit="2.0")
        result = self.read_shift()
        self.assertEqual(result["orders"], [dict(id="SO-01", quantity=2, due_s=-20)])
        self.assertEqual(result["assembly_windows"], SCENARIO["assembly_windows"])
        self.assertIs(type(result["horizon_s"]), int)

    def test_missing_calendar_is_reported_and_seed_backfills_existing_rules(self):
        self.seed_shift()
        rules = next(iter(self.docs[RULES].values()))
        del rules["custom_iuos_shift_start"]
        with self.assertRaisesRegex(ValueError, "is missing custom_iuos_shift_start"):
            self.read_shift()
        self.seed_shift()
        self.assertEqual(self.read_shift()["shift_start"], "08:00:00")
        self.assertEqual(len(self.docs[RULES]), 1)

    def test_reseed_updates_the_desk_action_on_the_existing_custom_form(self):
        self.seed_shift()
        script, = self.docs["Client Script"].values()
        self.assertEqual((script["dt"], script["view"], script["enabled"]), ("IUOS Dispatch Execution", "Form", 1))
        self.assertIn("iuos_mes.api.transition", script["script"])
        script.update(enabled=0, modified="revision", script="outdated")
        self.seed_shift()
        self.assertEqual(len(self.docs["Client Script"]), 1)
        self.assertEqual(script["enabled"], 1)
        self.assertIn("iuos_mes.api.transition", script["script"])

    def test_readback_reports_native_edits_and_reseed_detects_conflict(self):
        self.seed_shift()
        self.assertEqual(self.seed_shift(), {"SO-01": "Sales Order-1"})
        self.assertEqual(len(self.docs["Sales Order"]), 1)
        order = self.docs["Sales Order"]["Sales Order-1"]
        order["items"][1]["custom_iuos_paint_color"] = "black"
        next(iter(self.docs[RULES].values()))["wp_capacity"] = 3
        next(iter(self.docs[RULES].values()))["custom_iuos_shift_start"] = "09:00:00"
        actual = self.read_shift()
        self.assertEqual(actual["vehicles"][1]["color"], "black")
        self.assertEqual(actual["buffers"]["WP"]["capacity"], 3)
        self.assertEqual(actual["shift_start"], "09:00:00")
        with self.assertRaisesRegex(ValueError, "ERPNext.*does not match"):
            self.seed_shift()
        self.assertEqual(self.read_shift()["shift_start"], "09:00:00")

    def test_opening_stock_events_are_erp_rows_linked_to_the_order(self):
        self.seed_shift()
        rules = next(iter(self.docs[RULES].values()))
        events = rules["opening_buffer_events"]
        self.assertEqual([(row["vehicle_id"], row["buffer_code"], row["sales_order"], row["event_at_s"])
                          for row in events], [("V01", "PA", "Sales Order-1", 0), ("V02", "WP", "Sales Order-1", 0)])
        self.seed_shift()
        self.assertEqual(len(rules["opening_buffer_events"]), 2)
        events[0]["buffer_code"] = "WP"
        with self.assertRaisesRegex(ValueError, "opening buffer.*V01"):
            self.read_shift()

    def test_materials_roundtrip_uses_editable_plant_scoped_erp_records(self):
        self.register_resource(MATERIAL_SUPPLY)
        materials = deepcopy(MATERIALS)
        materials["supplies"].reverse()
        self.seed_shift({**SCENARIO, "materials": materials})

        schema = self.docs["DocType"]
        self.assertIn(MATERIAL_REQUIREMENT, schema)
        self.assertEqual(schema[MATERIAL_REQUIREMENT]["istable"], 1)
        for kind in (MATERIAL_REQUIREMENT, MATERIAL_SUPPLY):
            item_field = self.material_item_field(kind)
            self.assertEqual((item_field["fieldtype"], item_field["options"]), ("Link", "Item"))
        fields = {field["fieldname"]: field for field in schema[RULES]["fields"]}
        self.assertEqual(fields["material_requirements"]["options"], MATERIAL_REQUIREMENT)
        self.assertEqual(schema[MATERIAL_SUPPLY]["track_changes"], 1)
        fields = {field["fieldname"]: field for field in schema[MATERIAL_SUPPLY]["fields"]}
        self.assertEqual(fields["seed_key"]["unique"], 1)
        self.assertEqual(fields["available_time"]["fieldtype"], "Time")
        self.assertTrue(any(item["item_code"] == "PACK-STD" for item in self.docs["Item"].values()))
        self.http.transport.calls.clear()
        self.assertEqual(self.read_shift()["materials"], MATERIALS)
        reads = [path for method, path, *_ in self.http.transport.calls if method == "GET" and MATERIAL_SUPPLY in path]
        self.assertEqual(reads, [f"/api/resource/{MATERIAL_SUPPLY}"])

        etas = self.docs[MATERIAL_SUPPLY]
        shipment = next(row for row in etas.values() if row["supply_id"] == "MAT-ASN-01")
        self.assertEqual(shipment["seed_key"], "plant.test.automotive:MAT-ASN-01")
        self.http.document("PUT", MATERIAL_SUPPLY, shipment["name"], {"available_time": "8:41:00"})
        self.http.request("POST", erp_path(MATERIAL_SUPPLY), body={
            **shipment, "name": "other-plant-supply", "plant_namespace": "other-plant",
            "seed_key": "other-plant:MAT-ASN-01", "available_time": "05:00:00",
        })
        self.assertEqual(self.read_shift()["materials"]["supplies"][1], {
            "id": "MAT-ASN-01", "item": "PACK-STD", "quantity": 3,
            "available_at": "08:41:00", "available_s": 2460, "source_doc": "ASN-PACK-01",
        })

    def test_normalizes_whitespace_in_legacy_material_fields_and_vehicle_options(self):
        self.register_resource(MATERIAL_SUPPLY)
        self.seed_shift({**SCENARIO, "materials": MATERIALS})
        order = self.docs["Sales Order"]["Sales Order-1"]
        order["items"][0]["custom_iuos_vehicle_options"] = "\n sunroof \r\n\t \r\n battery\t\n"
        rules = next(iter(self.docs[RULES].values()))
        rules["material_requirements"][0].update(
            option_code=" battery ", item_code="PACK-STD ", stage_code=" A ", consume_point=" start ",
        )
        shipment = next(row for row in self.docs[MATERIAL_SUPPLY].values() if row["supply_id"] == "MAT-ASN-01")
        shipment.update(supply_id=" MAT-ASN-01 ", item_code="PACK-STD ", source_doc=" ASN-PACK-01 ")

        scene = self.read_shift()
        self.assertEqual(scene["materials"], MATERIALS)
        self.assertEqual(scene["vehicles"][0]["options"], ["sunroof", "battery"])

    def test_migrates_legacy_item_fields_in_place_and_retains_operator_edits(self):
        self.register_resource(MATERIAL_SUPPLY)
        configured = {**SCENARIO, "materials": MATERIALS}
        self.seed_shift(configured)
        for kind in (MATERIAL_REQUIREMENT, MATERIAL_SUPPLY):
            self.material_item_field(kind).update(fieldtype="Data", options=None, description="Plant item identifier")
        rules = next(iter(self.docs[RULES].values()))
        rules["material_requirements"][0]["quantity"] = 2
        shipment = next(row for row in self.docs[MATERIAL_SUPPLY].values() if row["supply_id"] == "MAT-ASN-01")
        shipment["available_time"] = "8:41:00"
        before = deepcopy(self.docs)

        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "ERPNext materials does not match"):
                self.seed_shift(configured)

        for kind in (MATERIAL_REQUIREMENT, MATERIAL_SUPPLY):
            expected = next(field for field in before["DocType"][kind]["fields"] if field["fieldname"] == "item_code")
            expected.update(fieldtype="Link", options="Item")
            self.assertEqual(self.docs["DocType"][kind], before["DocType"][kind])
        self.assertEqual(self.docs[RULES], before[RULES])
        self.assertEqual(self.docs[MATERIAL_SUPPLY], before[MATERIAL_SUPPLY])

    def test_seed_rejects_unrecognized_item_field_schema_before_migration(self):
        self.register_resource(MATERIAL_SUPPLY)
        configured = {**SCENARIO, "materials": MATERIALS}
        self.seed_shift(configured)
        self.material_item_field(MATERIAL_REQUIREMENT).update(fieldtype="Data", options=None)
        for fieldtype, options in (("Int", None), ("Link", "Warehouse"), ("Data", "Email")):
            with self.subTest(fieldtype=fieldtype, options=options):
                self.material_item_field(MATERIAL_SUPPLY).update(fieldtype=fieldtype, options=options)
                before = deepcopy(self.docs)
                with self.assertRaisesRegex(ValueError, rf"{MATERIAL_SUPPLY}\.item_code"):
                    self.seed_shift(configured)
                self.assertEqual(self.docs, before)

    def test_seed_adds_materials_to_existing_rules_and_preserves_an_operator_edit(self):
        self.seed_shift()
        self.register_resource(MATERIAL_SUPPLY)
        configured = {**SCENARIO, "materials": MATERIALS}
        self.seed_shift(configured)
        self.seed_shift(configured)
        self.assertEqual(len(self.docs[RULES]), 1)
        self.assertEqual(len(self.docs[MATERIAL_SUPPLY]), 2)
        shipment = next(row for row in self.docs[MATERIAL_SUPPLY].values() if row["supply_id"] == "MAT-ASN-01")
        self.http.document("PUT", MATERIAL_SUPPLY, shipment["name"], {"available_time": "8:51:00"})
        with self.assertRaisesRegex(ValueError, "ERPNext materials does not match"):
            self.seed_shift(configured)
        self.assertEqual(self.read_shift()["materials"]["supplies"][1]["available_s"], 3060)

    def test_native_material_time_preserves_precision_and_uses_conservative_solver_seconds(self):
        self.register_resource(MATERIAL_SUPPLY)
        self.seed_shift({**SCENARIO, "materials": MATERIALS})
        shipment = next(row for row in self.docs[MATERIAL_SUPPLY].values() if row["supply_id"] == "MAT-ASN-01")
        for native_time, expected in (
            ("07:50:00.000001", ("07:50:00.000001", 0)),
            ("8:41:00.000000", ("08:41:00", 2460)),
            ("8:41:00.000001", ("08:41:00.000001", 2461)),
            ("8:41:1e-06", ("08:41:00.000001", 2461)),
            ("8:41:9.9e-05", ("08:41:00.000099", 2461)),
            (" 8:41:00.1 ", ("08:41:00.100000", 2461)),
            ("10:00", ("10:00:00", 7200)),
        ):
            with self.subTest(native_time=native_time):
                self.http.document("PUT", MATERIAL_SUPPLY, shipment["name"], {"available_time": native_time})
                supply = next(row for row in self.read_shift()["materials"]["supplies"] if row["id"] == "MAT-ASN-01")
                self.assertEqual((supply["available_at"], supply["available_s"]), expected)

    def test_native_material_time_rejects_invalid_local_clocks(self):
        self.register_resource(MATERIAL_SUPPLY)
        self.seed_shift({**SCENARIO, "materials": MATERIALS})
        shipment = next(row for row in self.docs[MATERIAL_SUPPLY].values() if row["supply_id"] == "MAT-ASN-01")
        for bad_time in ("-1:00:00", "24:00:00", "8:60:00", "8:41:60", "8:41:00+08:00", "8:41:00.0000001"):
            with self.subTest(bad_time=bad_time):
                self.http.document("PUT", MATERIAL_SUPPLY, shipment["name"], {"available_time": bad_time})
                with self.assertRaisesRegex(ValueError, "MAT-ASN-01.*available_time"):
                    self.read_shift()

    def test_rejects_material_receipts_without_requirements_before_writing(self):
        self.register_resource(MATERIAL_SUPPLY)
        before = deepcopy(self.docs)
        with self.assertRaisesRegex(ValueError, "supplies require"):
            self.seed_shift({**SCENARIO, "materials": {"requirements": [], "supplies": MATERIALS["supplies"]}})
        self.assertEqual(self.docs, before)

    def test_empty_material_configuration_uses_the_ordinary_erp_schema(self):
        self.seed_shift({**SCENARIO, "materials": {"requirements": [], "supplies": []}})
        self.assertNotIn(MATERIAL_SUPPLY, self.docs["DocType"])
        self.assertNotIn("materials", self.read_shift())
