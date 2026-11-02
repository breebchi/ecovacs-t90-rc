#!/usr/bin/env python3
"""One-time interactive login, for accounts blocked by Ecovacs error 1013.

    .venv/bin/python tools/login.py

Reads `.env`, completes the app's `login2` flow (e-mailing you a code if Ecovacs decides
this is a new device), caches the resulting account credentials in `.ecovacs-account.json`
(chmod 600, gitignored), and then verifies by listing the robots on the account.

After this succeeds, `tools/probe.py` and the webapp authenticate from the cache and never
touch the password endpoint that returns 1013 again. Re-run this only if the cached token
dies (Ecovacs will invalidate it eventually).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiohttp import ClientError, ClientSession  # noqa: E402
from deebot_client.api_client import ApiClient  # noqa: E402
from deebot_client.authentication import Authenticator, create_rest_config  # noqa: E402
from deebot_client.exceptions import (  # noqa: E402
    AuthenticationError,
    DeebotError,
    InvalidAuthenticationError,
)
from deebot_client.util import md5  # noqa: E402

from server.brands.ecovacs.auth import (  # noqa: E402
    Login2Client,
    account_file_path,
    load_account,
    save_account,
)
from server.brands.ecovacs.config import EcovacsSettings, client_device_id  # noqa: E402
from server.env import load_env_file  # noqa: E402


def prompt_code() -> str:
    """Read the e-mailed code, refusing to hang silently in a non-interactive shell."""
    if not sys.stdin.isatty():
        sys.exit(
            "a verification code is required but stdin is not a terminal.\n"
            "Run this from a real terminal so you can type the code."
        )
    try:
        return input("Verification code from the e-mail: ").strip()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\naborted")


async def describe(auth: Authenticator) -> None:
    devices = await ApiClient(auth).get_devices()
    print("\nrobots on this account:")
    if not (devices.mqtt or devices.xmpp or devices.not_supported):
        print("  (none)")
    for device in devices.mqtt:
        api = device.api
        print(
            f"  · {api.get('deviceName')}\n"
            f"      class={api.get('class')}  model={api.get('model')}\n"
            f"      did={api.get('did')}  supported=yes"
        )
    for api in devices.not_supported:
        print(
            f"  ! {api.get('deviceName')}\n"
            f"      class={api.get('class')}  model={api.get('model')}\n"
            f"      supported=NO — no capability profile in this deebot-client release"
        )
    for api in devices.xmpp:
        print(f"  ? {api.get('deviceName')} (legacy XMPP transport, class={api.get('class')})")


async def run() -> int:
    cfg = EcovacsSettings()
    if not cfg.email or not cfg.password:
        print("fill in ECOVACS_EMAIL and ECOVACS_PASSWORD in .env first", file=sys.stderr)
        return 1

    device_id = client_device_id(cfg.client_id_file)
    async with ClientSession() as session:
        rest = create_rest_config(session, device_id=device_id, alpha_2_country=cfg.country)

        # 1. Cached credentials? Then nothing to do.
        stored = load_account(cfg.email)
        if stored is not None:
            print(f"found cached credentials in {account_file_path()}")
            cached_auth = Authenticator(rest, cfg.email, md5(cfg.password), account_credentials=stored)
            try:
                await cached_auth.authenticate()
                await describe(cached_auth)
                print("\ncached credentials still work — no login needed.")
                return 0
            except (AuthenticationError, DeebotError):
                print("cached credentials are no longer valid; doing a fresh login.")

        # 2. Fresh login through the app's v2 flow.
        print(f"logging in as {cfg.email} (country {cfg.country}, device {device_id})")
        client = Login2Client(rest, cfg.email, cfg.password)
        try:
            credentials = await client.login()
            if credentials is None:
                print("Ecovacs wants to verify this device.")
                # Check for a terminal *before* asking for a code, so we never send an
                # e-mail whose code this process has no way to read.
                if not sys.stdin.isatty():
                    sys.exit(
                        "a verification code is required, but stdin is not a terminal.\n"
                        "Run this from a real terminal so you can type the code."
                    )
                await client.request_code()
                print("sent a code to the e-mail address on the account (check spam).")
                credentials = await client.complete_verification(prompt_code())
        except InvalidAuthenticationError:
            print("Ecovacs rejected the e-mail/password combination.", file=sys.stderr)
            return 2
        except AuthenticationError as exc:
            print(f"login failed: {exc}", file=sys.stderr)
            return 3

        path = save_account(cfg.email, credentials)
        print(f"saved credentials to {path} (chmod 600, gitignored)")

        # 3. Verify the creds actually mint portal credentials + a device list.
        auth = Authenticator(
            rest, cfg.email, md5(cfg.password), account_credentials=credentials
        )
        try:
            await auth.authenticate()
            await describe(auth)
        except (AuthenticationError, DeebotError) as exc:
            print(f"saved, but verification failed: {exc}", file=sys.stderr)
            return 4
        finally:
            await auth.teardown()

    print("\nDone. Next: .venv/bin/python tools/probe.py devices")
    return 0


def main() -> int:
    load_env_file()
    try:
        return asyncio.run(run())
    except ClientError as exc:
        print(f"network error talking to Ecovacs: {exc}", file=sys.stderr)
        return 5
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
