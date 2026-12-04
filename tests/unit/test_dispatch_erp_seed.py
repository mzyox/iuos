"""Seeding only creates the dispatch schema. Dispatch data belongs to approvals."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock

from deploy.bootstrap.seed_dispatch_erp import seed_dispatch_schema


class DispatchSchemaTests(TestCase):
    def setUp(self):
        self.tables = {}

    def ensure(self, http, kind, keys, **fields):
        self.assertEqual(kind, "DocType")
        return self.tables.setdefault(keys["name"], {**keys, **deepcopy(fields)})

    def test_idempotent_tracked_schema_with_native_order_link_and_delete_permission(self):
        seed_dispatch_schema(None, self.ensure)
        initial = deepcopy(self.tables)
        seed_dispatch_schema(None, self.ensure)
        self.assertEqual(self.tables, initial)
        self.assertEqual(set(self.tables), {"IUOS Dispatch Execution"})
        doc = next(iter(self.tables.values()))
        fields = {f["fieldname"]: f for f in doc["fields"]}
        self.assertEqual((fields["sales_order"]["fieldtype"], fields["sales_order"]["options"]), ("Link", "Sales Order"))
        self.assertEqual(doc["autoname"], "field:dispatch_key")
        self.assertTrue(fields["dispatch_key"]["unique"])
        self.assertTrue(any(role.get("delete") for role in doc["permissions"]))
        operator, = (role for role in doc["permissions"] if role["role"] == "Manufacturing User")
        self.assertEqual([operator[k] for k in ("read", "write", "create", "delete")], [1, 1, 0, 0])

    def test_upgrade_corrects_frappe_create_and_delete_defaults_once(self):
        seed_dispatch_schema(None, self.ensure)
        row = self.tables["IUOS Dispatch Execution"]
        row["modified"] = "revision"
        operator = next(role for role in row["permissions"] if role["role"] == "Manufacturing User")
        operator.update(create=1, delete=1)
        row["permissions"].append({"role": "Site Auditor", "read": 1})
        http = Mock()

        def save(method, path, *, body):
            self.assertEqual((method, body["modified"]), ("PUT", "revision"))
            row.update(body)
            return {"data": deepcopy(row)}

        http.request.side_effect = save
        seed_dispatch_schema(http, self.ensure)
        seed_dispatch_schema(http, self.ensure)
        http.request.assert_called_once()
        self.assertEqual((operator["create"], operator["delete"]), (0, 0))
        self.assertIn({"role": "Site Auditor", "read": 1}, row["permissions"])

    def test_incompatible_existing_schema_is_reported(self):
        seed_dispatch_schema(None, self.ensure)
        fields = self.tables["IUOS Dispatch Execution"]["fields"]
        next(field for field in fields if field["fieldname"] == "sales_order")["options"] = "Work Order"
        with self.assertRaisesRegex(ValueError, "sales_order"):
            seed_dispatch_schema(None, self.ensure)

    def test_existing_schema_migrates_only_optional_link_and_actuals_once(self):
        seed_dispatch_schema(None, self.ensure)
        row = self.tables["IUOS Dispatch Execution"]
        row["modified"] = "db-revision"
        row["fields"] = [f for f in row["fields"] if not f["fieldname"].startswith("actual_")]
        row["fields"].append(dict(fieldname="extension", fieldtype="Small Text"))
        next(f for f in row["fields"] if f["fieldname"] == "sales_order")["reqd"] = 1
        def update(method, path, *, body):
            self.assertEqual(method, "PUT")
            self.assertEqual(body["modified"], row["modified"])
            row.update(body)
            return {"data": deepcopy(row)}

        http = Mock()
        http.request.side_effect = update
        seed_dispatch_schema(http, self.ensure)
        seed_dispatch_schema(http, self.ensure)
        http.request.assert_called_once()
        fields = {f["fieldname"]: f for f in row["fields"]}
        self.assertEqual(fields["sales_order"]["reqd"], 0)
        self.assertIn("extension", fields)
        for key in ("actual_starts_at", "actual_ends_at"):
            self.assertFalse(fields[key].get("reqd"))

