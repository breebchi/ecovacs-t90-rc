"""The real Ecovacs link: REST login, one robot, and the cloud MQTT session.

This is a `server.robot.driver.RobotLink` implementation: it moves bytes and native events,
nothing else. Choosing a model profile, translating acts and shaping command results is the
driver's job — that separation is what keeps the deebot-client API out of the gateway core.

The broker pushes exactly one client per `client_device_id`, so this process is the single
writer. `on()` is safe to call before `start()`: listeners registered while the device is
still being constructed are buffered and attached once the MQTT device exists. The deebot
event bus replays each event type's last value to a fresh subscriber, so a battery/pose
publish that raced the subscription is not lost.
"""

from __future__ import annotations

import logging
from typing import Any

from aiohttp import ClientSession
from deebot_client.api_client import ApiClient
from deebot_client.authentication import Authenticator
from deebot_client.commands.json.custom import CustomCommand
from deebot_client.commands.json.map import GetCachedMapInfo, GetMapInfoV2, GetMapSetV2
from deebot_client.commands.json.pos import GetPos
from deebot_client.commands.json.work_state import GetWorkState
from deebot_client.device import Device
from deebot_client.exceptions import DeviceVerificationRequiredError
from deebot_client.hardware import get_static_device_info
from deebot_client.models import DeviceInfo
from deebot_client.mqtt_client import MqttClient, create_mqtt_config

from .auth import create_authenticator
from .config import EcovacsSettings, client_device_id

_LOGGER = logging.getLogger("ecovacs.link")


class CloudLink:
    """Ecovacs cloud link: REST login, device pick, then the ngiot MQTT session."""

    simulated = False

    def __init__(self, settings: EcovacsSettings) -> None:
        self._settings = settings
        self._session: ClientSession | None = None
        self._auth: Authenticator | None = None
        self._device: Device | None = None
        self._mqtt: MqttClient | None = None
        self._pending: list[tuple[type, Any]] = []
        #: Filled in by `start()`; `None` until the cloud says which robot this is.
        self.device_class: str | None = None
        self.device_info: dict[str, Any] = {}

    async def start(self) -> None:
        cfg = self._settings
        if not cfg.email or not cfg.password:
            raise RuntimeError("ECOVACS_EMAIL / ECOVACS_PASSWORD are not set")
        self._session = ClientSession()
        await self._session.__aenter__()
        self._auth, _rest = create_authenticator(
            self._session,
            device_id=client_device_id(cfg.client_id_file),
            country=cfg.country,
            email=cfg.email,
            password=cfg.password,
        )
        try:
            found = await ApiClient(self._auth).get_devices()
        except DeviceVerificationRequiredError as exc:
            raise RuntimeError(
                "Ecovacs requires device verification (error 1013). "
                "Run `.venv/bin/python tools/login.py` once to complete it."
            ) from exc
        # `get_devices()` splits robots by whether this release has a capability profile
        # for their `class`; unknown classes land in `not_supported`, not in `mqtt`.
        supported = [device.api for device in found.mqtt]
        unsupported = list(found.not_supported)
        if not supported and not unsupported:
            raise RuntimeError("no robots on this account")
        info = self._pick(supported or unsupported)

        device_class = str(info.get("class"))
        static = await get_static_device_info(device_class)
        profile_supported = static is not None
        if static is None:
            # Unknown class: borrow the configured profile so commands can still be sent.
            # The model-profile layer independently marks the borrowed capability set as
            # unsupported, so the API/UI can warn instead of pretending a match.
            static = await get_static_device_info(cfg.force_class)
            if static is None:
                raise RuntimeError(
                    f"device class {device_class!r} has no profile, and the fallback "
                    f"{cfg.force_class!r} does not exist either"
                )
            _LOGGER.warning(
                "class %s is unknown to this deebot-client; borrowing the %s profile so "
                "commands can still be sent (capabilities may be wrong)",
                device_class,
                cfg.force_class,
            )
        self.device_class = device_class
        # Exactly the keys the pre-refactor gateway published under state.device.
        self.device_info = {
            "did": info.get("did"),
            "name": info.get("deviceName"),
            "class": device_class,
            "model": info.get("model"),
            "ui_logic": info.get("UILogicId"),
            "profile_supported": profile_supported,
        }
        self._device = Device(DeviceInfo(api=info, static=static), self._auth)
        self._mqtt = MqttClient(
            create_mqtt_config(
                device_id=client_device_id(cfg.client_id_file), country=cfg.country
            ),
            self._auth,
        )
        await self._device.initialize(self._mqtt)
        # Listeners registered before the device existed are attached now.
        for event_type, callback in self._pending:
            self._device.events.subscribe(event_type, callback)

    def _pick(self, devices: list[dict[str, Any]]) -> dict[str, Any]:
        """Choose a robot. Input is always the raw device dicts (`DeviceInfo.api`)."""
        wanted = (self._settings.device or "").lower()
        if not wanted:
            if len(devices) > 1:
                names = ", ".join(
                    f"{d.get('deviceName')} ({str(d.get('did'))[:6]}…)" for d in devices
                )
                raise RuntimeError(f"several robots ({names}); set ECOVACS_DEVICE")
            return devices[0]
        for dev in devices:
            haystack = f"{dev.get('did', '')} {dev.get('deviceName', '')}".lower()
            if wanted in haystack:
                return dev
        raise RuntimeError(f"no robot matched ECOVACS_DEVICE={wanted!r}")

    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        if self._device is None:
            raise RuntimeError("link not started")
        reply = await self._device.execute_command(CustomCommand(rcp, body))
        return self._require_reply(rcp, reply)

    async def send_typed(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Run a read through its typed command so the reply becomes events.

        deebot-client's typed commands both answer and publish: `GetPos` notifies
        `PositionsEvent`, `GetWorkState` (via its `OnWorkState` handler) notifies
        `StateEvent`/`StationEvent`, the map commands notify the map/rooms events. A generic
        `CustomCommand` only notifies `CustomCommandEvent`, which is why the hub's motion
        tracker must not use `send()` for these reads. Unknown RCPs fall back to `send()`.
        """
        if self._device is None:
            raise RuntimeError("link not started")
        command = self._typed_command(rcp, body)
        if command is None:
            return await self.send(rcp, body)
        reply = await self._device.execute_command(command)
        return self._require_reply(rcp, reply)

    @staticmethod
    def _require_reply(rcp: str, reply: Any) -> dict[str, Any]:
        """Reject the empty response deebot-client returns when a command never arrived.

        `Command.execute` swallows transport errors (the HTTP relay can reset the
        connection) and returns `device_reached=False` with `raw_response={}`; its public
        `Device.execute_command` discards that flag. Treating `{}` as a success is how a
        swallowed `move`/`charge` looked accepted with code `0` (measured: a forward pulse
        logged `code: None` never moved the robot). A real reply always carries an envelope.
        """
        if isinstance(reply, dict) and reply:
            return reply
        raise RuntimeError(f"{rcp}: no reply from the robot (transport failure)")

    @staticmethod
    def _typed_command(rcp: str, body: Any) -> Any:
        """Build the deebot-client command for a typed read (`None` = not a typed read)."""
        args = body if isinstance(body, dict) else {}
        if rcp == "getPos":
            return GetPos()
        if rcp == "getWorkState":
            return GetWorkState()
        if rcp == "getCachedMapInfo":
            return GetCachedMapInfo()
        if rcp == "getMapInfo_V2":
            return GetMapInfoV2(str(args.get("mid", "")))
        if rcp == "getMapSet_V2":
            return GetMapSetV2(str(args.get("mid", "")), str(args.get("type", "ar")))
        return None

    def on(self, event_type: type, callback: Any) -> Any:
        self._pending.append((event_type, callback))
        if self._device is None:
            return lambda: self._pending.remove((event_type, callback))
        return self._device.events.subscribe(event_type, callback)

    async def stop(self) -> None:
        for closer in (
            getattr(self._device, "teardown", None),
            getattr(self._mqtt, "disconnect", None),
            getattr(self._auth, "teardown", None),
        ):
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001 - best effort teardown
                    _LOGGER.debug("teardown step failed", exc_info=True)
        if self._session is not None:
            await self._session.__aexit__(None, None, None)


__all__ = ["CloudLink"]
