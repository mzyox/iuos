"""Exercise the automotive seed through the frePPle REST transport boundary."""

from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from deploy.bootstrap.seed_automotive_frepple import read_shift_frepple, seed_automotive_frepple
from iuos.adapters.http_client import HttpResponse


PLANT = "plant.default.automotive"
ANCHOR = datetime(2026, 12, 2, tzinfo=UTC)
CREDENTIALS = {"base_url": "http://frepple.test", "username": "test", "password": "test"}
SCENARIO = {
    "plant_namespace": PLANT,
    "horizon_s": 5400,
    "orders": [{"id": "SO-01", "due_s": 2100, "quantity": 4}],
    "lines": {
        "W1": {"stage": "W", "cycle_s": 120, "capacity": 9, "bodies": ["GA", "GB"],
               "max_run": 3, "initial_setup": "GA"},
        "W2": {"stage": "W", "cycle_s": 150, "capacity": 9, "bodies": ["GB"],
               "max_run": 3, "initial_setup": "GB"},
    },
    "setup": {"W": {"GA": {"GA": {"seconds": 0, "cost": 0}, "GB": {"seconds": 70, "cost": 5}},
                    "GB": {"GA": {"seconds": 85, "cost": 6}, "GB": {"seconds": 0, "cost": 0}}}},
}


class _FreppleRest:
    def __init__(self):
        self.tables = defaultdict(list)
        self.fail_after_insert = None

    def request(self, method, url, headers, json_body, timeout):
        request = urlsplit(url)
        prefix, app, model = request.path.strip("/").split("/")
        assert (prefix, app) == ("api", "input")
        rows = self.tables[model]
        if method == "GET":
            for key, (value,) in parse_qs(request.query).items():
                field, _, lookup = key.partition("__")
                accepted = value.split(",") if lookup == "in" else [value]
                if field in {"calendar", "setupmatrix", "operation"}:
                    known = {row["name"] for row in self.tables[field]}
                    if not set(accepted) <= known:
                        return self.response(400, {key: ["Select a valid choice."]})
                rows = [row for row in rows if str(row.get(field)) in accepted]
            return self.response(200, {"results": rows, "next": None})
        assert method == "POST" and isinstance(json_body, list)
        if model in {"calendarbucket", "setuprule", "operationresource"} and len(json_body) > 1:
            return self.response(400, {"errors": {"bulk_error": "Duplicate unique field combinations."}})
        new_rows = []
        for row in json_body:
            assert model not in {"setuprule", "demand"} or "source" not in row
            row = dict(row)
            for key in row.keys() & {"maximum", "cost", "defaultvalue", "value", "quantity"}:
                row[key] = f"{row[key]:.8f}"
            for key in row.keys() & {"due", "startdate", "enddate"}:
                row[key] = datetime.fromisoformat(row[key]).replace(tzinfo=None).isoformat()
            if "duration" in row:
                row["duration"] = row["duration"].rjust(8, "0")
            rows.append(row)
            new_rows.append(row)
        if model == self.fail_after_insert:
            self.fail_after_insert = None
            return self.response(500, {})
        return self.response(201, new_rows)

    @staticmethod
    def response(status, payload):
        return HttpResponse(status, json.dumps(payload).encode(), {})


class AutomotiveApsSeedTests(TestCase):
    def setUp(self):
        self.rest = _FreppleRest()
        transport = patch("iuos.adapters.http_client.UrllibHttpTransport", return_value=self.rest)
        transport.start()
        self.addCleanup(transport.stop)
        self.scenario = deepcopy(SCENARIO)

    def seed(self):
        seed_automotive_frepple(CREDENTIALS, self.scenario, ANCHOR, {"SO-01": "ERP-001"})

    def test_seeds_native_capacity_loads_directional_rules_and_demand_once(self):
        self.seed()
        first = deepcopy(self.rest.tables)
        self.seed()
        self.assertEqual(self.rest.tables, first)
        resources = {row["name"]: row for row in self.rest.tables["resource"]}
        self.assertEqual(set(resources), {f"{PLANT}:W1", f"{PLANT}:W2"})
        self.assertEqual(resources[f"{PLANT}:W1"]["maximum"], "1.00000000")
        self.assertEqual(resources[f"{PLANT}:W2"]["setup"], "GB")
        self.assertEqual(resources[f"{PLANT}:W1"]["available"], self.rest.tables["calendar"][0]["name"])
        bucket = self.rest.tables["calendarbucket"][0]
        self.assertEqual((bucket["startdate"], bucket["enddate"]),
                         ("2026-12-02T00:00:00", "2026-12-02T01:30:00"))
        self.assertEqual({(row["resource"], row["setup"]) for row in self.rest.tables["operationresource"]},
                         {(f"{PLANT}:W1", "GA"), (f"{PLANT}:W1", "GB"), (f"{PLANT}:W2", "GB")})
        rules = {(row["fromsetup"], row["tosetup"]): (row["duration"], row["cost"])
                 for row in self.rest.tables["setuprule"]}
        self.assertEqual(rules["GA", "GB"], ("00:01:10", "5.00000000"))
        self.assertEqual(rules["GB", "GA"], ("00:01:25", "6.00000000"))
        demand, = self.rest.tables["demand"]
        self.assertEqual((demand["name"], demand["description"], demand["quantity"], demand["due"]),
                         (f"{PLANT}:SO-01", "ERP-001", "4.00000000", "2026-12-02T00:35:00"))

    def test_readback_uses_native_data_and_ignores_unrelated_plants(self):
        self.seed()
        self.assertEqual(read_shift_frepple(CREDENTIALS, self.scenario),
                         {"lines": self.scenario["lines"], "setup": self.scenario["setup"]})
        self.rest.tables["resource"].append({"name": "another:W1", "source": "another"})
        for rule in self.rest.tables["setuprule"]:
            if (rule["fromsetup"], rule["tosetup"]) == ("GA", "GB"):
                rule["duration"] = "00:01:33"
                rule["cost"] = "14.00000000"
        for operation in self.rest.tables["operation"]:
            if operation["name"].startswith(f"{PLANT}:cycle:W1:"):
                operation["duration"] = "00:02:22"
        actual = read_shift_frepple(CREDENTIALS, {"plant_namespace": PLANT})
        self.assertEqual(actual["lines"]["W1"]["cycle_s"], 142)
        self.assertEqual(actual["setup"]["W"]["GA"]["GB"], {"seconds": 93, "cost": 14})
        self.assertEqual(set(actual["lines"]), {"W1", "W2"})

    def test_readback_requires_capacity_and_a_positive_cycle(self):
        self.seed()
        resource = self.rest.tables["resource"][0]
        description = resource["description"]
        resource["description"] = json.dumps({"max_run": 3})
        with self.assertRaisesRegex(ValueError, "capacity"):
            read_shift_frepple(CREDENTIALS, self.scenario)
        resource["description"] = description
        for operation in self.rest.tables["operation"]:
            operation["duration"] = "00:00:00"
        with self.assertRaisesRegex(ValueError, "positive cycle"):
            read_shift_frepple(CREDENTIALS, self.scenario)

    def test_rejects_a_conflicting_native_rule_without_mutating_existing_data(self):
        self.seed()
        self.rest.tables["resource"].pop()
        self.rest.tables["setuprule"][0]["duration"] = "0:10:00"
        before = deepcopy(self.rest.tables)
        with self.assertRaisesRegex(ValueError, "frePPle setuprule"):
            self.seed()
        self.assertEqual(self.rest.tables, before)

    def test_reconciles_an_interrupted_response_to_one_of_several_missing_rules(self):
        self.seed()
        rules = deepcopy(self.rest.tables["setuprule"])
        del self.rest.tables["setuprule"][-2:]
        self.rest.fail_after_insert = "setuprule"
        self.seed()
        self.assertEqual(self.rest.tables["setuprule"], rules)

    def test_adds_operation_links_alongside_existing_native_operations(self):
        self.seed()
        self.scenario["lines"]["W3"] = dict(self.scenario["lines"]["W2"], cycle_s=180)
        self.seed()
        actual = read_shift_frepple(CREDENTIALS, self.scenario)
        self.assertEqual(actual["lines"]["W3"]["cycle_s"], 180)
        self.assertEqual(actual["lines"]["W2"]["cycle_s"], 150)

    def test_readback_rejects_lines_without_native_setup_rules(self):
        self.seed()
        self.rest.tables["setuprule"].clear()
        with self.assertRaisesRegex(ValueError, "Incomplete frePPle shift"):
            read_shift_frepple(CREDENTIALS, {"plant_namespace": PLANT})

    def test_readback_rejects_fractional_points_for_integer_planner(self):
        self.seed()
        self.rest.tables["setuprule"][1]["cost"] = "14.50000000"
        with self.assertRaisesRegex(ValueError, "whole number"):
            read_shift_frepple(CREDENTIALS, self.scenario)
