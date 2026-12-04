"""Prove a rolling approval preserves actuals in ERPNext and operation plans in frePPLe."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
from unittest import TestCase, skipUnless
from urllib.parse import quote
from uuid import uuid4

from deploy.bootstrap.seed_dispatch_erp import seed_dispatch_schema
from iuos.adapters.erpnext_dispatch import DOCTYPE, ERPNextDispatchAdapter
from iuos.adapters.frepple_aps import FreppleApsAdapter
from iuos.adapters.http_client import AdapterError
from iuos.adapters.shift_erp import erp_client
from tests.helpers.visit_persistence import exercise_rolling_visits, persistence_view
from tests.integration import test_native_southbound_conformance as conformance
from tests.integration.native_rework_site import isolated_erp
from tests.integration.southbound_native_fixtures import insert_aps


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / ".tmp/k1_5_persistence_audit.json"


def seed_aps(fixture, scope, order):
    plant = fixture.plant
    aliases = {}
    for stage, resource in (("prepare", "W1"), ("inspect", "P"), ("repair", "W2"), ("trim", "A")):
        op = scope + ":op:" + stage
        insert_aps(fixture, "operation", dict(name=op, source=scope, location=plant, type="fixed_time",
                                              duration="00:00:02", sizeminimum=1, sizemaximum=1, sizemultiple=1))
        rid = plant + ":" + resource
        aliases[rid] = "line-" + stage
        insert_aps(fixture, "operationresource", dict(operation=op, resource=rid, source=scope,
                                                      name="line", priority=1, quantity=1), identity="id")
    source = scope + ":" + order
    insert_aps(fixture, "demand", dict(name=source, item=plant + ":vehicle", customer=plant, location=plant,
                                       status="open", quantity=1, due="2026-12-03T00:00:24"))
    def bookings():
        return [r for r in fixture.aps.rows("manufacturingorder", {"source": source}) if r["source"] == source]

    fixture.assertFalse(bookings())
    def clear():
        for row in bookings():
            fixture.assertEqual(row["demand"], source)
            fixture.assertTrue(row["reference"].startswith(scope + ":"))
            fixture.aps.request("DELETE", "/api/input/manufacturingorder/" + quote(row["reference"], safe="") + "/")
        fixture.assertFalse(bookings())
    fixture.addCleanup(clear)
    return aliases


@skipUnless(os.environ.get("IUOS_RUN_K1_5_PERSISTENCE") == "1", "requires the local native validation stack")
class NativeVisitPersistence(TestCase):
    def exercise(self, original, scope, ports, erp):
        view = persistence_view("K15", scope)
        witnessed = {}

        def report(row, action, when):
            doc, = erp.list(DOCTYPE, ["*"], [("plant_namespace", "=", scope), ("execution_id", "=", row.execution_id)])
            if row.operation_id == "prepare" and action == "start":
                unready, = erp.list(DOCTYPE, ["*"], [("plant_namespace", "=", scope), ("visit_index", "=", 2)])
                with self.assertRaises(AdapterError) as failure:
                    erp.request("POST", "/api/method/iuos_mes.api.transition", body=dict(
                        name=unready["name"], modified=unready["modified"], action="start", occurred_at=when))
                self.assertEqual(failure.exception.status, 409)
            body = dict(name=doc["name"], modified=doc["modified"], action=action, occurred_at=when)
            if action == "complete":
                body["completed_quantity"] = 1
            updated = erp.request("POST", "/api/method/iuos_mes.api.transition", body=body)["message"]
            if action == "complete" or row.visit_index == 2:
                witnessed[row.execution_id] = updated["modified"]

        result = exercise_rolling_visits(self, view, ports, report)
        rows = list(erp.list(DOCTYPE, ["*"], [("plant_namespace", "=", scope), ("order_id", "=", "K15")]))
        checks = ("operation_id", "operation_instance_id", "visit_index", "route_version", "process_version",
                  "actual_starts_at", "actual_ends_at", "completed_quantity", "state")
        for fact in result["facts"]:
            doc, = [r for r in rows if r["execution_id"] == fact["execution_id"]]
            self.assertEqual({k: "" if doc[k] is None else doc[k] for k in checks}, {k: fact[k] for k in checks})
            self.assertEqual(doc["modified"], witnessed[fact["execution_id"]])
        native = [r for r in original.aps.rows("manufacturingorder", {"source": scope + ":K15"})
                  if r["source"] == scope + ":K15"]
        self.assertEqual(len(native), 5)
        self.assertEqual(sum(r["operation"] == scope + ":op:inspect" for r in native), 2)
        result["native_frepple"] = [{k: r[k] for k in ("reference", "operation", "demand", "startdate", "enddate")}
                                    for r in native]
        result["locked_document_revisions"] = witnessed
        return result

    def test_live_rolling_rework(self):
        original = conformance.NativeSouthboundConformance()
        original.connect(ROOT / "iuos.toml", "plant.default.automotive")
        before = original.evidence()
        proof = dict(status="FAILED", before_native_sha256=before, erp_backend="isolated validation database clone",
                     frepple="native validation service", original_erp_schema_changed=False)
        try:
            with isolated_erp() as service, ExitStack() as owned:
                erp_credentials = dict(original.credentials["erpnext"], base_url=service)
                erp = erp_client({"site_host": "frontend"}, erp_credentials)
                seed_dispatch_schema(erp, lambda http, kind, filters, **opts: http.document("GET", kind, filters["name"]))
                scope = original.plant + ":k15-" + uuid4().hex[:8]
                original.addCleanup = owned.callback
                aliases = seed_aps(original, scope, "K15")
                def ports():
                    creds = original.credentials["frepple"]
                    aps = FreppleApsAdapter(creds["base_url"], creds["username"], creds["password"],
                            order_prefix=scope + ":", operation_prefix=scope + ":op:", resource_aliases=aliases,
                            plant_timezone="Asia/Shanghai")
                    mes = ERPNextDispatchAdapter(**erp_credentials, plant_namespace=scope, site_host="frontend")
                    return aps, mes
                proof.update(self.exercise(original, scope, ports, erp))
            proof["status"] = "PASS"
        finally:
            proof["after_native_sha256"] = original.evidence()
            proof["baseline_restored"] = before == proof["after_native_sha256"]
            if not proof["baseline_restored"]:
                proof["status"] = "FAILED"
            OUTPUT.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertTrue(proof["baseline_restored"], "Native baseline hashes differ after owned fixture teardown")
