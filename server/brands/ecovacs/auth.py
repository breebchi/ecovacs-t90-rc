"""Ecovacs login for accounts hit by error 1013.

The problem
-----------
The library logs in through `v1/private/.../user/login`, which Ecovacs now answers with

    1013 "Please update to the latest version to continue."

That is not a version complaint and not a bad password: it is a *risk check* on an
unfamiliar client device. Bumping `appVersion` does not clear it, and the library's
device-verification path does not satisfy it either — the next login is rejected again
(upstream DeebotUniverse/client.py#1705, #1777).

The fix
-------
The phone app uses a newer flow: `v2/.../user/login2` with the account and the password
RSA-encrypted, returning `loginResult: HIGH_RISK` plus a `riskTicket` for unknown devices.
You then ask for an emailed code and complete the login with `user/loginByRiskVerify`.

That is what this module does. It is a port of the (still unmerged) upstream PR #1920, but
instead of forking or patching the library, it reuses the library's *own* signing, RSA and
response-parsing helpers, then hands the resulting `AccountCredentials` to a stock
`Authenticator`. Everything downstream — portal credentials, MQTT, device list — is
untouched upstream code.

Because the credentials are cached, this handshake happens once: later runs mint portal
credentials from the access token and never touch the endpoint that returns 1013.

Caveat: the helpers reused here are private (`_AuthClient.__sign` and friends). They are
stable *for the version pinned in requirements.txt*; re-check after upgrading deebot-client,
and delete this module once upstream merges the flow.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from aiohttp import ClientSession
from deebot_client.authentication import (
    _CLIENT_KEY,
    _CLIENT_SECRET,
    _AuthClient,
    Authenticator,
    RestConfiguration,
    create_rest_config,
)
from deebot_client.exceptions import AuthenticationError
from deebot_client.models import AccountCredentials
from deebot_client.util import md5

_LOGGER = logging.getLogger("auth")

# The version string the app presents. Must be recent enough for login2 to be served.
APP_VERSION = os.environ.get("ECOVACS_APP_VERSION", "3.16.1")
ACCOUNT_FILE_VAR = "ECOVACS_ACCOUNT_FILE"
DEFAULT_ACCOUNT_FILE = ".ecovacs-account.json"


# --------------------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------------------
def account_file_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    override = os.environ.get(ACCOUNT_FILE_VAR)
    if override:
        return Path(override).expanduser()
    return Path.cwd() / DEFAULT_ACCOUNT_FILE


def load_account(email: str, path: Path | None = None) -> AccountCredentials | None:
    """Read cached account credentials for this e-mail, if they exist."""
    candidate = account_file_path(path)
    if not candidate.is_file():
        return None
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _LOGGER.warning("ignoring unreadable credential cache %s", candidate)
        return None
    if not isinstance(data, dict) or data.get("email") != email:
        return None
    token, user_id = data.get("access_token"), data.get("user_id")
    if not (isinstance(token, str) and isinstance(user_id, str) and token and user_id):
        return None
    return AccountCredentials(access_token=token, user_id=user_id)


def save_account(email: str, credentials: AccountCredentials, path: Path | None = None) -> Path:
    """Cache account credentials so future runs never need the password."""
    candidate = account_file_path(path)
    payload = {
        "email": email,
        "access_token": credentials.access_token,
        "user_id": credentials.user_id,
        "saved_at": int(time.time()),
    }
    candidate.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        candidate.chmod(0o600)
    except OSError:
        _LOGGER.debug("could not chmod %s", candidate)
    return candidate


# --------------------------------------------------------------------------------------
# wiring
# --------------------------------------------------------------------------------------
def create_authenticator(
    session: ClientSession,
    *,
    device_id: str,
    country: str,
    email: str,
    password: str,
) -> tuple[Authenticator, RestConfiguration]:
    """Build the library authenticator, seeded with cached account credentials if any."""
    rest = create_rest_config(session, device_id=device_id, alpha_2_country=country)
    stored = load_account(email)
    if stored is not None:
        _LOGGER.debug("using cached account credentials")
    authenticator = Authenticator(rest, email, md5(password), account_credentials=stored)
    return authenticator, rest


# --------------------------------------------------------------------------------------
# the v2 login
# --------------------------------------------------------------------------------------
def private_url(meta: dict[str, str], login_url: str, endpoint: str, api_version: str) -> str:
    """`/{version}/private/{country}/{lang}/{deviceId}/{appCode}/{appVersion}/{channel}/{deviceType}/{endpoint}`"""
    segments = [
        "private",
        meta["country"],
        meta["lang"],
        meta["deviceId"],
        meta["appCode"],
        meta["appVersion"],
        meta["channel"],
        meta["deviceType"],
        endpoint,
    ]
    return urljoin(login_url, "/" + api_version + "/" + "/".join(segments))


async def _post(
    client: _AuthClient, endpoint: str, params: dict[str, Any], *, api_version: str
) -> Any:
    """Signed POST to a private endpoint, reusing the library's signing and parsing."""
    url = private_url(client._meta, client._config.login_url, endpoint, api_version)
    metadata = _AuthClient._AuthClient__request_metadata()
    signed = _AuthClient._AuthClient__sign(
        {**params, **metadata}, client._meta, _CLIENT_KEY, _CLIENT_SECRET
    )
    return await client._AuthClient__do_auth_response(url, signed)


def _expect_dict(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AuthenticationError(f"unexpected {what} response")
    return value


class Login2Client:
    """The app's password login, including the emailed risk check.

    Typical use:

        client = Login2Client(rest, email, password)
        if await client.login() is None:          # flagged as a high-risk login
            await client.request_code()           # Ecovacs e-mails a code
            await client.complete_verification(input("code: "))

    `login()` returns the credentials on success, or None when a verification code is
    needed. The two-step shape keeps this testable and keeps `input()` out of the library.
    """

    def __init__(self, rest: RestConfiguration, account_id: str, password: str) -> None:
        self._account_id = account_id
        self._password = password
        self._client = _AuthClient(rest, account_id, md5(password))
        self._client._meta["appVersion"] = APP_VERSION
        self._risk_ticket: str | None = None
        self._verify_id: str | None = None
        self._credentials: AccountCredentials | None = None

    @property
    def credentials(self) -> AccountCredentials | None:
        return self._credentials

    @property
    def verification_required(self) -> bool:
        return self._risk_ticket is not None

    async def login(self) -> AccountCredentials | None:
        """Start a password login. Returns None when an email code is required."""
        self._risk_ticket = self._verify_id = None
        data = _expect_dict(
            await self._post(
                "user/login2",
                {
                    "encryptAccount": await self._encrypt(self._account_id),
                    "encryptPwd": await self._encrypt(self._password),
                },
                api_version="v2",
            ),
            "login2",
        )
        result = data.get("loginResult")
        if result == "HIGH_RISK":
            ticket = data.get("riskTicket")
            if not isinstance(ticket, str) or not ticket:
                raise AuthenticationError("login flagged as risky but no riskTicket returned")
            self._risk_ticket = ticket
            _LOGGER.info("Ecovacs flagged this device (%s); an emailed code is required", data.get("loginRiskScene"))
            return None
        if result != "SUCCESS":
            raise AuthenticationError(f"login rejected by Ecovacs ({result})")
        return self._accept(data)

    async def request_code(self) -> None:
        """Ask Ecovacs to e-mail a verification code to the account address."""
        data = await self._post(
            "user/sendEmailVerifyCode",
            {
                "encryptEmail": await self._encrypt(self._account_id),
                "verifyType": "EMAIL_LOGIN_RISK_CHECK" if self._risk_ticket else "EMAIL_VERIFY_DEVICE",
                "supportChar": "N",
                "isForce": "N",
            },
            api_version="v1",
        )
        verify_id = data.get("verifyId") if isinstance(data, dict) else None
        if not isinstance(verify_id, str) or not verify_id:
            raise AuthenticationError("verification code requested but no verifyId returned")
        self._verify_id = verify_id

    async def complete_verification(self, code: str) -> AccountCredentials:
        """Finish the risky login with the code from the e-mail."""
        if not self._risk_ticket or not self._verify_id:
            raise AuthenticationError("call request_code() before completing verification")
        data = _expect_dict(
            await self._post(
                "user/loginByRiskVerify",
                {
                    "riskTicket": self._risk_ticket,
                    "encryptEmail": await self._encrypt(self._account_id),
                    "verifyId": self._verify_id,
                    "verifyCode": code.strip(),
                },
                api_version="v2",
            ),
            "loginByRiskVerify",
        )
        credentials = self._accept(data)
        self._risk_ticket = self._verify_id = None
        return credentials

    # -- internals -------------------------------------------------------------------
    def _accept(self, data: dict[str, Any]) -> AccountCredentials:
        try:
            self._credentials = AccountCredentials(
                access_token=str(data["accessToken"]), user_id=str(data["uid"])
            )
        except KeyError as ex:
            raise AuthenticationError("login response is missing accessToken/uid") from ex
        return self._credentials

    async def _encrypt(self, value: str) -> str:
        return await self._client._AuthClient__encrypt_account(value)

    async def _post(self, endpoint: str, params: dict[str, Any], *, api_version: str) -> Any:
        return await _post(self._client, endpoint, params, api_version=api_version)
