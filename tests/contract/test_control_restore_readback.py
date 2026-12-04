"""Reacquire a genuine plane-B cut while the controller's SCADA link reconnects."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from iuos.adapters.southbound_client import SouthboundError
from iuos.adapters.southbound_writes import Writable
from iuos.domain import WriteReceipt
from southbound_kit.mock_receiver.wire import PLANE_B, expect
from tests.fakes.southbound_ports import BridgeFixture


class RestoreReadback(TestCase):
    def test_only_an_undated_scada_sample_carries_the_retry_reason(self):
        fixture = BridgeFixture()
        path = Path(self.enterContext(TemporaryDirectory())) / "bridge.sqlite3"
        with fixture.serve(path) as service:
            samples = fixture.bundle.telemetry.samples
            samples["M1"] = replace(samples["M1"], observed_at="")
            failure = expect(service.callback_url + PLANE_B + "snapshot", status=422)["error"]
            self.assertEqual(failure["code"], "SCHEMA_INVALID")
            self.assertTrue(failure["retryable"])
            self.assertEqual(failure["details"], {"reason": "incomplete_scada_observation", "resource_id": "M1"})

    def setup_port(self, downtime):
        client = Mock(stale_seconds=downtime)
        port = Writable(client, "control")
        control = dict(resource_id="cell", registers={"ready": 1}, program_version="prior")
        wire = dict(receipt_id="original")
        receipt = WriteReceipt("control", {"cell": "prior"}, {"cell": "applied"},
                               dict(receipt=wire, ids=["cell"], before={"cell": control}))
        cut = dict(control=[control], revisions={"control:cell": "prior"})
        client.authorized_call.return_value = dict(restored=True, receipt_id="original", target="control",
                                                   after_revisions={"control:cell": "prior"})
        gap = SouthboundError(422, {"error": {"code": "SCHEMA_INVALID", "retryable": True,
                             "details": {"reason": "incomplete_scada_observation", "resource_id": "cell"}}})
        return client, port, receipt, cut, gap

    def test_post_restore_gap_retries_only_the_read(self):
        client, port, receipt, cut, gap = self.setup_port(10)
        client.snapshot.side_effect = [cut, gap, cut]
        self.assertEqual(dict(port.compensate(receipt).after_versions), {"cell": "prior"})
        self.assertEqual(client.snapshot.call_count, 3)
        client.authorized_call.assert_called_once()

    def test_persistent_loss_and_unrelated_errors_still_fail_closed(self):
        for transient in (True, False):
            with self.subTest(transient=transient):
                client, port, receipt, cut, gap = self.setup_port(0.001)
                if not transient:
                    gap = SouthboundError(422, {"error": {"code": "SCHEMA_INVALID", "details": {}}})
                client.snapshot.side_effect = [cut, gap, gap]
                with self.assertRaises(SouthboundError):
                    port.compensate(receipt)
                self.assertEqual(client.snapshot.call_count, 3 if transient else 2)
                client.authorized_call.assert_called_once()
