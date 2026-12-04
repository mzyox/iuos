"""The approval digest binds the real group, scan proof and reproducible build."""
from copy import deepcopy
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch

from iuos.engine import solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine.st_codegen import plc_resources
from tests.fakes.machine_fixture import machine_spec
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class MachineCertificate(TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        self.graph = sync_semantic_graph("plant", build_fake_bundle())
        self.plan = solve_schedule(self.graph, ["ORD-A"])
        self.ids = list(plc_resources(self.plan, self.graph))
        self.specs = [machine_spec(r, self.ids) for r in self.ids]

    def certify(self, specs, marker="a"):
        def build(source, resources, expected):
            return dict(compiler="STruC++", version="0.7.0", scan_ms=20, package_sha256=marker*64,
                        st_sha256=sha256(source.encode()).hexdigest(), toolchain_sha256="b"*64, config_sha256="c"*64)
        return verify_plan(self.plan, self.graph, include_plc_codegen=True, machine_profile=(specs, build))

    def test_artifact_and_control_spec_independently_bound(self):
        cert = self.certify(self.specs)
        self.assertTrue(cert.verified, cert.counterexample)
        self.assertEqual(cert.st_proof_model["build"]["package_sha256"], "a"*64)
        self.assertEqual(len(cert.st_proof_model["programs"]), len(self.ids))
        other = self.certify(self.specs, "f")
        self.assertEqual(other.structured_text, cert.structured_text)
        self.assertNotEqual(other.change_digest, cert.change_digest)
        changed = deepcopy(self.specs)
        changed[0]["stale_ms"] -= 1
        self.assertNotEqual(self.certify(changed).cert_id, cert.cert_id)

    def test_incomplete_scope_bad_threshold_and_unknown_refuse_certificate(self):
        self.assertFalse(self.certify(self.specs[:-1]).verified)
        changed = deepcopy(self.specs)
        changed[0]["max_temp_deci_c"] += 1
        self.assertFalse(self.certify(changed).verified)
        with patch("iuos.engine._machine_certificate.prove_machine", return_value=dict(verified=False, status="UNKNOWN")):
            self.assertFalse(self.certify(self.specs).verified)
