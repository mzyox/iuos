"""Offline mapped-controller preconditions and last-moment drift checks."""

from copy import deepcopy
from io import BytesIO
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from deploy.bootstrap.compile_openplc import DEFAULT_MODBUS, MODBUS_CONFIG
from iuos.adapters import OpenPlcAdapter, AdapterError
from iuos.adapters._machine_artifact import machine_artifact
from iuos.adapters._openplc_program import program_version
from iuos.engine._machine_certificate import machine_certificate
from iuos.engine.st_machine import generate_machine
from tests.fakes.machine_fixture import machine_spec
from deploy.bootstrap.seed_stack import IDLE_PROGRAM


TASK = '    tasks_storage[0] = TaskInstance("TASK0", 20000000LL, 0, &task_programs_storage[0], 1);'


def archive(text, config, task=TASK):
    blob = BytesIO()
    with ZipFile(blob, "w") as z:
        z.writestr("program.st", text)
        z.writestr("configuration.cpp", task)
        z.writestr(MODBUS_CONFIG, json.dumps(config))
    return blob.getvalue()


class MachineArtifactTests(TestCase):
    def setUp(self):
        self.enterContext(patch("iuos.adapters._machine_artifact._toolchain", return_value=("0.7.0", "a"*64)))
        self.plc = OpenPlcAdapter("http://127.0.0.1", resource_ids=["mill"])
        self.client = self.plc._program = Mock()
        self.prior = archive(IDLE_PROGRAM, DEFAULT_MODBUS)
        self.before = program_version(IDLE_PROGRAM, self.prior)
        self.source = generate_machine(machine_spec())
        self.config = deepcopy(DEFAULT_MODBUS)
        self.config["buffer_mapping"]["coils"].update(qx_bits=8, mx_bits=8)
        self.package = archive(self.source, self.config)
        self.client.status.return_value = "RUNNING"
        self.client.snapshot.return_value = IDLE_PROGRAM, self.prior
        self.client.compile.side_effect = lambda text, _: self.prior if text == IDLE_PROGRAM else self.package

    def build(self):
        return self.plc.machine_build(self.source, ["mill"], self.before)

    def test_wrong_task_count_size_type_or_mapping_refused(self):
        for group, key, invalid in (("coils", "qx_bits", 1), ("coils", "mx_bits", 6),
                                    ("coils", "mx_bits", True), ("holding_registers", "mw_count", 1),
                                    ("holding_registers", "mw_count", 2.0)):
            config = deepcopy(self.config)
            config["buffer_mapping"][group][key] = invalid
            with self.assertRaises(ValueError):
                machine_artifact(None, self.source, archive(self.source, config))
        for bad in (TASK.replace("20000000", "20000001"), TASK + TASK.replace("TASK0", "TASK1"),
                    TASK.replace(", 1);", ", 2);")):
            with self.assertRaises(ValueError):
                machine_artifact(None, self.source, archive(self.source, self.config, bad))
        for old, new in (("%MX0.4", "%MX4.4"), ("%QX0.1", "%QX3.1"), ("%MW0", "%MW6")):
            source = self.source.replace(old, new)
            with self.assertRaises(ValueError):
                machine_artifact(None, source, archive(source, self.config))

    def test_known_idle_rebuilt_before_each_attestation_and_upload(self):
        proof = self.build()
        self.assertEqual(self.build(), proof)
        self.plc.apply_program("mill", self.source, self.before, approved_build=proof)
        calls = [c.args[0] for c in self.client.compile.call_args_list]
        self.assertEqual(calls.count(IDLE_PROGRAM), 3)
        self.assertEqual(calls.count(self.source), 3)
        self.client.upload.assert_called_once_with(self.client.authenticate(), self.source, self.package, True)

    def test_unknown_idle_and_changed_baseline_package_rejected(self):
        for prior, package in ((IDLE_PROGRAM.replace("IdleCell", "Other"), self.prior),
                               (IDLE_PROGRAM, archive(IDLE_PROGRAM, DEFAULT_MODBUS, TASK+" extra"))):
            self.client.snapshot.return_value = prior, package
            version = program_version(prior, package)
            with self.assertRaises((AdapterError, ValueError)):
                self.plc.machine_build(self.source, ["mill"], version)
            with self.assertRaises((AdapterError, ValueError)):
                self.plc.apply_program("mill", self.source, version, approved_build={})
        self.client.upload.assert_not_called()

    def test_stopped_project_and_drift_during_compile_rejected(self):
        proof = self.build()
        for start, end in (("STOPPED", "RUNNING"), ("RUNNING", "STOPPED"), ("RUNNING", "INIT")):
            self.client.status.side_effect = [start, end, end]
            with self.assertRaises((AdapterError, ValueError)):
                self.plc.apply_program("mill", self.source, self.before, approved_build=proof)
        self.client.status.side_effect = ["RUNNING", "STOPPED"]
        with self.assertRaises((AdapterError, ValueError)):
            self.build()
        self.client.status.side_effect = None
        self.client.snapshot.side_effect = [(IDLE_PROGRAM, self.prior), ("changed", self.prior)]
        with self.assertRaises((AdapterError, ValueError)):
            self.build()
        self.client.upload.assert_not_called()

    def test_prior_layout_cannot_shrink_or_change_network_configuration(self):
        for key in ("network", "registers"):
            config = deepcopy(self.config)
            if key == "network":
                config["network_configuration"]["port"] += 1
            else:
                config["buffer_mapping"]["holding_registers"]["mw_count"] = 2
            self.package = archive(self.source, config)
            with self.assertRaises(ValueError):
                self.build()
        self.client.status.return_value = "STOPPED"
        with self.assertRaises(AdapterError):
            self.plc.prepare_write("mill", self.source, self.before)
        self.client.upload.assert_not_called()

    def test_last_snapshot_or_runtime_drift_prevents_upload(self):
        proof = self.build()
        self.client.status.side_effect = ["RUNNING", "RUNNING", "STOPPED"]
        with self.assertRaises(AdapterError):
            self.plc.apply_program("mill", self.source, self.before, approved_build=proof)
        self.client.status.side_effect = None
        self.client.snapshot.side_effect = [(IDLE_PROGRAM, self.prior), (IDLE_PROGRAM, self.package)]
        with self.assertRaises(AdapterError):
            self.plc.apply_program("mill", self.source, self.before, approved_build=proof)
        self.client.upload.assert_not_called()

    def test_no_mapped_write_without_matching_approved_image(self):
        proof = self.build()
        for invalid in (None, dict(proof, config_sha256="f"*64), dict(proof, package_sha256="e"*64)):
            with self.assertRaises((AdapterError, ValueError)):
                self.plc.apply_program("mill", self.source, self.before, approved_build=invalid)
        self.client.upload.assert_not_called()

    def test_busy_controller_in_authoritative_or_auxiliary_role_refused(self):
        active = SimpleNamespace(state="running", resource_id="other", operation_instance_id="op", order_id="o")
        standby = SimpleNamespace(state="idle")
        sts = dict(resources={"mill": standby}, executions={}, native_resource_states={}, shared_executions=(),
                   telemetry=(), schedules={})
        op = SimpleNamespace(order_id="o", operation_instance_id="op", resource_ids=("other", "mill"))
        plan = SimpleNamespace(operations=(), version_tokens={"control:mill": "old"})
        for change in (dict(native_resource_states={"mill": "running"}),
                       dict(telemetry=(SimpleNamespace(resource_id="mill", state="running",
                                                       observed_at="2026-01-01T00:00:00Z"),)),
                       dict(executions={"e": active}, schedules={"aps": op}),
                       dict(shared_executions=(SimpleNamespace(state="running", resource_id="mill"),))):
            with patch("iuos.engine._machine_certificate.prove_machine") as prove:
                result = machine_certificate(None, lambda p, g, status, **kw: status, plan,
                                             SimpleNamespace(**dict(sts, **change)), ["mill"], [], 78, {},
                                             ([machine_spec()], Mock()))
                self.assertEqual(result, "ST_UNAVAILABLE")
                prove.assert_not_called()
