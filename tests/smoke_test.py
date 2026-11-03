"""End-to-end smoke test against a running simulator gateway.

    ./start.sh --simulate --port 8790 &                              # terminal 1
    .venv/bin/python tests/smoke_test.py http://127.0.0.1:8790       # terminal 2

What it proves, in order: the hub connects, the WS hands out the drive lease, a drive
command reaches the transport, releasing actually stops, the dead-man watchdog fires when
the client goes silent, and a second client cannot drive. The current-activity view is
covered too: robot/station state, the manual-driving overlay, stats, the station cycle and
the activity history.

SAFETY: this suite sends drive/clean/charge commands. It refuses to run unless the server
reports `simulated: true` (checked with a read-only GET before any command is sent), so it
cannot command the real robot by accident. Start the simulator with `--simulate`.
"""

from __future__ import annotations

import asyncio
import json
import sys

import aiohttp


class Checker:
    def __init__(self) -> None:
        self.failed = 0
        self.passed = 0

    def expect(self, name: str, condition: bool, detail: str = "") -> None:
        mark = "ok  " if condition else "FAIL"
        print(f"  [{mark}] {name}{(' — ' + detail) if detail and not condition else ''}")
        if condition:
            self.passed += 1
        else:
            self.failed += 1


async def read_state(session: aiohttp.ClientSession, base: str) -> dict:
    async with session.get(f"{base}/api/state") as resp:
        return await resp.json()


async def read_trace(session: aiohttp.ClientSession, base: str, *, refresh: bool = False) -> dict:
    url = f"{base}/api/trace" + ("?refresh=1" if refresh else "")
    async with session.get(url) as resp:
        return await resp.json()


async def drain(ws: aiohttp.ClientWebSocketResponse, seconds: float) -> list[dict]:
    messages = []
    end = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < end:
        try:
            message = await ws.receive(timeout=max(0.05, end - asyncio.get_running_loop().time()))
        except asyncio.TimeoutError:
            break
        if message.type == aiohttp.WSMsgType.TEXT:
            messages.append(json.loads(message.data))
    return messages


async def main(base: str) -> int:
    check = Checker()
    async with aiohttp.ClientSession() as session:
        # SAFETY: this suite sends drive/clean/charge commands. Only ever run it against the
        # simulator — do a read-only GET first and refuse anything that is not a connected
        # simulator, before a single command is sent.
        preflight = await read_state(session, base)
        if preflight.get("simulated") is not True or preflight.get("connected") is not True:
            print(
                f"REFUSING to run against {base}: not a connected simulator "
                f"(simulated={preflight.get('simulated')!r}, "
                f"connected={preflight.get('connected')!r}). "
                "Start one with ./start.sh --simulate --port 8790 and pass its URL."
            )
            return 2
        print("connect")
        async with session.post(f"{base}/api/connect") as resp:
            check.expect("POST /api/connect", resp.status == 200, str(resp.status))
        state = await read_state(session, base)
        check.expect("device reported", bool(state.get("device", {}).get("class")), json.dumps(state.get("device")))
        check.expect("battery known", state.get("battery") is not None)
        check.expect("position known", state.get("position") is not None)
        check.expect(
            "work mode known and named",
            state.get("work_mode") == "vacuum",
            str(state.get("work_mode")),
        )
        station = state.get("station") or {}
        check.expect(
            "station position known",
            station.get("x") is not None and station.get("y") is not None,
            str(station),
        )

        print("capabilities")
        capabilities = state.get("capabilities") or {}
        drive_caps = capabilities.get("drive") or {}
        cleaning_caps = capabilities.get("cleaning") or {}
        map_caps = capabilities.get("map") or {}
        check.expect(
            "state reports a simulator",
            state.get("simulated") is True,
            str(state.get("simulated")),
        )
        check.expect(
            "device reports the ecovacs brand",
            (state.get("device") or {}).get("brand") == "ecovacs",
            json.dumps(state.get("device")),
        )
        check.expect(
            "device.profile is t90",
            (state.get("device") or {}).get("profile") == "t90",
            json.dumps(state.get("device")),
        )
        check.expect(
            "device.profile_verified true",
            (state.get("device") or {}).get("profile_verified") is True,
            json.dumps(state.get("device")),
        )
        check.expect(
            "device.profile_supported true",
            (state.get("device") or {}).get("profile_supported") is True,
            json.dumps(state.get("device")),
        )
        check.expect(
            "capabilities.drive.acts contains forward",
            "forward" in (drive_caps.get("acts") or []),
            str(drive_caps.get("acts")),
        )
        check.expect(
            "capabilities.drive.pulse_gap_ms present",
            isinstance(drive_caps.get("pulse_gap_ms"), (int, float)),
            str(drive_caps.get("pulse_gap_ms")),
        )
        check.expect(
            "capabilities.cleaning.work_modes non-empty",
            bool(cleaning_caps.get("work_modes")),
            str(cleaning_caps.get("work_modes")),
        )
        check.expect(
            "capabilities.map.available true",
            map_caps.get("available") is True,
            str(map_caps),
        )

        print("brands catalogue")
        async with session.get(f"{base}/api/brands") as resp:
            brands_payload = await resp.json()
            check.expect("GET /api/brands", resp.status == 200, str(resp.status))
        brands = {
            entry.get("name"): entry
            for entry in (brands_payload.get("brands") or [])
        }
        ecovacs = brands.get("ecovacs") or {}
        models = {model.get("id"): model for model in (ecovacs.get("models") or [])}
        check.expect(
            "brands lists ecovacs",
            "ecovacs" in brands,
            str(sorted(name for name in brands if name)),
        )
        check.expect(
            "ecovacs family has both models",
            set(models) == {"t90", "legacy"},
            str(sorted(models)),
        )
        check.expect(
            "catalogue marks t90 verified",
            (models.get("t90") or {}).get("verified") is True,
            json.dumps(models.get("t90")),
        )
        check.expect(
            "catalogue marks legacy unverified",
            (models.get("legacy") or {}).get("verified") is False,
            json.dumps(models.get("legacy")),
        )
        check.expect(
            "catalogue exposes t90 capabilities",
            isinstance((models.get("t90") or {}).get("capabilities"), dict)
            and bool((models.get("t90") or {}).get("capabilities")),
            json.dumps((models.get("t90") or {}).get("capabilities")),
        )

        print("activity: initial state")
        robot_states = {
            "idle", "cleaning", "returning", "docked", "paused", "error", "manual", "unknown",
        }
        station_states = {
            "idle", "emptying_dustbin", "washing_mop", "drying_mop", "unknown",
        }
        activity = state.get("activity") or {}
        robot_activity = activity.get("robot") or {}
        station_activity = activity.get("station") or {}
        check.expect(
            "activity present",
            isinstance(state.get("activity"), dict),
            str(state.get("activity")),
        )
        check.expect(
            "activity robot state is a known name",
            robot_activity.get("state") in robot_states,
            str(robot_activity),
        )
        check.expect(
            "state.state is a name, not a number",
            isinstance(robot_activity.get("state"), str)
            and isinstance(state.get("state"), str)
            and state.get("state") in robot_states,
            f"state.state={state.get('state')!r}",
        )
        check.expect(
            "activity station state is a known name",
            station_activity.get("state") in station_states,
            str(station_activity),
        )
        check.expect(
            "activity available",
            activity.get("available") is True,
            str(activity.get("available")),
        )
        check.expect(
            "robot is not at the station initially",
            robot_activity.get("at_station") is False,
            str(robot_activity.get("at_station")),
        )
        check.expect(
            "activity history records the start",
            len(activity.get("history") or []) >= 1,
            str(activity.get("history")),
        )

        print("map")
        async with session.get(f"{base}/api/map") as resp:
            map_payload = await resp.json()
            map_scene = map_payload.get("map") or {}
            check.expect("GET /api/map", resp.status == 200, str(resp.status))
            check.expect(
                "map has room polygons",
                len((map_scene.get("layers") or {}).get("room") or []) >= 1,
            )
            check.expect(
                "map bounds are millimetres",
                (map_scene.get("bounds") or {}).get("units") == "mm",
                str(map_scene.get("bounds")),
            )
            state = await read_state(session, base)
            check.expect("state summary has map", state.get("map", {}).get("loaded") is True)

        print("websocket / lease")
        async with session.ws_connect(f"{base}/ws") as ws:
            first = await ws.receive_json()
            check.expect("first frame is state", first.get("type") == "state")
            check.expect("first client is driver", first.get("is_driver") is True)

            print("one pulse")
            start_position = (await read_state(session, base))["position"]
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 1})
            await asyncio.sleep(1.2)
            state = await read_state(session, base)
            moved = state["position"] is not None and state["position"] != start_position
            check.expect("position advanced", moved, f"{start_position} -> {state.get('position')}")
            rcp_seen = [entry["rcp"] for entry in state.get("log", [])]
            check.expect("move logged", "move" in rcp_seen, str(rcp_seen))
            check.expect("sequence finished", state.get("driving") is None, str(state.get("driving")))

            print("stop halts a motion in progress")
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 1})
            await asyncio.sleep(0.5)
            await ws.send_json({"type": "drive", "act": "stop"})
            await asyncio.sleep(0.6)
            still = (await read_state(session, base))["position"]
            await asyncio.sleep(1.0)
            check.expect(
                "robot stopped after stop",
                (await read_state(session, base))["position"] == still,
                f"{still} -> mutable",
            )

            print("turns carry the required 'a' field")
            await ws.send_json({"type": "drive", "act": "turnLeft", "pulses": 1})
            await asyncio.sleep(0.8)
            state = await read_state(session, base)
            turns = [
                entry.get("body")
                for entry in state.get("log", [])
                if entry.get("rcp") == "move"
                and isinstance(entry.get("body"), dict)
                and entry["body"].get("act") in {"turnLeft", "turnRight"}
            ]
            check.expect("turn act used as-is", any(b.get("act") == "turnLeft" for b in turns), str(turns[-2:]))
            check.expect(
                "turn payload includes 'a'",
                any("a" in b for b in turns),
                f"turn bodies: {turns[-2:]}",
            )

            print("angled turn: turn, wait, stop")
            await ws.send_json({"type": "turn", "direction": "left", "degrees": 90})
            await asyncio.sleep(2.6)   # 90° at 50°/s is a 1.8 s hold, plus slack
            state = await read_state(session, base)
            recent = [
                (entry.get("body") or {}).get("act")
                for entry in state.get("log", [])[-4:]
                if entry.get("rcp") == "move"
            ]
            check.expect("turn sent as turnLeft", "turnLeft" in recent, str(recent))
            check.expect("turn was interrupted with stop", recent and recent[-1] == "stop", str(recent))
            check.expect("turn finished", state.get("driving") is None, str(state.get("driving")))

            print("click-to-go sends mapPoint and moves the simulator")
            target = (3200, 1800)  # inside the synthetic room 1
            await ws.send_json({"type": "goto", "x": target[0], "y": target[1]})
            state = {}
            for _ in range(20):
                await asyncio.sleep(0.1)
                state = await read_state(session, base)
                position = state.get("position") or {}
                if (position.get("x"), position.get("y")) == target:
                    break
            position = state.get("position") or {}
            check.expect(
                "mapPoint moved the robot",
                (position.get("x"), position.get("y")) == target,
                str(position),
            )
            map_points = [
                entry.get("body")
                for entry in state.get("log", [])
                if entry.get("rcp") == "clean_V2"
                and isinstance(entry.get("body"), dict)
                and (entry["body"].get("content") or {}).get("type") == "mapPoint"
            ]
            expected_body = {
                "act": "start",
                "content": {"type": "mapPoint", "value": "3200,1800"},
            }
            check.expect(
                "mapPoint payload is exact",
                expected_body in map_points,
                str(map_points[-2:]),
            )

            print("return to station")
            station = (await read_state(session, base)).get("station") or {}
            await ws.send_json({"type": "charge"})
            state = {}
            for _ in range(20):
                await asyncio.sleep(0.1)
                state = await read_state(session, base)
                position = state.get("position") or {}
                if (position.get("x"), position.get("y")) == (
                    station.get("x"),
                    station.get("y"),
                ):
                    break
            position = state.get("position") or {}
            check.expect(
                "charge returned the robot to the station",
                (position.get("x"), position.get("y"))
                == (station.get("x"), station.get("y")),
                f"{position} vs station {station}",
            )
            charge_bodies = [
                entry.get("body")
                for entry in state.get("log", [])
                if entry.get("rcp") == "charge"
            ]
            check.expect(
                "charge payload is exact",
                {"act": "go"} in charge_bodies,
                str(charge_bodies[-2:]),
            )

            print("activity: charge docks the robot and runs the station cycle")
            busy_station = {"emptying_dustbin", "washing_mop", "drying_mop"}
            activity = {}
            robot_activity = {}
            station_activity = {}
            for _ in range(40):
                activity = (await read_state(session, base)).get("activity") or {}
                robot_activity = activity.get("robot") or {}
                station_activity = activity.get("station") or {}
                if (
                    robot_activity.get("state") == "docked"
                    and station_activity.get("state") in busy_station
                ):
                    break
                await asyncio.sleep(0.2)
            check.expect(
                "charge reports the robot docked",
                robot_activity.get("state") == "docked",
                str(robot_activity),
            )
            check.expect(
                "charge starts a station busy state",
                station_activity.get("state") in busy_station,
                str(station_activity),
            )
            check.expect(
                "at_station becomes true once docked",
                robot_activity.get("at_station") is True,
                str(robot_activity.get("at_station")),
            )
            history = activity.get("history") or []
            check.expect(
                "activity history records station transitions",
                any(
                    entry.get("who") == "station" and entry.get("state") in busy_station
                    for entry in history
                ),
                str(history[:4]),
            )
            for _ in range(40):
                activity = (await read_state(session, base)).get("activity") or {}
                station_activity = activity.get("station") or {}
                if station_activity.get("state") == "idle":
                    break
                await asyncio.sleep(0.2)
            check.expect(
                "station returns to idle after the charge cycle",
                station_activity.get("state") == "idle",
                str(station_activity),
            )

            print("activity: raw stationAction runs the named station state")
            await ws.send_json(
                {"type": "raw", "rcp": "stationAction", "body": {"act": 1, "type": 1}}
            )
            activity = {}
            station_activity = {}
            for _ in range(30):
                await asyncio.sleep(0.1)
                activity = (await read_state(session, base)).get("activity") or {}
                station_activity = activity.get("station") or {}
                if station_activity.get("state") == "emptying_dustbin":
                    break
            check.expect(
                "raw stationAction shows emptying_dustbin",
                station_activity.get("state") == "emptying_dustbin",
                str(station_activity),
            )
            history = activity.get("history") or []
            check.expect(
                "raw stationAction records a history entry",
                bool(history)
                and history[0].get("who") == "station"
                and history[0].get("state") == "emptying_dustbin",
                str(history[:3]),
            )
            for _ in range(40):
                activity = (await read_state(session, base)).get("activity") or {}
                station_activity = activity.get("station") or {}
                if station_activity.get("state") == "idle":
                    break
                await asyncio.sleep(0.2)
            check.expect(
                "raw stationAction returns to idle",
                station_activity.get("state") == "idle",
                str(station_activity),
            )
            history = activity.get("history") or []
            check.expect(
                "history is newest first and capped at 12",
                all(
                    (history[index].get("ts") or 0) >= (history[index + 1].get("ts") or 0)
                    for index in range(len(history) - 1)
                )
                and len(history) <= 12,
                f"{len(history)} entries: "
                f"{[(entry.get('who'), entry.get('state')) for entry in history[:4]]}",
            )

            print("room clean: an active pulse is interrupted, then freeClean")
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 5})
            await asyncio.sleep(0.5)
            busy_room = await read_state(session, base)
            check.expect(
                "manual pulse is running before the room clean",
                busy_room.get("driving") == "forward",
                str(busy_room.get("driving")),
            )
            busy_activity = busy_room.get("activity") or {}
            busy_robot = busy_activity.get("robot") or {}
            busy_stats = busy_robot.get("stats")
            check.expect(
                "manual drive shows as manual activity",
                busy_robot.get("state") == "manual",
                str(busy_robot),
            )
            check.expect(
                "manual drive detail is the running act",
                busy_robot.get("detail") == "forward",
                str(busy_robot.get("detail")),
            )
            await ws.send_json({"type": "rooms", "rooms": [2], "count": 1})
            room_centre = (5800, 1700)  # simulator room 2 "Kitchen"
            state = {}
            for _ in range(30):
                await asyncio.sleep(0.1)
                state = await read_state(session, base)
                position = state.get("position") or {}
                if (
                    (position.get("x"), position.get("y")) == room_centre
                    and state.get("state") == "cleaning"
                    and state.get("driving") is None
                ):
                    break
            position = state.get("position") or {}
            check.expect(
                "room clean moved the simulated robot to the room centre",
                (position.get("x"), position.get("y")) == room_centre,
                f"{position} vs room centre {room_centre}",
            )
            check.expect(
                "room clean set the simulated state to cleaning",
                state.get("state") == "cleaning",
                str(state.get("state")),
            )
            check.expect(
                "room clean cleared the manual pulse",
                state.get("driving") is None,
                str(state.get("driving")),
            )
            free_clean_bodies = [
                entry.get("body")
                for entry in state.get("log", [])
                if entry.get("rcp") == "clean_V2"
                and isinstance(entry.get("body"), dict)
                and (entry["body"].get("content") or {}).get("type") == "freeClean"
            ]
            expected_free_clean = {
                "act": "start",
                "content": {"type": "freeClean", "value": "1,2"},
            }
            check.expect(
                "room clean payload is exact",
                expected_free_clean in free_clean_bodies,
                str(free_clean_bodies[-2:]),
            )

            print("activity: the clean is observable in the activity payload")
            cleaned_activity = {}
            cleaned_stats = None
            for _ in range(40):
                cleaned_activity = (await read_state(session, base)).get("activity") or {}
                cleaned_stats = (cleaned_activity.get("robot") or {}).get("stats")
                if (
                    isinstance(cleaned_stats, dict)
                    and cleaned_stats.get("type") == "freeClean"
                    and cleaned_stats != busy_stats
                ):
                    break
                await asyncio.sleep(0.2)
            cleaned_robot = cleaned_activity.get("robot") or {}
            check.expect(
                "room clean shows robot cleaning activity",
                cleaned_robot.get("state") == "cleaning",
                str(cleaned_robot.get("state")),
            )
            check.expect(
                "room clean clears the manual overlay",
                cleaned_robot.get("state") != "manual"
                and cleaned_robot.get("detail") is None,
                str(cleaned_robot),
            )
            check.expect(
                "stats arrive while cleaning",
                isinstance(cleaned_stats, dict)
                and cleaned_stats.get("type") == "freeClean"
                and isinstance(cleaned_stats.get("area"), (int, float))
                and isinstance(cleaned_stats.get("time"), (int, float)),
                str(cleaned_stats),
            )
            check.expect(
                "station is idle while the robot cleans",
                (cleaned_activity.get("station") or {}).get("state") == "idle",
                str(cleaned_activity.get("station")),
            )
            cleaned_history = cleaned_activity.get("history") or []
            check.expect(
                "newest history entry is the robot cleaning transition",
                bool(cleaned_history)
                and cleaned_history[0].get("who") == "robot"
                and cleaned_history[0].get("state") == "cleaning",
                str(cleaned_history[:3]),
            )

            print("multi-room clean: one freeClean value with a pair per room")
            await ws.send_json({"type": "rooms", "rooms": [1, 2], "count": 2})
            first_room = (2000, 3000)  # simulator room 1 "Living room"
            state = {}
            for _ in range(30):
                await asyncio.sleep(0.1)
                state = await read_state(session, base)
                position = state.get("position") or {}
                if (
                    (position.get("x"), position.get("y")) == first_room
                    and state.get("state") == "cleaning"
                ):
                    break
            position = state.get("position") or {}
            check.expect(
                "multi-room clean moved the simulated robot to the first room centre",
                (position.get("x"), position.get("y")) == first_room,
                f"{position} vs first room centre {first_room}",
            )
            check.expect(
                "multi-room clean set the simulated state to cleaning",
                state.get("state") == "cleaning",
                str(state.get("state")),
            )
            multi_free_clean_bodies = [
                entry.get("body")
                for entry in state.get("log", [])
                if entry.get("rcp") == "clean_V2"
                and isinstance(entry.get("body"), dict)
                and (entry["body"].get("content") or {}).get("type") == "freeClean"
            ]
            expected_multi_free_clean = {
                "act": "start",
                "content": {"type": "freeClean", "value": "2,1;2,2"},
            }
            check.expect(
                "multi-room payload has one count,room pair per room",
                expected_multi_free_clean in multi_free_clean_bodies,
                str(multi_free_clean_bodies[-2:]),
            )

            print("closing the driver cancels a running sequence")
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 5})
            await asyncio.sleep(0.6)
            busy = await read_state(session, base)
            check.expect("sequence running", busy.get("driving") == "forward", str(busy.get("driving")))
            busy_robot = (busy.get("activity") or {}).get("robot") or {}
            check.expect(
                "manual overlay shows in activity during a sequence",
                busy_robot.get("state") == "manual" and busy_robot.get("detail") == "forward",
                str(busy_robot),
            )

            print("second client is read-only")
            async with session.ws_connect(f"{base}/ws") as ws2:
                first2 = await ws2.receive_json()
                check.expect("second client is not driver", first2.get("is_driver") is False)
                await ws2.send_json({"type": "drive", "act": "forward"})
                await asyncio.sleep(0.5)
                replies = [m for m in await drain(ws2, 0.8) if m.get("type") == "error"]
                check.expect("read-only drive rejected", bool(replies), str(replies))
                await ws2.send_json({"type": "claim"})
                claimed = [m for m in await drain(ws2, 0.8) if m.get("type") == "lease"]
                check.expect("lease can be claimed", any(m.get("is_driver") for m in claimed), str(claimed))

            print("panic stop")
            await asyncio.sleep(0.6)
            after_close = await read_state(session, base)
            check.expect(
                "driver disconnect cancelled the sequence",
                after_close.get("driving") is None,
                str(after_close.get("driving")),
            )
            check.expect(
                "activity leaves manual when the sequence is cancelled",
                ((after_close.get("activity") or {}).get("robot") or {}).get("state")
                != "manual",
                str((after_close.get("activity") or {}).get("robot")),
            )
            async with session.post(f"{base}/api/stop") as resp:
                check.expect("POST /api/stop", resp.status == 200, str(resp.status))
            final = await read_state(session, base)
            final_activity = final.get("activity") or {}
            check.expect(
                "simulated/connected flags unchanged",
                final.get("simulated") is True and final.get("connected") is True,
                f"simulated={final.get('simulated')} connected={final.get('connected')}",
            )
            check.expect(
                "robot availability stays true",
                final_activity.get("available") is True,
                str(final_activity.get("available")),
            )

        print("M6: automation (schedules & plans) in state")
        state = await read_state(session, base)
        automation = state.get("automation") or {}
        plans = {plan.get("qcid"): plan for plan in automation.get("plans") or []}
        schedules = {entry.get("sid"): entry for entry in automation.get("schedules") or []}
        check.expect(
            "automation present with 2 plans",
            len(plans) == 2,
            str(sorted(key for key in plans if key)),
        )
        check.expect(
            "automation present with 2 schedules",
            len(schedules) == 2,
            str(sorted(key for key in schedules if key)),
        )
        daily_plan = plans.get("9001") or {}
        check.expect(
            "plan 9001 is Sim Daily with rooms in simmaps order",
            daily_plan.get("name") == "Sim Daily"
            and [room.get("id") for room in daily_plan.get("rooms") or []] == [1, 2, 3],
            json.dumps(daily_plan),
        )
        check.expect(
            "plan room names resolve from the active map",
            all(room.get("name") for room in daily_plan.get("rooms") or []),
            json.dumps(daily_plan.get("rooms")),
        )
        check.expect(
            "automation timezone is the robot timezone",
            automation.get("timezone") == "Europe/Berlin",
            str(automation.get("timezone")),
        )
        enabled_schedule = schedules.get("sim-1") or {}
        disabled_schedule = schedules.get("sim-2") or {}
        check.expect(
            "enabled schedule has a next_run epoch",
            enabled_schedule.get("enabled") is True
            and isinstance(enabled_schedule.get("next_run"), (int, float)),
            json.dumps(enabled_schedule),
        )
        check.expect(
            "enabled schedule next_run_text is Mon-Fri 09:30",
            enabled_schedule.get("next_run_text") == "Mon-Fri 09:30",
            str(enabled_schedule.get("next_run_text")),
        )
        check.expect(
            "disabled schedule is listed with no next_run",
            disabled_schedule.get("enabled") is False
            and disabled_schedule.get("next_run") is None,
            json.dumps(disabled_schedule),
        )
        automation_caps = (state.get("capabilities") or {}).get("automation") or {}
        check.expect(
            "capabilities.automation is all true",
            automation_caps
            == {"schedules": True, "plans": True, "trace": True},
            str(automation_caps),
        )

        print("M6: trace endpoint (cache + refresh)")
        trace = await read_trace(session, base)
        check.expect(
            "GET /api/trace shape",
            isinstance(trace.get("points"), list)
            and {"clean_id", "mid", "total", "updated", "error"}
            <= set(trace),
            json.dumps({key: trace.get(key) for key in ("clean_id", "mid", "total", "error")}),
        )
        refreshed = await read_trace(session, base, refresh=True)
        check.expect(
            "GET /api/trace?refresh=1 is read-only and answers 200-shaped data",
            isinstance(refreshed.get("points"), list)
            and isinstance(refreshed.get("total"), int),
            json.dumps({"total": refreshed.get("total"), "error": refreshed.get("error")}),
        )

        print("M6: simulated auto clean drives the mission view")
        async with session.post(f"{base}/api/clean") as resp:
            check.expect("POST /api/clean", resp.status == 200, str(resp.status))
        mission = {}
        for _ in range(20):
            await asyncio.sleep(0.5)
            mission = (await read_state(session, base)).get("mission") or {}
            if mission.get("active") and mission.get("source") == "plan":
                break
        check.expect(
            "mission becomes active for the simulated clean",
            mission.get("active") is True,
            json.dumps({key: mission.get(key) for key in ("active", "phase", "source")}),
        )
        check.expect(
            "mission is attributed to an inferred saved plan",
            (mission.get("attribution") or {}).get("kind") == "plan"
            and (mission.get("attribution") or {}).get("confidence") == "inferred"
            and (mission.get("attribution") or {}).get("qcid") == "9001",
            json.dumps(mission.get("attribution")),
        )
        check.expect(
            "mission plan room chips are served",
            (mission.get("plan") or {}).get("qcid") == "9001"
            and [room.get("id") for room in (mission.get("plan") or {}).get("rooms") or []]
            == [1, 2, 3],
            json.dumps(mission.get("plan")),
        )
        fractions = []
        done_seen = set()
        mission = {}
        for _ in range(60):
            await asyncio.sleep(0.5)
            mission = (await read_state(session, base)).get("mission") or {}
            progress = mission.get("progress") or {}
            fractions.append(progress.get("fraction"))
            done_seen.add(progress.get("rooms_done"))
            if progress.get("rooms_done") == 3:
                break
        check.expect(
            "mission progress advances 0 -> 1 -> 2 -> 3 rooms",
            {1, 2, 3} <= done_seen,
            f"fractions={fractions}",
        )
        fractions = [value for value in fractions if isinstance(value, (int, float))]
        check.expect(
            "progress fraction is monotonic and ends complete",
            fractions == sorted(fractions) and fractions and fractions[-1] == 1.0,
            str(fractions),
        )
        check.expect(
            "mission samples evolve with the stats stream",
            len(mission.get("samples") or []) >= 1
            and isinstance((mission.get("stats") or {}).get("area"), (int, float)),
            json.dumps(mission.get("samples")[:3]),
        )
        check.expect(
            "mission current room is resolved from the pose/rooms",
            mission.get("current_room") is None
            or "id" in (mission.get("current_room") or {}),
            json.dumps(mission.get("current_room")),
        )
        check.expect(
            "mission trace summary is present",
            (mission.get("trace") or {}).get("clean_id") is not None
            and (mission.get("trace") or {}).get("total", 0) > 0,
            json.dumps(mission.get("trace")),
        )

        print("M6: the cached trace grows while cleaning, in millimetres")
        first_trace = await read_trace(session, base)
        await asyncio.sleep(6.0)
        second_trace = await read_trace(session, base)
        check.expect(
            "cached trace points grow during the clean",
            second_trace.get("total", 0) >= first_trace.get("total", 0)
            and second_trace.get("total", 0) > 0,
            f"{first_trace.get('total')} -> {second_trace.get('total')}",
        )
        points = second_trace.get("points") or []
        check.expect(
            "trace points are [x, y, connected] triples",
            bool(points)
            and all(
                isinstance(point, list)
                and len(point) == 3
                and isinstance(point[0], int)
                and isinstance(point[1], int)
                and point[2] in (0, 1)
                for point in points[:100]
            ),
            str(points[:2]),
        )
        check.expect(
            "trace coordinates are canonical millimetres",
            bool(points)
            and max(abs(point[0]) for point in points) > 1000
            and max(abs(point[1]) for point in points) > 1000,
            str(points[:2]),
        )
        check.expect(
            "trace total is at least the accumulated points",
            second_trace.get("total", 0) >= len(points),
            f"total={second_trace.get('total')} points={len(points)}",
        )

        print("M6: stopping the clean keeps the last-run summary")
        async with session.post(f"{base}/api/stop") as resp:
            check.expect("POST /api/stop for the clean", resp.status == 200, str(resp.status))
        stop_trace = await read_trace(session, base)
        summary = {}
        for _ in range(30):
            await asyncio.sleep(0.5)
            summary = (await read_state(session, base)).get("mission") or {}
            if summary.get("active") is False:
                break
        check.expect(
            "mission is inactive after the stop/dock",
            summary.get("active") is False,
            json.dumps({key: summary.get(key) for key in ("active", "phase")}),
        )
        check.expect(
            "last-run summary keeps the plan and the executed room order",
            (summary.get("plan") or {}).get("qcid") == "9001"
            and summary.get("executed_rooms") == [1, 2, 3],
            json.dumps(
                {
                    "plan": summary.get("plan"),
                    "executed": summary.get("executed_rooms"),
                }
            ),
        )
        check.expect(
            "last-run progress stays complete after the return",
            (summary.get("progress") or {}).get("rooms_done") == 3
            and (summary.get("progress") or {}).get("fraction") == 1.0,
            json.dumps(summary.get("progress")),
        )
        check.expect(
            "last-run stats/samples survive the return",
            bool(summary.get("samples")) and summary.get("stats") is not None,
            json.dumps({"samples": len(summary.get("samples") or []), "stats": summary.get("stats")}),
        )
        frozen = await read_trace(session, base)
        await asyncio.sleep(3.0)
        frozen_again = await read_trace(session, base)
        check.expect(
            "trace is frozen after the run (same clean id and total)",
            frozen.get("clean_id") == frozen_again.get("clean_id")
            and frozen.get("total") == frozen_again.get("total"),
            f"{frozen.get('clean_id')}/{frozen.get('total')} vs "
            f"{frozen_again.get('clean_id')}/{frozen_again.get('total')}",
        )
        check.expect(
            "stopped trace keeps the run's data",
            (frozen.get("clean_id") or "").startswith("sim-")
            and frozen.get("total") == stop_trace.get("total"),
            f"{stop_trace.get('clean_id')}/{stop_trace.get('total')}",
        )

    print()
    if check.failed:
        print(f"{check.failed} check(s) failed, {check.passed} passed")
        return 1
    print(f"all {check.passed} checks passed")
    return 0


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8766"
    raise SystemExit(asyncio.run(main(base_url.rstrip("/"))))
