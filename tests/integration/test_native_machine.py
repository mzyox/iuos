"""Opt-in validation of an approved deployment and restoration, with passive samples only."""

from base64 import b64decode
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from secrets import randbits
import struct
import subprocess
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from deploy.bootstrap import seed_ot
from deploy.bootstrap.compile_openplc import MODBUS_CONFIG
from deploy.bootstrap.seed_config import load_seed_config
from iuos.adapters._openplc_program import program_version
from iuos.engine.st_codegen import split_plc_programs
from iuos.engine.st_machine import generate_machine, minimum_bound, validate_group
from tests.fakes.machine_fixture import machine_spec
from tests.integration.native_ot_fixture import NativeOtFixture


_CONTAINER = "iuos-auto-validation-openplc-1"
_IMAGE = "ghcr.io/autonomy-logic/openplc-runtime@sha256:378deec33b371eb09f8344e714d88b48efc7387f631f793371ba9f6a6e381c9f"
_PORTS = {"8443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "38443"}],
          "502/tcp": [{"HostIp": "127.0.0.1", "HostPort": "31502"}]}


def _identity():
    raw = subprocess.check_output(["docker", "inspect", "--type", "container", _CONTAINER], timeout=20)
    info, = json.loads(raw)
    config, host = info["Config"], info["HostConfig"]
    labels = config["Labels"]
    if (info["Name"] != "/" + _CONTAINER or config["Image"] != _IMAGE or not info["State"]["Running"]
            or labels["com.docker.compose.project"] != "iuos-auto-validation"
            or labels["com.docker.compose.service"] != "openplc" or host["Privileged"] or host["Devices"]
            or host.get("DeviceRequests") or host.get("DeviceCgroupRules") or host["NetworkMode"] == "host"
            or any(m["Type"] != "volume" for m in info["Mounts"])
            or host["PortBindings"] != _PORTS
            or any(info["NetworkSettings"]["Ports"].get(key) != value for key, value in _PORTS.items())):
        raise ValueError("Refusing a non-validation controller, image, mount or port binding")
    return info["Id"], info["State"]["StartedAt"]


def _passive_bits(control, count):
    if control._address != ("127.0.0.1", 31502) or not 0 < count <= 2000:
        raise ValueError("Expected only the local validation image")
    token = randbits(16)
    request = struct.pack(">HHHBBHH", token, 0, 6, 1, 1, 0, count)
    reply = control._modbus.exchange(*control._address, request)
    size = (count+7)//8
    if len(reply) != 9+size or reply[:9] != struct.pack(">HHHBBB", token, 0, size+3, 1, 1, size):
        raise ValueError("Invalid passive validation image read")
    return tuple((reply[9+i//8] >> (i % 8)) & 1 for i in range(count))


class MachineChecks(NativeOtFixture):
    def preflight(self):
        self.identity = _identity()
        path = Path(os.environ.get("IUOS_OT_CONFIG", seed_ot.PROFILE)).resolve()
        self.assertEqual(path, seed_ot.PROFILE.resolve())
        raw, credentials = load_seed_config(path)
        self.assertEqual(raw["runtime"]["compose_project"], "iuos-auto-validation")
        self.assertEqual(raw["runtime"]["plant_namespace"], seed_ot.PLANT)
        self.assertEqual(raw["erpnext"]["base_url"], "http://127.0.0.1:38080")
        self.assertEqual(raw["frepple"]["base_url"], "http://127.0.0.1:38085")
        self.assertEqual(raw["openplc"]["register_count"], len(seed_ot.devices())*4)
        self.assertEqual(raw["openplc"].get("start_addr", 0), 0)
        self.assertEqual(raw["openplc"].get("unit_id", 1), 1)
        from tests.integration.test_native_southbound_conformance import NativeSouthboundConformance
        from tests.integration.twin_baseline import counts
        site = NativeSouthboundConformance()
        site.connect(path, seed_ot.PLANT)
        self.assertFalse(any(counts(site).values()), "Refusing nonempty OT validation transactions")
        baseline = site.evidence()
        self.addCleanup(self._check_restoration, site, baseline)
        self.independent = seed_ot._ports(path)
        self.fuxa, self.control = self.independent
        self.ids = tuple(sorted(seed_ot.devices()))
        self.before_version = seed_ot.check_points(*self.independent)
        before = self.project()
        self.assertEqual(program_version(*before[:2]), self.before_version)
        self.assertEqual(_identity(), self.identity)
        self.specs = validate_group([machine_spec(rid, self.ids) for rid in self.ids])
        raw["control_machine"] = {"specs": self.specs}
        self.ticket = None
        return raw, credentials, before

    def _check_restoration(self, site, baseline):
        from tests.integration.twin_baseline import counts
        self.assertFalse(any(counts(site).values()))
        self.assertEqual(site.evidence(), baseline)
        print("Validation baseline restored", len(baseline), "independent projections", flush=True)

    def _check_proof(self, proof):
        self.assertTrue(proof["verified"] and proof["st_interlocks_proved"], proof.get("counterexample"))
        self.assertEqual(proof["smt_status"], "UNSAT")
        model, source = proof["st_proof_model"], proof["structured_text"]
        self.assertEqual(model["version"], "iuos.st.bmc.v1")
        self.assertEqual(sha256(source.encode()).hexdigest(), proof["st_sha256"])
        self.assertCountEqual([p["resource_id"] for p in model["programs"]], self.ids)
        reports = {p["resource_id"]: p for p in model["programs"]}
        for spec, (rid, block) in zip(self.specs, split_plc_programs(source, self.ids), strict=True):
            report = reports[rid]
            standby = rid in proof["standby_resources"]
            self.assertEqual(block, generate_machine(spec, standby=standby))
            self.assertEqual(report["standby"], standby)
            self.assertTrue(report["verified"])
            self.assertEqual(set(report["properties"].values()), {"UNSAT"})
            self.assertGreaterEqual(report["bound_k"], minimum_bound(spec))
            self.assertEqual(report["st_sha256"], sha256(block.encode()).hexdigest())
        package = self.independent[1]._program.compile(source, self.baseline[1])
        self.assertEqual(sha256(package).hexdigest(), model["build"]["package_sha256"])
        self.approved = source, package, "RUNNING", self.baseline[3]

    def _observe(self):
        self.assertEqual(_identity(), self.identity)
        self.assertEqual(self.project(), self.approved)
        client = self.independent[1]._program
        headers = client.authenticate()
        self.assertEqual(client.snapshot(headers), self.approved[:2])
        self.assertEqual(client.status(headers), "RUNNING")
        self.assertEqual(self.independent[1]._read_registers(), self.baseline[3])
        with ZipFile(BytesIO(self.approved[1])) as z:
            self.assertEqual(z.read("program.st"), self.approved[0].encode())
            self.assertIn(b'TaskInstance("TASK0", 20000000LL', z.read("configuration.cpp"))
            mapping = json.loads(z.read(MODBUS_CONFIG))["buffer_mapping"]
        qx, mx = (mapping["coils"][key] for key in ("qx_bits", "mx_bits"))
        self.assertGreaterEqual(min(qx, mx), len(self.ids)*8)
        self.assertGreaterEqual(mapping["holding_registers"]["mw_count"], len(self.baseline[3]))
        sample = _passive_bits(self.independent[1], qx+mx)
        self.assertFalse(any(sample), "Unexpected activity in the idle virtual controller")
        return {"qx": sample[:qx], "mx": sample[qx:], "mw": self.baseline[3]}

    def restore_plc(self):
        self.assertEqual(_identity(), self.identity)
        live = self.project()
        if live != self.baseline:
            self.assertIsNotNone(self.ticket)
            self.assertEqual(live, self.approved, "Concurrent controller drift requires review")
            tx = self.check_wal(self.ticket, ("committed",)*3)
            receipt = tx.steps[-1].receipt
            self.assertEqual(dict(receipt.before_versions), dict.fromkeys(self.ids, self.before_version))
            deployed = program_version(*self.approved[:2])
            self.assertEqual(dict(receipt.after_versions), dict.fromkeys(self.ids, deployed))
            backup = receipt.compensation
            self.assertEqual((backup["structured_text"], b64decode(backup["program_zip"], validate=True)),
                             self.baseline[:2])
            self.assertIs(backup["was_running"], True)
            review = self.control.recovery_preview(receipt)
            self.assertEqual((review["observed"], review["runtime"], review["restore"], review["resume"]),
                             (deployed, "RUNNING", self.before_version, True))
            self.assertEqual(_identity(), self.identity)
            self.control.compensate(receipt, reviewed=review)
        self.assertEqual(self.project(), self.baseline)
        self.assertEqual(seed_ot.check_points(*self.independent, restoring=live != self.baseline), self.before_version)
        print("Verified idle ST, ZIP, RUNNING, SCADA and register restoration", self.before_version, flush=True)


@skipUnless(os.environ.get("IUOS_RUN_NATIVE_MACHINE") == "1", "requires an isolated validation controller")
class NativeMachineDeployment(MachineChecks):
    def setUp(self):
        raw, credentials, before = self.preflight()
        # The fixture seeds only the validation business records. Its PLC cleanup is overridden below.
        with patch("tests.integration.native_ot_fixture.load_seed_config", return_value=(raw, credentials)):
            super().setUp()
        self.assertEqual(self.baseline, before)
        self.assertEqual(self.control._address, ("127.0.0.1", 31502))

    def test_approved_group_deployment_and_recovery(self):
        plan = self.tool("iuos_plan_schedule")
        self.assertTrue(plan["feasible"], plan.get("infeasibility_explanation"))
        proof = self.tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=True)
        self._check_proof(proof)
        pending = self.tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        self.assertEqual(pending["status"], "pending")
        self.ticket = pending["approval_id"]
        self.driver._decide(self.ticket, authenticated=False)
        self.assertEqual(self.rows(), self.original)
        self.assertEqual(self.project(), self.baseline)
        self.assertEqual(_identity(), self.identity)
        self.assertEqual(seed_ot.check_points(*self.independent), self.before_version)
        result = self.driver._decide(self.ticket)
        if result["status"] != "committed":
            tx = self.wal.get_transaction("saga-" + self.ticket)
            for step in tx.steps if tx else ():
                reason = (step.error or "").splitlines()
                message = reason[0][:160] if reason else ""
                if any(k in message.lower() for k in ("auth", "token", "password", "secret", "cookie", "http")):
                    message = "Review redacted native error"
                print("Deployment", step.adapter, step.status.value, message, flush=True)
        self.assertEqual(result["status"], "committed", result["decision_note"])
        self.check_wal(self.ticket, ("committed",)*3)
        print("Verified deployment with passive idle sample only", program_version(*self.approved[:2]),
              self._observe(), flush=True)
