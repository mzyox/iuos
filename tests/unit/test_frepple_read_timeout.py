"""A server-side request timeout may be retried once for an uncached GET only."""
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from iuos.adapters._frepple_web import FreppleGridWriter
from iuos.adapters.http_client import AdapterError


class FreppleReadTimeout(TestCase):
    path = "/api/input/manufacturingorder/"
    url = "http://localhost" + path + "?page=2"

    def setUp(self):
        self.grid = FreppleGridWriter("http://localhost", "u", "p")
        self.opener = Mock()
        self.grid._login = (self.opener, "csrf")

    def timeout(self):
        return HTTPError(self.url, 408, "Timed out", {}, BytesIO())

    def test_single_timeout_reissues_exact_get_against_current_server(self):
        reply = BytesIO(b'{"count": 3}')
        reply.geturl = lambda: self.url
        self.opener.open.side_effect = [self.timeout(), reply]
        self.assertEqual(self.grid.read_json(self.path, {"page": 2}, 10), {"count": 3})
        self.assertEqual(len(self.opener.open.call_args_list), 2)
        for call in self.opener.open.call_args_list:
            req, = call.args
            self.assertEqual((req.get_method(), req.full_url, req.get_header("Cache-control")),
                             ("GET", self.url, "no-cache"))

    def test_repeated_timeout_still_fails(self):
        self.opener.open.side_effect = [self.timeout(), self.timeout()]
        with self.assertRaises(AdapterError) as error:
            self.grid.read_json(self.path, {"page": 2}, 10)
        self.assertEqual((error.exception.status, self.opener.open.call_count), (408, 2))

    def test_ambiguous_write_is_never_replayed_on_timeout(self):
        with patch.object(self.grid, "_upload_csv", side_effect=AdapterError("timeout", status=408)) as upload:
            with self.assertRaises(AdapterError):
                self.grid.write({}, create=True)
            upload.assert_called_once()
