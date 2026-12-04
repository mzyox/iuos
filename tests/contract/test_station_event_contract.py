"""ERPNext station gateway contract, independent of the IUOS MCP transport."""

from hashlib import sha256
import json
from unittest import TestCase
from unittest.mock import patch

from tests.unit import test_station_event as unit


class StationGatewayContract(TestCase):
    setUp = unit.StationEventTests.setUp

    def fingerprint(self, event):
        return sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def test_response_and_utc_equivalent_redelivery_return_the_original_receipt(self):
        self.frappe.session.user = "operator"
        standard = {**self.body, "occurred_at": "2020-01-01T08:00:00+00:00"}
        digest = self.fingerprint(standard)
        expected = {**standard, "state": "running", "modified": "v2", "reported_by": "operator"}
        db = self.frappe.db.sql
        db.side_effect = [None, [(digest, None)], None, None, [(digest, json.dumps(expected))]]
        with patch.object(self.endpoint.job_card, "transition", return_value={"modified": "v2"}) as transition:
            self.assertEqual(self.endpoint.record(**self.body), expected)
            self.frappe.session.user = "second-authorized-operator"
            self.assertEqual(self.endpoint.record(**{**self.body, "quantity": "1",
                                                    "occurred_at": "2020-01-01T10:00:00+02:00"}), expected)
            transition.assert_called_once_with(name="card", modified="v1", action="start",
                                              occurred_at=standard["occurred_at"], completed_quantity=None)
        first_insert, _, saved, replay_insert, _ = db.call_args_list
        self.assertEqual(first_insert.args[1], (self.body["event_id"], digest))
        self.assertEqual(replay_insert, first_insert)
        receipt, identifier = saved.args[1]
        self.assertEqual((json.loads(receipt), identifier), (expected, self.body["event_id"]))

    def test_reusing_identifier_for_a_changed_payload_is_a_conflict(self):
        self.frappe.db.sql.side_effect = [None, [("different", '{"state":"running"}')]]
        with patch.object(self.endpoint.job_card, "transition") as report, self.assertRaises(ValueError) as caught:
            self.endpoint.record(**self.body)
        self.assertEqual(caught.exception.http_status_code, 409)
        report.assert_not_called()
