"""Tests for the v2 login / risk-verify flow.

Run: .venv/bin/python -m unittest discover -s tests -p "test_*.py" -v

The HTTP layer is replaced wholesale, so these exercise the state machine only: which
endpoint gets called, with which API version, and what happens for SUCCESS, HIGH_RISK and
a hard rejection. The RSA/signing internals are the library's own and are not re-tested.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.brands.ecovacs import auth  # noqa: E402
from deebot_client.authentication import RestConfiguration  # noqa: E402
from deebot_client.exceptions import AuthenticationError  # noqa: E402
from deebot_client.models import AccountCredentials  # noqa: E402


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def make_rest() -> RestConfiguration:
    return RestConfiguration(
        session=None,  # never used: _post is stubbed
        device_id="dev1234",
        country="DE",
        portal_url="https://portal-eu.ecouser.net",
        login_url="https://gl-de-api.ecovacs.com",
        auth_code_url="https://gl-de-openapi.ecovacs.com",
    )


class FakeLoginClient(auth.Login2Client):
    """Skips the RSA public-key fetch, which would need the network.

    Encryption is replaced with a digest so tests can assert *that* a value was encrypted
    without the plaintext ever appearing in the payload.
    """

    async def _encrypt(self, value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()


class Login2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.responses: dict[str, object] = {}
        self._patcher = patch.object(auth, "_post", self._fake_post)
        self._patcher.start()

    def tearDown(self) -> None:
        self._patcher.stop()

    async def _fake_post(self, client, endpoint, params, *, api_version):  # noqa: ANN001
        self.calls.append((endpoint, api_version, dict(params)))
        return self.responses[endpoint]

    def client(self) -> FakeLoginClient:
        return FakeLoginClient(make_rest(), "me@example.com", "s3cret")

    # -- URL construction ------------------------------------------------------------
    def test_private_url_shape(self) -> None:
        meta = {
            "country": "de",
            "lang": "EN",
            "deviceId": "dev1234",
            "appCode": "global_e",
            "appVersion": "3.16.1",
            "channel": "google_play",
            "deviceType": "1",
        }
        url = auth.private_url(meta, "https://gl-de-api.ecovacs.com", "user/login2", "v2")
        self.assertEqual(
            url,
            "https://gl-de-api.ecovacs.com/v2/private/de/EN/dev1234/global_e/3.16.1"
            "/google_play/1/user/login2",
        )

    # -- success ---------------------------------------------------------------------
    def test_successful_login(self) -> None:
        self.responses["user/login2"] = {
            "loginResult": "SUCCESS",
            "accessToken": "token-abc",
            "uid": "u-1",
        }
        credentials = self.client().login()
        credentials = self._run(credentials)

        self.assertEqual(credentials, AccountCredentials(access_token="token-abc", user_id="u-1"))
        endpoint, api_version, params = self.calls[0]
        self.assertEqual((endpoint, api_version), ("user/login2", "v2"))
        self.assertEqual(params["encryptAccount"], _digest("me@example.com"))
        self.assertEqual(params["encryptPwd"], _digest("s3cret"))
        # the plaintext password must never travel in the payload
        self.assertNotIn("s3cret", repr(params))

    # -- high risk -------------------------------------------------------------------
    def test_high_risk_then_email_code(self) -> None:
        self.responses["user/login2"] = {
            "loginResult": "HIGH_RISK",
            "riskTicket": "ticket-1",
            "loginRiskScene": "NEW_DEVICE",
        }
        self.responses["user/sendEmailVerifyCode"] = {"verifyId": "verify-1"}
        self.responses["user/loginByRiskVerify"] = {
            "accessToken": "token-xyz",
            "uid": "u-2",
        }
        client = self.client()

        self.assertIsNone(self._run(client.login()))
        self.assertTrue(client.verification_required)

        self._run(client.request_code())
        endpoint, api_version, params = self.calls[-1]
        self.assertEqual((endpoint, api_version), ("user/sendEmailVerifyCode", "v1"))
        self.assertEqual(params["verifyType"], "EMAIL_LOGIN_RISK_CHECK")

        credentials = self._run(client.complete_verification("  123456 "))
        self.assertEqual(credentials, AccountCredentials(access_token="token-xyz", user_id="u-2"))

        endpoint, api_version, params = self.calls[-1]
        self.assertEqual((endpoint, api_version), ("user/loginByRiskVerify", "v2"))
        self.assertEqual(params["riskTicket"], "ticket-1")
        self.assertEqual(params["verifyId"], "verify-1")
        self.assertEqual(params["verifyCode"], "123456")  # stripped
        self.assertFalse(client.verification_required)

    def test_high_risk_without_ticket_is_an_error(self) -> None:
        self.responses["user/login2"] = {"loginResult": "HIGH_RISK"}
        with self.assertRaises(AuthenticationError):
            self._run(self.client().login())

    def test_rejected_login(self) -> None:
        self.responses["user/login2"] = {"loginResult": "FORBIDDEN"}
        with self.assertRaises(AuthenticationError) as ctx:
            self._run(self.client().login())
        self.assertIn("FORBIDDEN", str(ctx.exception))

    def test_complete_without_requesting_a_code(self) -> None:
        self.responses["user/login2"] = {"loginResult": "HIGH_RISK", "riskTicket": "t"}
        client = self.client()
        self._run(client.login())
        with self.assertRaises(AuthenticationError):
            self._run(client.complete_verification("123456"))

    def test_request_code_without_verify_id(self) -> None:
        self.responses["user/login2"] = {"loginResult": "HIGH_RISK", "riskTicket": "t"}
        self.responses["user/sendEmailVerifyCode"] = {}
        client = self.client()
        self._run(client.login())
        with self.assertRaises(AuthenticationError):
            self._run(client.request_code())

    # -- helpers ---------------------------------------------------------------------
    def _run(self, coroutine):
        import asyncio

        return asyncio.run(coroutine)


class AccountCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "account.json"
        self.credentials = AccountCredentials(access_token="tok", user_id="uid")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_roundtrip(self) -> None:
        auth.save_account("me@example.com", self.credentials, self.path)
        self.assertEqual(auth.load_account("me@example.com", self.path), self.credentials)

    def test_file_is_private(self) -> None:
        auth.save_account("me@example.com", self.credentials, self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_wrong_email_is_ignored(self) -> None:
        auth.save_account("me@example.com", self.credentials, self.path)
        self.assertIsNone(auth.load_account("other@example.com", self.path))

    def test_missing_and_corrupt_files(self) -> None:
        self.assertIsNone(auth.load_account("me@example.com", self.path))
        self.path.write_text("{not json")
        self.assertIsNone(auth.load_account("me@example.com", self.path))

    def test_incomplete_record_is_ignored(self) -> None:
        self.path.write_text('{"email": "me@example.com", "access_token": ""}')
        self.assertIsNone(auth.load_account("me@example.com", self.path))


if __name__ == "__main__":
    unittest.main()
