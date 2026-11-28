"""get_credentials never waits for a browser sign-in it was not allowed to wait for.

Regression for the 2026-11-26 run: Google refused the stored refresh token
(invalid_grant), get_credentials fell back to flow.run_local_server() with no
timeout, and the scheduled run waited 44 hours for a browser sign-in.
Run: .venv/bin/python -m tests.test_drive_auth
"""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from google.auth.exceptions import RefreshError
from google_auth_oauthlib.flow import WSGITimeoutError

from core import drive


class _DeadCreds:
    """Stored credentials whose refresh token Google refuses."""
    valid = False
    expired = True
    refresh_token = "dead"

    def refresh(self, _request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")


class _FreshCreds:
    valid = True

    def to_json(self):
        return '{"token": "fresh"}'


class _NotATty(io.StringIO):
    def isatty(self):
        return False


class _Tty(io.StringIO):
    def isatty(self):
        return True


class GetCredentials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = Path(tmp.name) / "token.json"
        self.token.write_text('{"token": "old"}')
        self.flow = mock.Mock()
        self.flow.run_local_server.return_value = _FreshCreds()
        for target, value in (
            ("core.drive.TOKEN_PATH", self.token),
            ("core.drive.Credentials.from_authorized_user_file",
             mock.Mock(return_value=_DeadCreds())),
            ("core.drive.InstalledAppFlow.from_client_secrets_file",
             mock.Mock(return_value=self.flow)),
        ):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, env=None, stdin=None):
        environ = {k: v for k, v in os.environ.items() if k != drive.INTERACTIVE_ENV}
        if env is not None:
            environ[drive.INTERACTIVE_ENV] = env
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch("sys.stdin", stdin or _NotATty()):
            return drive.get_credentials()

    def test_unattended_dead_token_raises_without_browser(self):
        with self.assertRaises(drive.DriveAuthRequired) as cm:
            self._run()
        self.flow.run_local_server.assert_not_called()
        self.assertIn("invalid_grant", str(cm.exception))
        self.assertEqual(self.token.read_text(), '{"token": "old"}')

    def test_unattended_missing_token_raises_without_browser(self):
        self.token.unlink()
        with self.assertRaises(drive.DriveAuthRequired):
            self._run()
        self.flow.run_local_server.assert_not_called()

    def test_env_allows_signin_with_that_timeout(self):
        self._run(env="300")
        self.flow.run_local_server.assert_called_once_with(port=0, timeout_seconds=300)
        self.assertEqual(self.token.read_text(), '{"token": "fresh"}')

    def test_terminal_allows_signin_with_a_timeout(self):
        self._run(stdin=_Tty())
        self.flow.run_local_server.assert_called_once_with(
            port=0, timeout_seconds=drive._TTY_SIGNIN_TIMEOUT)

    def test_bad_or_zero_env_does_not_allow_signin(self):
        for raw in ("0", "-5", "yes"):
            with self.subTest(raw=raw), self.assertRaises(drive.DriveAuthRequired):
                self._run(env=raw, stdin=_Tty())
        self.flow.run_local_server.assert_not_called()

    def test_signin_timeout_raises_and_keeps_old_token(self):
        self.flow.run_local_server.side_effect = WSGITimeoutError("timed out")
        with self.assertRaises(drive.DriveAuthRequired) as cm:
            self._run(env="2")
        self.assertIn("within 2s", str(cm.exception))
        self.assertEqual(self.token.read_text(), '{"token": "old"}')


if __name__ == "__main__":
    unittest.main()
