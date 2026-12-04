"""Only the read-only MariaDB readiness probe may retry before cloning."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

from tests.integration import native_rework_site as site


NOT_YET_VALID = "ERROR 2026 (HY000): TLS/SSL error: certificate is not yet valid"


class NativeCloneTests(TestCase):
    def setUp(self):
        self.docker = self.enterContext(patch.object(site, "_docker"))
        self.sleep = self.enterContext(patch.object(site, "sleep"))
        self.popen = self.enterContext(patch.object(site.subprocess, "Popen"))
        self.dump, self.restore = MagicMock(), MagicMock()
        self.dump.wait.return_value = self.restore.returncode = 0
        self.restore.communicate.return_value = (None, b"")
        self.popen.side_effect = [self.dump, self.restore]
        for proc in (self.dump, self.restore):
            proc.__enter__.return_value = proc

    def test_new_certificate_waits_before_starting_either_process(self):
        def probe(*args):
            self.popen.assert_not_called()
            self.assertEqual(args[:2], ("exec", "target"))
            self.assertIn("SELECT 1", " ".join(args))
            if self.docker.call_count == 1:
                raise RuntimeError(NOT_YET_VALID)

        self.docker.side_effect = probe
        site._clone_database("target", "source")
        self.assertEqual(self.docker.call_count, 2)
        self.sleep.assert_called_once()
        self.assertEqual(self.popen.call_count, 2)

    def test_permanent_tls_error_fails_immediately(self):
        self.docker.side_effect = RuntimeError("ERROR 2026 (HY000): TLS/SSL error: certificate has expired")
        with self.assertRaisesRegex(RuntimeError, "has expired"):
            site._clone_database("target", "source")
        self.docker.assert_called_once()
        self.sleep.assert_not_called()
        self.popen.assert_not_called()

    def test_persistent_clock_skew_stops_before_dump(self):
        self.docker.side_effect = RuntimeError(NOT_YET_VALID)
        with patch.object(site, "monotonic", side_effect=[0, 77, 100]):
            with self.assertRaisesRegex(RuntimeError, "not yet valid"):
                site._clone_database("target", "source")
        self.sleep.assert_called_once()
        self.popen.assert_not_called()

    def test_failed_import_is_never_replayed(self):
        self.restore.returncode = 1
        self.restore.communicate.return_value = (None, NOT_YET_VALID.encode())
        with self.assertRaisesRegex(RuntimeError, "clone failed"):
            site._clone_database("target", "source")
        self.sleep.assert_not_called()
        self.assertEqual(self.popen.call_count, 2)

    def test_exited_empty_container_is_replaced_before_any_copy(self):
        start = MagicMock(side_effect=["old", "new"])
        self.docker.side_effect = [RuntimeError("not running"), b'{"Status":"exited","ExitCode":1,"OOMKilled":false}', b""]
        with patch.object(site, "_startup_reason", return_value="database initialization"):
            self.assertEqual(site._empty_database(start, "disposable"), "new")
        self.assertEqual(start.call_count, 2)
        self.popen.assert_not_called()

    def test_never_retry_oom_or_recreate_indefinitely(self):
        for oom, count in ((True, 1), (False, 2)):
            start = MagicMock(return_value="owned")
            state = b'{"Status":"exited","ExitCode":1,"OOMKilled":' + (b'true}' if oom else b'false}')
            self.docker.side_effect = [RuntimeError("not running"), state]*2
            with patch.object(site, "_startup_reason", return_value="database initialization"):
                with self.assertRaisesRegex(RuntimeError, "exited"):
                    site._empty_database(start, "disposable")
            self.assertEqual(start.call_count, count)
        self.popen.assert_not_called()
