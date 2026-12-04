"""Exercise the distributed receiver against real, isolated frePPLe scheduling writes."""

from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import mkdtemp
from threading import Thread
from time import perf_counter
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.request import urlopen

from deploy.bootstrap import seed_ot
from deploy.bootstrap.seed_config import load_seed_config
from iuos.adapters.erpnext_dispatch import DOCTYPE
from iuos.adapters.shift_erp import erp_client
from iuos.adapters.shift_frepple import frepple_client
from iuos.app.config import load_config
from tests.integration import test_native_stack_e2e as kernel
from tests.integration.automotive_scada import automotive_scada
from tests.integration import southbound_material_fixture as stock_fixture
from tests.integration.southbound_witness import NativeWitness
from tests.integration.southbound_native_fixtures import automotive_order, discrete_order


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / ".tmp/southbound-conformance"
OT = ROOT / ".tmp/native/automotive-check/ot.toml"


def checksum(obj):
    wire = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(wire).hexdigest()


def native_profile(config, owned):
    # T1 runs its own bridge and measures the native ports independently.
    # Never connect the fixture to an operator's already-running desktop bridge.
    settings = dict(config.raw_config.get("southbound", {}))
    settings.pop("adapter_url", None)
    if settings.get("dispatch_key_env"):
        key = "IUOS_T1_FIXTURE_LINK_KEY"
        owned.enter_context(patch.dict(os.environ, {key: token_urlsafe(48)}))
        settings["dispatch_key_env"] = key
    return replace(config, raw_config={**config.raw_config, "southbound": settings})


@skipUnless(os.environ.get("IUOS_RUN_SOUTHBOUND_CONFORMANCE") == "1", "requires dedicated native validation stack")
class NativeSouthboundConformance(TestCase):
    def connect(self, path, expected):
        cfg, self.credentials = load_seed_config(path)
        self.plant = cfg["runtime"]["plant_namespace"]
        self.assertEqual((cfg["runtime"]["compose_project"], self.plant), ("iuos-auto-validation", expected))
        self.assertEqual(cfg["erpnext"]["base_url"], "http://127.0.0.1:38080")
        self.assertEqual(cfg["frepple"]["base_url"], "http://127.0.0.1:38085")
        self.erp = erp_client(cfg["erpnext"], self.credentials["erpnext"])
        self.aps = frepple_client(self.credentials["frepple"])

    def evidence(self):
        def rows(kind, fields, filters):
            ignored = {"modified", "modified_by"}
            result = [{k:v for k,v in row.items() if k not in ignored} for row in self.erp.list(kind,fields,filters)]
            return sorted(result,key=lambda row:json.dumps(row,sort_keys=True,default=str))
        result = {}
        for kind, field in (("Sales Order", "custom_iuos_plant_namespace"), ("Work Order", "custom_iuos_plant_namespace"),
                            (DOCTYPE, "plant_namespace"), ("Purchase Receipt", "custom_iuos_plant_namespace"),
                            ("Purchase Order", "custom_iuos_plant_namespace"), ("Stock Entry", "custom_iuos_plant_namespace")):
            result[kind] = rows(kind, ["*"], [(field, "=", self.plant), ("docstatus", "<", 2)])
        orders = [r["name"] for r in result["Work Order"]]
        result["cards"] = rows("Job Card", ["*"], [("work_order", "in", orders),("docstatus","<",2)]) if orders else []
        fields = ["item_code", "warehouse", "actual_qty", "ordered_qty", "reserved_qty_for_production", "planned_qty"]
        result["inventory"] = rows("Bin", fields, [])
        result["boms"] = rows("BOM", ["name", "is_default", "is_active", "docstatus"],
                              [("item", "=", "D3-FG"), ("docstatus", "<", 2)])
        for model in ("manufacturingorder", "demand", "operation", "operationresource"):
            prefix = self.plant + ":"
            result[model] = sorted((r for r in self.aps.rows(model)
                                    if any(str(r.get(k, "")).startswith(prefix) for k in ("operation", "name", "source"))),
                                   key=lambda r: str(r.get("reference", r.get("name", r.get("id")))))
        result["openplc"] = seed_ot.check_points()
        with urlopen("http://127.0.0.1:38881/api/project", timeout=10) as reply:
            result["fuxa_project"] = json.load(reply)
        return {key: checksum(value) for key, value in result.items()}

    def measure_state(self, config):
        driver = kernel.NativeStackE2E()
        driver.config_override = config
        try:
            driver.setUp()
            start = perf_counter()
            try:
                _, state = driver._request("GET", "/api/v1/state")
            except AssertionError:
                # The HTTP response deliberately hides upstream exceptions. Keep the original failure.
                from iuos.app.http_api import _state
                _state(driver.runtime)
                raise
            elapsed = perf_counter() - start
            self.assertFalse(state["snapshot_cached"])
            self.assertTrue(state["orders"])
            self.assertLess(elapsed, 2.0, "/api/v1/state exceeded the two-second limit")
            return elapsed
        finally:
            driver.doCleanups()

    def witness_write(self, order, receiver, evidence):
        """Observe the frePPLe REST record between the real commit and compensation."""
        source = self.plant + ":" + order
        emit = receiver.state.emit

        def observe(kind, **event):
            emit(kind, **event)
            if kind != "gate" or event["status"] != "PASS" or event["gate"] not in (5, 6):
                return
            rows = [r for r in self.aps.rows("manufacturingorder", {"source": source}) if r.get("source") == source]
            if event["gate"] == 6:
                self.assertEqual(rows, [], "native frePPLe still has the test allocation")
                evidence["after_compensation"] = rows
                return
            self.assertEqual(len(rows), 1, "frePPLe must expose the test allocation while committed")
            row = rows[0]
            self.assertRegex(row["reference"], r"T1-[0-9a-f]{32}$")
            self.assertEqual(row["demand"], source)
            self.assertTrue(row["resources"] and row["operation"].startswith(self.plant + ":op:"))
            evidence["after_commit"] = {k: row[k] for k in
                                        ("reference", "operation", "demand", "quantity", "startdate", "enddate", "resources")}
        return patch.object(receiver.state, "emit", observe)

    def exercise(self, path, namespace, seed):
        from southbound_bridge.server import create_server
        from southbound_kit.mock_receiver.runner import run_conformance
        from southbound_kit.mock_receiver.server import running_receiver

        self.connect(path, namespace)
        before = self.evidence()
        self.addCleanup(lambda: self.assertEqual(self.evidence(), before, "native baseline differs after teardown"))
        OUTPUT.mkdir(parents=True, exist_ok=True)
        with ExitStack() as owned:
            # Close fixture-owned work before comparing effective ERP, APS, SCADA and PLC state.
            fixture = TestCase()
            fixture.erp, fixture.aps, fixture.credentials, fixture.plant = self.erp, self.aps, self.credentials, self.plant
            fixture.addCleanup = owned.callback
            order = seed(fixture)
            config = native_profile(load_config(path), owned)
            if namespace.endswith(".discrete"):
                config, po = stock_fixture.multiwarehouse(fixture,config,order)
            else:
                config = owned.enter_context(automotive_scada(self,config))
            scratch = Path(mkdtemp(prefix="journal-", dir=OUTPUT))
            print(f"{namespace} native journal {scratch.name}",flush=True)
            server = owned.enter_context(create_server(config, ledger_path=scratch / "ledger.sqlite3", test_order_id=order))
            thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            owned.callback(thread.join, 5)
            owned.callback(server.shutdown)
            url = f"http://127.0.0.1:{server.server_port}"
            direct = {}
            with running_receiver() as receiver, self.witness_write(order, receiver, direct):
                receiver.witness = NativeWitness(server, order, self.aps)
                result = run_conformance(url, receiver)
            (scratch / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertEqual([g["status"] for g in result["gates"]], ["PASS"] * 6, result["gates"])
            self.assertTrue(result["conformance_passed"], result)
            writable = ["aps_schedule", "mes_execution"] + (["plc_control"] if namespace.endswith("discrete") else [])
            for domain in writable:
                self.assertEqual(set(result["capability_matrix"][domain].values()), {"PASS"}, domain)
            self.assertEqual(result["plant_namespace"], namespace)
            self.assertEqual(set(direct), {"after_commit", "after_compensation"})
            self.assertEqual(result["sha256"], checksum({k: v for k, v in result.items() if k != "sha256"}))
            with urlopen(url + "/api/adapter/v1/snapshot?bypass_cache=true", timeout=10) as response:
                snapshot = json.load(response)
            self.assertTrue(snapshot["telemetry"])
            self.assertEqual(result["capability_matrix"]["scada_telemetry"]["read"], "PASS")
            self.assertEqual({r["source"] for r in snapshot["telemetry"]}, {"FUXA"})
            material_proof = stock_fixture.evidence(self,snapshot,order,po) if namespace.endswith(".discrete") else None
            if namespace.endswith(".discrete"):
                self.assertTrue(snapshot["control"])
            elapsed = self.measure_state(config)
        after = self.evidence()
        self.assertEqual(after, before)
        proof = dict(scada_fixture=getattr(self,"automotive_scada_evidence",None),
                     material_evidence=material_proof, certificate=result, state_latency_s=elapsed,
                     native_frepple_readbacks=direct,
                     before_native_sha256=before, restored_native_sha256=after)
        (OUTPUT / (namespace + ".json")).write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf-8")
        (OUTPUT / (namespace + ".certificate.json")).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                                               encoding="utf-8")
        print(f"{namespace}: 6/6 PASS, /api/v1/state {elapsed:.3f}s, restored {len(before)} baseline checks")

    def test_automotive(self):
        self.exercise(ROOT / "iuos.toml", "plant.default.automotive", automotive_order)

    def test_discrete(self):
        self.exercise(OT, "plant.default.discrete", discrete_order)
