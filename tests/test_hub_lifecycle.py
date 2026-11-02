"""The gateway must never command the robot without a user action.

Two regressions are pinned here, because a robot that moves when the gateway starts or stops
is the failure mode the owner actually hit:

* **startup is read-only** - connecting sends only the state/map queries the gateway needs
  (map reads here); no `move`, `charge`, `clean_V2`, `setWorkMode` or `stationAction`;
* **shutdown is silent unless something is driving** - `move stop` is sent only when a manual
  pulse/turn sequence is still active; an idle or docked robot receives no command.

Both use a fake transport, so no robot, account or network is involved.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import simmaps  # noqa: E402
from server.hub import RobotHub, Settings  # noqa: E402

#: Commands that can move the robot or the station. None may be sent on startup.
MOTION_COMMANDS = frozenset({"move", "charge", "clean_V2", "setWorkMode", "stationAction"})

#: Everything the gateway may send while starting: the map reads it needs for the floorplan.
STARTUP_READS = frozenset({"getCachedMapInfo", "getMapInfo_V2", "getMapSet_V2"})


class FakeTransport:
    """Records every command the hub sends; answers map reads from the simulator payloads."""

    simulated = False
    device_info = {
        "did": "fake",
        "name": "fake",
        "class": "twunby",
        "model": "FAKE",
        "ui_logic": "fake",
        "profile_supported": True,
    }

    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send(self, rcp: str, body: object = None) -> dict:
        self.sent.append((rcp, body))
        return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}

    async def send_map(self, rcp: str, body: object = None) -> dict:
        self.sent.append((rcp, body))
        if rcp == "getCachedMapInfo":
            return simmaps.cached_map_info_reply()
        if rcp == "getMapInfo_V2":
            return simmaps.map_info_reply()
        if rcp == "getMapSet_V2":
            set_type = str((body or {}).get("type", "ar")) if isinstance(body, dict) else "ar"
            return simmaps.map_set_reply(set_type)
        return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}

    def on(self, event_type: type, callback: object) -> object:
        return lambda: None


class LifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(simulate=False, map_cache_dir=Path(self.tmp.name))
        self.transport = FakeTransport()
        patcher = patch("server.hub.CloudTransport", return_value=self.transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _startup_sent(self) -> list[tuple[str, object]]:
        async def scenario() -> list[tuple[str, object]]:
            hub = RobotHub(self.settings)
            await hub.start()
            sent = list(self.transport.sent)
            await hub.close()
            return sent

        return asyncio.run(scenario())

    def test_startup_is_read_only(self) -> None:
        sent = self._startup_sent()
        self.assertTrue(sent, "startup should load the map")
        rcps = {rcp for rcp, _ in sent}
        self.assertFalse(rcps & MOTION_COMMANDS, f"startup sent motion commands: {rcps & MOTION_COMMANDS}")
        self.assertTrue(rcps <= STARTUP_READS, f"startup sent unexpected commands: {rcps - STARTUP_READS}")
        self.assertIn("getCachedMapInfo", rcps)

    def test_idle_shutdown_sends_no_robot_command(self) -> None:
        async def scenario() -> tuple[list[tuple[str, object]], bool]:
            hub = RobotHub(self.settings)
            await hub.start()
            self.transport.sent.clear()
            await hub.close()
            return list(self.transport.sent), self.transport.stopped

        sent, stopped = asyncio.run(scenario())
        self.assertEqual(sent, [], f"idle shutdown commanded the robot: {sent}")
        self.assertTrue(stopped, "the transport session must still be closed")

    def test_shutdown_with_a_running_manual_sequence_sends_stop(self) -> None:
        async def scenario() -> list[tuple[str, object]]:
            hub = RobotHub(self.settings)
            await hub.start()
            self.transport.sent.clear()
            hub._set_driving("forward")  # noqa: SLF001 - the single-writer helper is the contract
            await hub.close()
            return list(self.transport.sent)

        sent = asyncio.run(scenario())
        self.assertIn(("move", {"act": "stop"}), sent)


if __name__ == "__main__":
    unittest.main()
