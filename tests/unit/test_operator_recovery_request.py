"""Control reconciliation is an explicit recovery-only workstation option."""
from unittest import TestCase

from iuos.app.operator_api import _request


class OperatorRecoveryRequest(TestCase):
    def test_review_must_be_explicit_and_does_not_change_legacy_requests(self):
        for fields in (dict(tx_id="tx"), dict(tx_id="tx", reconcile_control=True)):
            self.assertEqual(_request(dict(action="recover", **fields), "secret"), ("recover", fields))

    def test_reject_malformed_review_and_wrong_ticket_types(self):
        invalid = [dict(action="recover", tx_id="tx", reconcile_control=v) for v in (1, False, "", None, [], "true")]
        invalid.extend((dict(action="dispatch", approval_id="a", reconcile_control=True),
                        dict(action="recover", reconcile_control=True),
                        dict(action="recover", tx_id="secret", reconcile_control=True),
                        dict(action="recover", tx_id="tx", reconcile_control=True, force=True)))
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(ValueError):
                _request(body.copy(), "secret")
