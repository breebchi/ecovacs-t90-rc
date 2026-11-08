"""Reusable offline adapter checks. No simulator reply is treated as a protocol oracle."""
from server.robot import (
    BatteryEvent, CleaningCapabilities, CommandResult, MapCapabilities, MotionCapabilities,
    Position, PositionsEvent, RobotCapabilities, RobotIdentity, StateEvent, UnsupportedCommand,
)
from support import FakeDriver, FakeMapProvider, FakeRobotLink


class StrictAdapter(FakeDriver):
    """Different protocol: exact turns, native centimetres, opaque IDs, no station."""

    def __init__(self):
        super().__init__(
            identity=RobotIdentity(brand="conformance", simulated=True, profile="exact-cm",
                                   profile_supported=True, profile_verified=False),
            capabilities=RobotCapabilities(
                motion=MotionCapabilities(acts=frozenset({"forward", "turnLeft", "turnRight"}),
                                          turn_style="instant"),
                cleaning=CleaningCapabilities(work_modes=frozenset({"vacuum"}),
                                               clean_types=frozenset({"rooms"})),
                map=MapCapabilities(available=True, rooms=True), pose=True,
                point_navigation=True, stop_motion=True, stop_cleaning_effect="hold",
            ),
            map_provider=FakeMapProvider(),
        )
        self.enforce_capabilities = True
        self.native = []
        self.map_provider.scene["rooms"] = [{"id": "west/01", "name": "West"}]
        self.initial_battery = BatteryEvent(battery=61)

    async def start(self):
        try:
            await super().start()
            await self.events.emit(self.initial_battery)
            await self.events.emit(StateEvent(state="idle"))
        except BaseException:
            await self.stop()
            raise

    async def _command(self, method, args, kwargs, body, *, rcp=None):
        allowed = {"move", "begin_turn", "stop_motion", "clean_rooms", "navigate_to_point",
                   "stop_cleaning", "set_work_mode"}
        if method not in allowed:
            raise UnsupportedCommand(f"unknown or unsupported native command: {method}")
        self._enforce(method, args, kwargs)
        self.native.append((method, body))
        return await super()._command(method, args, kwargs, body, rcp=rcp)

    async def begin_turn(self, direction, *, degrees, heading=None):
        if direction not in {"left", "right"} or not 0 < degrees <= 360:
            raise ValueError("invalid turn")
        return await self._command("begin_turn", (direction,), {"degrees": degrees},
                                   {"direction": direction, "degrees": degrees})

    async def publish_native_pose(self, x_cm, y_cm, heading):
        await self.events.emit(PositionsEvent(positions=(
            Position(kind="robot", x=x_cm * 10, y=y_cm * 10, a=heading),)))

    async def navigate_to_point(self, x, y):
        return await self._command("navigate_to_point", (x, y), {},
                                   {"x_cm": x / 10, "y_cm": y / 10}, rcp="navigate")

    async def end_turn(self):
        return CommandResult(rcp="", message="self-terminating exact turn")


class RecordingEcovacsLink(FakeRobotLink):
    """Reject unknown wire commands instead of defaulting to success like the demo."""
    allowed = {"move", "charge", "clean_V2", "setWorkMode", "getPos", "getWorkState"}

    def __init__(self):
        super().__init__(simulated=True, device_class="twunby",
                         device_info={"class": "twunby", "model": "T90"})

    async def send(self, rcp, body=None):
        if rcp not in self.allowed:
            raise AssertionError(f"unexpected Ecovacs wire command {rcp}")
        return await super().send(rcp, body)

    async def send_typed(self, rcp, body=None):
        if rcp not in self.allowed:
            raise AssertionError(f"unexpected Ecovacs typed read {rcp}")
        return await super().send_typed(rcp, body)


async def check_adapter(test, driver, commands, emit_early):
    """Shared lifecycle, capability, early-event and acknowledgement assertions."""
    source = driver.events
    received = []

    async def capture(event):
        received.append(event.battery)

    unsubscribe = source.on(BatteryEvent, capture)
    test.assertEqual(commands(), [])
    await emit_early()
    try:
        await driver.start()
        test.assertIs(driver.events, source)
        test.assertEqual(received, [61])
        test.assertEqual(commands(), [])
        before = list(commands())
        with test.assertRaises(UnsupportedCommand):
            await driver.set_work_mode("not-a-mode")
        test.assertEqual(commands(), before)
        result = await driver.move("forward")
        test.assertEqual(result.acknowledgement, "accepted")
        test.assertTrue(result.ok)
        result = await driver.stop_motion()
        test.assertEqual(result.acknowledgement, "accepted")
    finally:
        unsubscribe()
        before = list(commands())
        await driver.stop()
        test.assertEqual(commands(), before)
        test.assertIs(driver.events, source)
