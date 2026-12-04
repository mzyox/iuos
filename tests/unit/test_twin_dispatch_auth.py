"""A bridge signature is scoped to one plant, action and exact immutable command."""

from email.message import Message
import hmac
from secrets import token_urlsafe
from unittest import TestCase
from unittest.mock import patch

from iuos.domain import sha256_hex
from southbound_bridge.dispatch_auth import HEADER, WorkstationLink


class WorkstationSignatureTests(TestCase):
    def test_scope_is_exact_and_expires_when_request_ends(self):
        secret = token_urlsafe(48)
        plant, body = "plant.integration", {"idempotency_key": "test", "bypass_cache": True}
        digest = sha256_hex(dict(action="commit", plant_namespace=plant, request=body))
        headers = Message()
        headers[HEADER] = hmac.new(secret.encode(), digest.encode(), "sha256").hexdigest()
        with patch.dict("os.environ", IUOS_TEST_SIGNER=secret):
            link = WorkstationLink("IUOS_TEST_SIGNER")
        calls = []
        execute = lambda: calls.append(True)
        with link.signed(headers, "commit", plant, body):
            with self.assertRaises(PermissionError):
                link("compensate", digest, execute)
            link("commit", digest, execute)
        with self.assertRaises(PermissionError):
            link("commit", digest, execute)
        for scope in (("commit", plant + ".other", body), ("compensate", plant, body),
                      ("commit", plant, dict(body, bypass_cache=False))):
            with self.assertRaises(PermissionError), link.signed(headers, *scope):
                self.fail("Modified command accepted")
        headers[HEADER] = headers[HEADER]
        with self.assertRaises(PermissionError), link.signed(headers, "commit", plant, body):
            self.fail("Duplicate signature accepted")
        self.assertEqual(calls, [True])
