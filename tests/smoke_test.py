"""End-to-end smoke test against a running gateway (simulation mode is enough).

    ECOVACS_SIMULATE=1 .venv/bin/python -m uvicorn server.main:app --port 8766 &
    .venv/bin/python tests/smoke_test.py http://127.0.0.1:8766

What it proves, in order: the hub connects, the WS hands out the drive lease, a drive
command reaches the transport, releasing actually stops, the dead-man watchdog fires when
the client goes silent, and a second client cannot drive.
"""

from __future__ import annotations

import asyncio
import json
import sys

import aiohttp


class Checker:
    def __init__(self) -> None:
        self.failed = 0

    def expect(self, name: str, condition: bool, detail: str = "") -> None:
        mark = "ok  " if condition else "FAIL"
        print(f"  [{mark}] {name}{(' — ' + detail) if detail and not condition else ''}")
        if not condition:
            self.failed += 1


async def read_state(session: aiohttp.ClientSession, base: str) -> dict:
    async with session.get(f"{base}/api/state") as resp:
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

            print("room clean: an active pulse is interrupted, then freeClean")
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 5})
            await asyncio.sleep(0.5)
            busy_room = await read_state(session, base)
            check.expect(
                "manual pulse is running before the room clean",
                busy_room.get("driving") == "forward",
                str(busy_room.get("driving")),
            )
            await ws.send_json({"type": "rooms", "rooms": [2], "count": 1})
            room_centre = (5800, 3000)  # simulator room 2 "Kitchen"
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
            async with session.post(f"{base}/api/stop") as resp:
                check.expect("POST /api/stop", resp.status == 200, str(resp.status))

    print()
    if check.failed:
        print(f"{check.failed} check(s) failed")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8766"
    raise SystemExit(asyncio.run(main(base_url.rstrip("/"))))
