"""Unique frePPLe fixtures. Teardown validates all ownership before touching any rows."""

from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote
from uuid import uuid4

from iuos.adapters.frepple_aps import FreppleApsAdapter
from iuos.adapters._frepple_records import decode_reference
from iuos.domain import sha256_hex


ROUTES = {"battery": ("BAT", "W1", 3), "chassis": ("CHS", "P", 2), "marriage": ("JOIN", "A", 2)}


class OwnedSchedule:
    def __init__(self, site):
        self.site = site
        self.scope = site.plant + ":pr-" + uuid4().hex[:12]
        self.order = self.scope + ":O"
        self.prefix = self.scope + ":op:"
        self.created = []
        self.approved = {}
        self.aliases = {site.plant + ":" + native: rid for rid, native, _ in ROUTES.values()}

    def client(self):
        creds = self.site.credentials["frepple"]
        self.site.assertEqual(creds["base_url"], "http://127.0.0.1:38085")
        return FreppleApsAdapter(creds["base_url"], creds["username"], creds["password"],
                                 order_prefix=self.scope + ":", operation_prefix=self.prefix,
                                 resource_aliases=self.aliases, plant_timezone="Asia/Shanghai")

    def rows(self, model, match):
        return [r for r in self.site.aps.rows(model, match) if all(r.get(k) == v for k, v in match.items())]

    def insert(self, model, row):
        identity = "id" if model == "operationresource" else "name"
        match = {k: row[k] for k in (("operation", "resource") if identity == "id" else ("name",))}
        self.site.assertFalse(self.rows(model, match))
        try:
            self.site.aps.request("POST", "/api/input/" + model + "/", body=[row])
        finally:
            # A committed POST can lose its acknowledgement. Register an exact natural-key match.
            saved = self.rows(model, match)
            if saved:
                stored, = saved
                if model != "demand":
                    self.site.assertEqual(stored["source"], self.scope)
                else:
                    self.site.assertEqual((stored["item"], stored["customer"]), (row["item"], row["customer"]))
                self.created.append((model, identity, match, stored))
        self.site.assertTrue(saved, "Missing seeded APS object")

    def setup(self):
        self.site.assertFalse(self.bookings())
        for operation, (_, native, duration) in ROUTES.items():
            name = self.prefix + operation
            self.insert("operation", dict(name=name, source=self.scope, location=self.site.plant, type="fixed_time",
                                          duration=f"00:00:{duration:02d}", sizeminimum=1, sizemaximum=1, sizemultiple=1))
            self.insert("operationresource", dict(operation=name, resource=self.site.plant + ":" + native,
                                                  source=self.scope, name="line", priority=1, quantity=1))
        self.insert("demand", dict(name=self.order, item=self.site.plant + ":vehicle", customer=self.site.plant,
                                   location=self.site.plant, status="open", quantity=1, due="2026-12-03T00:00:14"))

    def bookings(self):
        return self.rows("manufacturingorder", {"source": self.order})

    def check(self, row):
        site = self.site
        site.assertEqual(row["demand"], self.order)
        site.assertTrue(row["reference"].startswith(self.scope + ":"))
        key, fields = decode_reference(row["reference"].removeprefix(self.scope + ":"))
        op = self.approved[key]
        site.assertEqual(fields, {k: getattr(op, k) for k in ("operation_instance_id", "unit_id",
                                                              "visit_index", "route_version")})
        site.assertEqual(row["operation"], self.prefix + op.operation_id)
        site.assertEqual(row["status"], "approved")
        site.assertEqual(Decimal(str(row["quantity"])), op.quantity)
        site.assertEqual(Decimal(str(row.get("quantity_completed") or 0)), 0)
        for key, timestamp in (("startdate", op.starts_at), ("enddate", op.ends_at)):
            instant = datetime.fromisoformat(row[key])
            site.assertEqual(instant if instant.tzinfo else instant.replace(tzinfo=UTC), datetime.fromisoformat(timestamp))
        site.assertEqual(tuple(self.aliases[link["resource"]] for link in row["resources"]), op.resource_ids)

    def allow(self, operations):
        self.site.assertEqual({op.operation_id for op in operations}, set(ROUTES))
        self.approved = {"allocation-" + sha256_hex((op.order_id, op.operation_instance_id)): op for op in operations}
        self.site.assertEqual(len(self.approved), len(ROUTES))

    def cleanup(self):
        bookings = self.bookings()
        for row in bookings:
            self.check(row)
        for model, _, match, stored in self.created:
            current, = self.rows(model, match)
            for key, value in stored.items():
                if not isinstance(value, (dict, list)):
                    self.site.assertEqual(current.get(key), value, "Fixture changed outside its owned scope")
        for row in bookings:
            current, = self.rows("manufacturingorder", {"reference": row["reference"]})
            self.site.assertEqual(current, row, "External manufacturing order change during teardown")
            self.remove("manufacturingorder", row["reference"])
        self.site.assertFalse(self.bookings())
        for model, identity, match, stored in reversed(self.created):
            self.remove(model, stored[identity])
            self.site.assertFalse(self.rows(model, match))

    def remove(self, model, key):
        self.site.aps.request("DELETE", "/api/input/" + model + "/" + quote(str(key), safe="") + "/")


@contextmanager
def scoped_schedule(site, *, aliases=None):
    scope = OwnedSchedule(site)
    if aliases is not None:
        site.assertEqual(set(aliases), set(scope.aliases.values()))
        scope.aliases = {native: aliases[rid] for native, rid in scope.aliases.items()}
    try:
        client = scope.client()
        scope.setup()
        yield scope, client
    finally:
        scope.cleanup()
