"""Offline shared-service safety and observation tests; no physical robot session."""
import asyncio
import time
import unittest
import tempfile
from pathlib import Path
from dataclasses import replace
from server.config import Settings
from server.contracts import Caller, ControlRequest, ModeAction, MoveAction, ServiceError
from server.hub import RobotHub
from server.robot import PositionsEvent, Position, ROBOT_KIND, StateEvent, BatteryEvent
from support import FakeDriver


class ServiceRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = FakeDriver()
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = RobotHub(Settings(allow_unverified=True, map_cache_dir=Path(self.tmp.name)), self.driver)
        await self.hub.start()
        await self.hub._apply("state", StateEvent("idle"))
        await self.hub._apply("position", PositionsEvent((Position(x=1, y=2, a=3, kind=ROBOT_KIND),)))
        self.caller = Caller(id="one")
        await self.hub.take_control(self.caller, ControlRequest())

    async def asyncTearDown(self):
        await self.hub.close()
        self.tmp.cleanup()

    def request(self, request_id="r", **kw):
        return ModeAction(request_id=request_id, expected_instance_id=self.hub.instance_id,
                          expected_connection_generation=self.hub.connection_generation,
                          operation="work_mode", arguments={"mode": "vacuum"}, **kw)

    async def test_noop_read_and_snapshot_do_not_refresh_position(self):
        before = (await self.hub.observe()).readings["position"].received_at
        await self.driver.refresh_state()
        await self.hub.observe()
        self.assertEqual((await self.hub.observe()).readings["position"].received_at, before)
        self.hub._receipts["position"] = time.time() - 11
        self.assertFalse((await self.hub.observe()).readings["position"].fresh)

    async def test_bounded_subscription_replaces_old_snapshot(self):
        stream = self.hub.subscribe()
        await anext(stream)
        for value in range(20):
            await self.hub._apply("battery", BatteryEvent(value))
        observed = await anext(stream)
        self.assertEqual(observed.state["battery"], 19)
        await stream.aclose()
        self.assertEqual(len(self.hub._service_subscribers), 0)

    async def test_dedup_and_changed_payload_conflict(self):
        first = await self.hub.submit(self.caller, self.request())
        duplicate = await self.hub.submit(self.caller, self.request())
        self.assertEqual(first.id, duplicate.id)
        changed = self.request().model_copy(update={"arguments": self.request().arguments.model_copy(update={"mode": "mop"})})
        with self.assertRaises(ServiceError):
            await self.hub.submit(self.caller, changed)
        await asyncio.sleep(.01)
        self.assertEqual((await self.hub.get_action(first.id)).state, "succeeded")
        self.assertEqual(self.driver.method_names().count("set_work_mode"), 1)

    async def test_observer_cannot_submit_but_can_stop(self):
        with self.assertRaises(ServiceError):
            await self.hub.submit(Caller(id="observer"), self.request())
        result = await self.hub.stop(Caller(id="observer"))
        self.assertTrue(result.attempted)
        self.assertEqual(result.acknowledgement, "accepted")
        self.assertFalse(result.observed_interruption)

    async def test_stop_invalidates_accepted_action_before_dispatch(self):
        first = await self.hub.submit(self.caller, self.request())
        await self.hub.stop(Caller(id="observer"))
        await asyncio.sleep(.01)
        self.assertNotIn("set_work_mode", self.driver.method_names())
        self.assertEqual((await self.hub.get_action(first.id)).state, "unknown")
        self.assertTrue((await self.hub.observe()).unreconciled)

    async def test_pre_dispatch_generation_check(self):
        first = await self.hub.submit(self.caller, self.request())
        self.hub.connection_generation += 1
        await asyncio.sleep(.01)
        self.assertNotIn("set_work_mode", self.driver.method_names())
        self.assertEqual((await self.hub.get_action(first.id)).state, "unknown")

    async def test_raw_unknown_retains_busy(self):
        from server.contracts import RawAction
        self.hub.settings = replace(self.hub.settings, allow_raw=True)
        raw = RawAction(request_id="raw", expected_instance_id=self.hub.instance_id,
                        expected_connection_generation=self.hub.connection_generation,
                        operation="raw", arguments={"rcp": "arbitrary"})
        record = await self.hub.submit(self.caller, raw)
        await asyncio.sleep(.01)
        self.assertEqual((await self.hub.get_action(record.id)).state, "unknown")
        with self.assertRaises(ServiceError):
            await self.hub.submit(self.caller, self.request())
        with self.assertRaises(ServiceError):
            await self.hub.take_control(Caller(id="two"), ControlRequest(takeover=True))
        await self.hub.take_control(Caller(id="two"), ControlRequest(takeover=True, reviewed_recovery=True))

    async def test_disconnected_stop_never_connects(self):
        await self.hub.close()
        self.driver.started = False
        result = await self.hub.stop(self.caller)
        self.assertFalse(result.attempted)
        self.assertFalse(self.driver.started)

    async def test_capacity_retains_terminal_records_full_window(self):
        first = await self.hub.submit(self.caller, self.request())
        await asyncio.sleep(.01)
        record = await self.hub.get_action(first.id)
        for index in range(255):
            self.hub._actions[str(index)] = record.model_copy(update={"id": str(index), "request": self.request(str(index))})
        with self.assertRaises(ServiceError):
            await self.hub.submit(self.caller, self.request("new"))
        self.assertEqual(len(self.hub._actions), 256)

    async def test_unverified_simulation_is_observation_only(self):
        self.hub.settings = replace(self.hub.settings, allow_unverified=False)
        self.driver.identity = replace(self.driver.identity, simulated=True, profile_verified=False)
        self.hub._state["device"] = self.driver.identity.as_dict()
        with self.assertRaises(ServiceError) as ctx:
            await self.hub.submit(self.caller, self.request())
        self.assertEqual(ctx.exception.code, "forbidden")
        self.assertEqual((await self.hub.observe()).state["capabilities"]["drive"]["acts"], [])
        self.assertTrue((await self.hub.stop(Caller(id="observer"))).attempted)

    async def test_readonly_preview_validates_without_dispatch_or_control(self):
        self.hub.settings = replace(self.hub.settings, read_only=True)
        preview = await self.hub.preview(Caller(id="observer"), self.request())
        self.assertFalse(preview.dispatches)
        self.assertEqual(self.driver.commands, [])
        with self.assertRaises(ServiceError):
            await self.hub.submit(self.caller, self.request())

    async def test_unknown_mode_ack_does_not_free_lane(self):
        from server.robot import CommandResult
        self.driver.results["set_work_mode"] = CommandResult(rcp="mode", acknowledgement="unknown")
        record = await self.hub.submit(self.caller, self.request())
        await asyncio.sleep(.01)
        result = await self.hub.get_action(record.id)
        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.acknowledgement, "unknown")
        self.assertEqual(self.hub._current_action, record.id)

    async def test_canceled_wait_does_not_cancel_native_action(self):
        self.driver.delay_s = .08
        record = await self.hub.submit(self.caller, self.request())
        await asyncio.sleep(.01)
        waiter = asyncio.create_task(self.hub.wait_action(record.id))
        await asyncio.sleep(.01)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        await asyncio.sleep(.09)
        self.assertEqual((await self.hub.get_action(record.id)).state, "succeeded")
        self.assertNotIn("stop_motion", self.driver.method_names())

    async def test_map_revision_changed_after_admission_prevents_dispatch(self):
        from support import FakeMapProvider
        from server.map_service import MapService
        self.driver.map_provider = FakeMapProvider()
        self.hub._map_service = MapService(self.hub.settings.map_cache_dir, self.driver.map_provider)
        await self.hub.ensure_map()
        record = await self.hub.submit(self.caller, self.request(expected_map_revision=self.hub._map_context()))
        self.hub._map_service.invalidate()
        await asyncio.sleep(.01)
        self.assertEqual(self.driver.commands, [])
        self.assertEqual((await self.hub.get_action(record.id)).state, "unknown")

    async def test_no_pose_cannot_admit_manual_motion(self):
        self.hub._receipts.pop("position")
        request = MoveAction(request_id="move", expected_instance_id=self.hub.instance_id,
                             expected_connection_generation=self.hub.connection_generation,
                             operation="move", arguments={"direction": "forward"})
        with self.assertRaises(ServiceError) as ctx:
            await self.hub.submit(self.caller, request)
        self.assertEqual(ctx.exception.code, "stale")
        self.assertEqual(self.driver.commands, [])

    async def motion_case(self, *, emit_pose: bool, operation="move"):
        from unittest.mock import patch
        from server.contracts import SimpleAction
        request_args = dict(request_id="motion", expected_instance_id=self.hub.instance_id,
                            expected_connection_generation=self.hub.connection_generation)
        request = (MoveAction(**request_args, operation="move", arguments={"direction": "forward"})
                   if operation == "move" else SimpleAction(**request_args, operation="return_to_station"))
        if emit_pose:
            async def refresh():
                await self.driver.publish(PositionsEvent((Position(x=1, y=2, a=3, kind=ROBOT_KIND),)))
            self.driver.refresh_handler = refresh
        with patch.multiple("server.hub", _MOTION_POLL_S=.005, _MOTION_QUIET_S=.01,
                            _MOVE_GRACE_S=.01, _RETURN_GRACE_S=.01,
                            _MOTION_TIMEOUT_S=.04, _RETURN_TIMEOUT_S=.04):
            record = await self.hub.submit(self.caller, request)
            await asyncio.sleep(.08)
            result = await self.hub.get_action(record.id)
        self.assertEqual(result.state, "unknown")
        self.assertTrue((await self.hub.observe()).unreconciled)
        return result

    async def test_ignored_motion_stillness_is_not_achievement(self):
        result = await self.motion_case(emit_pose=True)
        self.assertTrue(result.observed_result["settled"])
        self.assertIsNone(result.observed_result["requested_motion_achieved"])

    async def test_noop_refresh_times_out_without_settling(self):
        result = await self.motion_case(emit_pose=False)
        self.assertFalse(result.observed_result["settled"])
        self.assertTrue(result.observed_result["timeout"])

    async def test_inferred_dock_does_not_confirm_docking(self):
        self.hub._state["station"] = {"x": 1, "y": 2, "a": 3}
        await self.motion_case(emit_pose=True, operation="return_to_station")
        self.assertEqual(self.hub._reading_values["state"], "idle")
        self.assertEqual(self.hub._state["state"], "docked")

    async def test_service_deadman_stops_bounded_turn_without_heartbeat(self):
        from server.contracts import TurnAction
        self.hub.settings = replace(self.hub.settings, watchdog_s=.03)
        request = TurnAction(request_id="turn", expected_instance_id=self.hub.instance_id,
                             expected_connection_generation=self.hub.connection_generation,
                             operation="turn", arguments={"direction": "left", "degrees": 180})
        record = await self.hub.submit(self.caller, request)
        await asyncio.sleep(.15)
        self.assertIn("stop_motion", self.driver.method_names())
        self.assertEqual((await self.hub.get_action(record.id)).state, "unknown")

    async def test_old_session_events_do_not_make_readings_fresh(self):
        await self.hub.close()
        before = (await self.hub.observe()).sequence
        await self.driver.publish(StateEvent("cleaning"))
        observed = await self.hub.observe()
        self.assertFalse(observed.readings["state"].fresh)
        self.assertEqual(observed.sequence, before)

    async def test_stop_targets_accepted_clean_before_native_state_changes(self):
        from server.contracts import SimpleAction
        request = SimpleAction(request_id="clean", expected_instance_id=self.hub.instance_id,
                               expected_connection_generation=self.hub.connection_generation,
                               operation="automatic_clean")
        await self.hub.submit(self.caller, request)
        await asyncio.sleep(.01)
        self.assertEqual(self.hub.state["state"], "idle")
        result = await self.hub.stop(Caller(id="observer"))
        self.assertIn("stop_cleaning", self.driver.method_names())
        self.assertEqual(result.effect, "return")

    async def test_recovery_and_replacement_rejected_until_all_stop_io_finishes(self):
        from server.contracts import SimpleAction
        request = SimpleAction(request_id="clean", expected_instance_id=self.hub.instance_id,
                               expected_connection_generation=self.hub.connection_generation,
                               operation="automatic_clean")
        await self.hub.submit(self.caller, request)
        await asyncio.sleep(.01)
        self.driver.delay_s = .04
        stopping = asyncio.create_task(self.hub.stop(Caller(id="observer")))
        await asyncio.sleep(.01)
        action_id = self.hub._current_action
        self.assertEqual((await self.hub.get_action(action_id)).state, "stopping")
        with self.assertRaises(ServiceError):
            await self.hub.take_control(self.caller, ControlRequest(reviewed_recovery=True))
        with self.assertRaises(ServiceError):
            await self.hub.submit(self.caller, self.request())
        result = await stopping
        record = await self.hub.get_action(action_id)
        self.assertEqual(record.state, "unknown")
        self.assertTrue(record.observed_result["stop"]["local_cancellation"])
        self.assertEqual(record.observed_result["stop"], result.model_dump())
        self.assertEqual(self.driver.method_names()[-2:], ["stop_motion", "stop_cleaning"])
        await self.hub.take_control(self.caller, ControlRequest(reviewed_recovery=True))
        self.driver.delay_s = 0
        await self.hub.submit(self.caller, self.request())
        await asyncio.sleep(.01)
        self.assertEqual(self.driver.method_names()[-1], "set_work_mode")

    async def test_live_same_map_revision_change_rejected_at_admission(self):
        from support import FakeMapProvider
        from server.map_service import MapService
        self.driver.map_provider = FakeMapProvider()
        self.hub._map_service = MapService(self.hub.settings.map_cache_dir, self.driver.map_provider)
        await self.hub.ensure_map()
        request = self.request(expected_map_revision=self.hub._map_context())
        self.driver.map_provider.descriptor = replace(self.driver.map_provider.descriptor, revision={"changed": 1})
        with self.assertRaises(ServiceError) as ctx:
            await self.hub.submit(self.caller, request)
        self.assertEqual(ctx.exception.code, "stale")
        self.assertEqual(self.driver.commands, [])

    async def test_revision_changes_between_queued_pulses_fences_second_native_io(self):
        from support import FakeMapProvider
        from server.map_service import MapService
        self.driver.map_provider = FakeMapProvider()
        self.hub._map_service = MapService(self.hub.settings.map_cache_dir, self.driver.map_provider)
        await self.hub.ensure_map()
        self.hub.settings = replace(self.hub.settings, pulse_gap_s=.03)
        request = MoveAction(request_id="move", expected_instance_id=self.hub.instance_id,
                             expected_connection_generation=self.hub.connection_generation,
                             expected_map_revision=self.hub._map_context(),
                             operation="move", arguments={"direction": "forward", "pulses": 2})
        record = await self.hub.submit(self.caller, request)
        await asyncio.sleep(.01)
        self.driver.map_provider.descriptor = replace(self.driver.map_provider.descriptor, revision={"changed": 1})
        await asyncio.sleep(.06)
        self.assertEqual(self.driver.method_names().count("move"), 1)
        await self.hub.stop(self.caller)
        self.assertEqual((await self.hub.get_action(record.id)).state, "unknown")

    async def test_rejected_primary_turn_never_schedules_end_turn(self):
        from server.contracts import TurnAction
        from server.robot import CommandResult
        self.driver.results["begin_turn"] = CommandResult(rcp="turn", acknowledgement="rejected")
        request = TurnAction(request_id="turn", expected_instance_id=self.hub.instance_id,
                             expected_connection_generation=self.hub.connection_generation,
                             operation="turn", arguments={"direction": "left", "degrees": 1})
        record = await self.hub.submit(self.caller, request)
        await asyncio.sleep(.02)
        result = await self.hub.get_action(record.id)
        self.assertEqual(result.state, "failed")
        self.assertEqual(result.acknowledgement, "rejected")
        self.assertEqual(self.driver.method_names(), ["begin_turn"])
        await self.hub.stop(self.caller)
        self.assertEqual((await self.hub.get_action(record.id)).acknowledgement, "rejected")

    async def test_unknown_primary_turn_stops_and_preserves_unknown_ack(self):
        from server.contracts import TurnAction
        from server.robot import CommandResult
        self.driver.results["begin_turn"] = CommandResult(rcp="turn", acknowledgement="unknown")
        request = TurnAction(request_id="turn", expected_instance_id=self.hub.instance_id,
                             expected_connection_generation=self.hub.connection_generation,
                             operation="turn", arguments={"direction": "left", "degrees": 1})
        record = await self.hub.submit(self.caller, request)
        await asyncio.sleep(.02)
        result = await self.hub.get_action(record.id)
        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.acknowledgement, "unknown")
        self.assertEqual(self.driver.method_names(), ["begin_turn", "stop_motion"])

    async def test_fresh_idle_during_manual_stop_does_not_confirm_stillness(self):
        from server.robot import CommandResult
        async def stop_with_idle():
            await self.driver.publish(StateEvent("idle"))
            return CommandResult(rcp="stop", acknowledgement="accepted")
        self.driver.stop_motion = stop_with_idle
        result = await self.hub.stop(self.caller)
        self.assertFalse(result.observed_interruption)
        self.assertTrue(self.hub._unreconciled)

    async def test_stream_transitions_to_stale_without_new_driver_events(self):
        self.hub.settings = replace(self.hub.settings, freshness_s=.02)
        stream = self.hub.subscribe()
        first = await anext(stream)
        self.assertTrue(first.readings["position"].fresh)
        observed = await asyncio.wait_for(anext(stream), .1)
        # Independent fields expire at their own receipt times.
        while observed.readings["position"].fresh:
            observed = await asyncio.wait_for(anext(stream), .1)
        self.assertFalse(observed.readings["position"].fresh)
        await stream.aclose()

    async def test_manual_uncertainty_requires_review_even_after_fresh_idle(self):
        await self.motion_case(emit_pose=True)
        await self.driver.publish(StateEvent("idle"))
        with self.assertRaises(ServiceError):
            await self.hub.take_control(self.caller, ControlRequest())
        await self.hub.take_control(self.caller, ControlRequest(reviewed_recovery=True))

    async def test_canceled_held_turn_cannot_issue_late_end_against_replacement(self):
        self.driver.capabilities = replace(self.driver.capabilities,
            motion=replace(self.driver.capabilities.motion, turn_rate_deg_s=3600))
        await self.hub._turn_angle("left", 180)
        await asyncio.sleep(.005)
        await self.hub._drive("forward")
        await asyncio.sleep(.09)
        self.assertEqual(self.driver.method_names(), ["begin_turn", "move"])

    async def test_fallback_stop_is_fenced_when_failed_end_is_superseded(self):
        from server.robot import CommandResult
        entered, release = asyncio.Event(), asyncio.Event()
        async def failed_end():
            entered.set()
            # Deliberately emulate a vendor coroutine which suppresses cancellation.
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return CommandResult(rcp="end", acknowledgement="rejected")
        self.driver.end_turn = failed_end
        self.driver.capabilities = replace(self.driver.capabilities,
            motion=replace(self.driver.capabilities.motion, turn_rate_deg_s=3600))
        await self.hub._turn_angle("left", 180)
        await asyncio.wait_for(entered.wait(), .2)
        await self.hub._drive("forward")
        release.set()
        await asyncio.sleep(.02)
        self.assertNotIn("stop_motion", self.driver.method_names())
        self.assertEqual(self.driver.method_names()[-1], "move")

    async def test_stale_initial_control_refreshes_readonly_evidence(self):
        self.hub._owner = None
        self.hub._unreconciled = True
        self.hub._receipts["state"] = time.time() - 20
        async def refresh():
            await self.driver.publish(StateEvent("idle"))
        self.driver.refresh_handler = refresh
        result = await self.hub.take_control(self.caller, ControlRequest())
        self.assertEqual(result.owner, self.caller.id)
        self.assertFalse(result.unreconciled)
        self.assertEqual(self.driver.commands, [])
        self.assertEqual(self.driver.refreshes, 1)

    async def test_noop_refresh_cannot_reconcile_stale_initial_state(self):
        self.hub._owner = None
        self.hub._unreconciled = True
        self.hub._receipts["state"] = time.time() - 20
        with self.assertRaises(ServiceError):
            await self.hub.take_control(self.caller, ControlRequest())
        self.assertTrue(self.hub._unreconciled)
        self.assertEqual(self.driver.commands, [])
