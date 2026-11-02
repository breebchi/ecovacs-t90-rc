#!/usr/bin/env python3
"""Ecovacs DEEBOT T90 (Omni / Pro Omni) protocol probe.

Purpose: answer the open questions about manual "RC" control and spot cleaning on a
current-generation Ecovacs robot, using the *documented-in-code* protocol surface of
`deebot-client` as the transport. This is a lab tool, not a product.

It logs in with your Ecovacs account, opens the same MQTT session the phone app uses,
and then lets you fire individual RCP (robot control protocol) commands at the robot
and observe the raw responses + round-trip latency.

Examples
--------
Credentials are read from `.env` in the repo root (see `.env.example`), or from the
environment, or from flags — in that order of convenience:

    # .env  (chmod 600, never committed)
    #   ECOVACS_EMAIL=you@example.com
    #   ECOVACS_PASSWORD=...
    #   ECOVACS_COUNTRY=DE

    python tools/probe.py devices                       # what the cloud says you own
    python tools/probe.py dump                          # live state, map, position
    python tools/probe.py mapdump                       # map replies + decoded JSON (read-only)
    python tools/probe.py raw getPos '["deebotPos"]'    # arbitrary RCP, raw reply
    python tools/probe.py goto -2900 -5500              # clean_V2 / mapPoint
    python tools/probe.py rooms 3 7                     # clean_V2 / freeClean
    python tools/probe.py mode mop                      # work mode (vacuum/mop/both)

    # manual control -- robot WILL move. Keep it in a clear area, hand on `stop`.
    python tools/probe.py run --yes --steps forward:1500,stop:300,turnLeft:800,stop:300

    python tools/probe.py stop --yes                    # panic stop

Safety
------
`move` commands actually drive the robot. Test on an open floor with nothing fragile,
first at low speed/time, and keep `python tools/probe.py stop --yes` in another shell.
Always send an explicit `stop`: a `move` may not self-terminate (that is one of the
things this tool is measuring).

Notes
-----
* A distinct client device id is used on purpose. Two MQTT clients sharing an id get
  kicked off the broker; do not reuse the phone app's id.
* Responses are printed raw. Ecovacs error codes seen so far: 0 ok, 20003 "rcp not
  support", 20004 "get act fail", 20011 "unknown type".
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from aiohttp import ClientError, ClientSession
    from deebot_client.api_client import ApiClient
    from deebot_client.authentication import Authenticator
    from deebot_client.commands.json.custom import CustomCommand
    from deebot_client.commands.json.map import GetCachedMapInfo, GetMapInfoV2, GetMapSetV2
    from deebot_client.device import Device
    from deebot_client.events import (
        BatteryEvent,
        CachedMapInfoEvent,
        PositionsEvent,
        RoomsEvent,
        StateEvent,
    )
    from deebot_client.exceptions import (
        DeebotError,
        DeviceVerificationRequiredError,
        InvalidAuthenticationError,
    )
    from deebot_client.hardware import get_static_device_info
    from deebot_client.models import DeviceInfo
    from deebot_client.mqtt_client import MqttClient, create_mqtt_config
except ImportError as exc:  # pragma: no cover - operator guidance
    sys.exit(f"missing dependency: {exc}\n\n  python -m venv .venv && .venv/bin/pip install -r requirements.txt")

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from server.brands.ecovacs.auth import create_authenticator  # noqa: E402
from server.brands.ecovacs import mapdata  # noqa: E402
from server.brands.ecovacs.models import T90_MODEL  # noqa: E402
from server.brands.ecovacs.motion import (  # noqa: E402
    describe_acts,
    explain_code,
    move_payload,
    to_firmware,
)
from server.brands.ecovacs.replies import (  # noqa: E402
    reply_body,
    reply_code,
    reply_headers,
    reply_message,
)
from server.env import load_env_file  # noqa: E402

DEFAULT_COUNTRY = os.environ.get("ECOVACS_COUNTRY", "DE")
# Fallback profile when the cloud reports a device class this release does not know yet.
# The T90 family all speaks the same dialect (see issue tracker), so `twunby` is a sane
# stand-in for measuring behaviour -- NOT for judging real capability support.
FALLBACK_CLASS = "twunby"


# --------------------------------------------------------------------------------------
# bootstrap
# --------------------------------------------------------------------------------------
def _device_id() -> str:
    """Stable per-installation client id (distinct from the phone app's)."""
    path = Path(os.environ.get("ECOVACS_PROBE_ID_FILE", Path.cwd() / ".ecovacs-client-id"))
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    import uuid

    value = uuid.uuid4().hex[:16]
    try:
        path.write_text(value, encoding="utf-8")
    except OSError as exc:  # read-only checkout: still work, just don't persist
        print(f"warning: could not persist client id to {path}: {exc}", file=sys.stderr)
    return value


def _warn_if_gateway_running(port: int = 8766) -> None:
    """The gateway and this probe share one MQTT client id, so they evict each other."""
    import socket

    with socket.socket() as sock:
        sock.settimeout(0.3)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            print(
                f"warning: a gateway is listening on 127.0.0.1:{port}. It uses the same MQTT\n"
                f"         client id as this probe, so the broker will disconnect one of you.\n"
                f"         Stop it first if you want it to stay connected.\n",
                file=sys.stderr,
            )


class Session:
    """Authenticated handle on the account, plus a lazily opened robot session."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.device_id = _device_id()
        self.session: ClientSession | None = None
        self.auth: Authenticator | None = None
        self.api: ApiClient | None = None
        self.device: Device | None = None
        self.mqtt: MqttClient | None = None

    async def __aenter__(self) -> "Session":
        email = self.args.email or os.environ.get("ECOVACS_EMAIL")
        password = self.args.password or os.environ.get("ECOVACS_PASSWORD")
        if not email or not password:
            sys.exit(
                "no credentials found.\n"
                "  Either fill in .env in the repo root (chmod 600 .env), or:\n"
                "    export ECOVACS_EMAIL=you@example.com ECOVACS_PASSWORD='...'\n"
                "    tools/probe.py devices --email you@example.com --password '...'"
            )
        _warn_if_gateway_running()
        self.session = ClientSession()
        await self.session.__aenter__()
        self.auth, _rest = create_authenticator(
            self.session,
            device_id=self.device_id,
            country=self.args.country.upper(),
            email=email,
            password=password,
        )
        self.api = ApiClient(self.auth)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.device is not None:
            await self.device.teardown()
        if self.mqtt is not None:
            await self.mqtt.disconnect()
        if self.auth is not None:
            await self.auth.teardown()
        if self.session is not None:
            await self.session.__aexit__(*exc)

    # -- device resolution -------------------------------------------------------------
    async def all_devices(self):  # noqa: ANN201 - deebot_client.api_client.Devices
        """Full device split, including the ones this release has no profile for."""
        assert self.api is not None
        return await self.api.get_devices()

    async def devices(self) -> list[dict[str, Any]]:
        """Only the robots we can actually talk to."""
        return [device.api for device in (await self.all_devices()).mqtt]

    async def select(self, wanted: str | None) -> dict[str, Any]:
        found = await self.all_devices()
        devices = [device.api for device in found.mqtt]
        if not devices and found.not_supported:
            # Unknown class: the library refuses these, but the probe can still measure
            # them with a borrowed profile (see --force-class).
            devices = list(found.not_supported)
            print(
                "note: this robot's class has no capability profile in this deebot-client "
                "release; probing it with a borrowed profile.\n",
                file=sys.stderr,
            )
        if not devices:
            sys.exit("no robots on this account")
        if wanted is None:
            if len(devices) > 1:
                sys.exit(
                    "several devices; pick one with --device:\n"
                    + "\n".join(f"  {d['did']}  {d.get('deviceName')}  class={d.get('class')}" for d in devices)
                )
            return devices[0]
        for dev in devices:
            if wanted.lower() in (dev["did"].lower(), str(dev.get("deviceName", "")).lower()):
                return dev
        for dev in devices:
            if wanted.lower() in str(dev.get("deviceName", "")).lower():
                return dev
        sys.exit(f"no device matched {wanted!r}")

    async def open_robot(self) -> Device:
        if self.device is not None:
            return self.device
        info = await self.select(self.args.device)
        device_class = str(info.get("class"))
        static = await get_static_device_info(device_class)
        if static is None:
            forced = self.args.force_class or FALLBACK_CLASS
            static = await get_static_device_info(forced)
            if static is None:
                sys.exit(f"class {device_class!r} unknown and fallback {forced!r} unavailable")
            print(
                f"!!  device class {device_class!r} is NOT recognised by this deebot-client "
                f"release; proceeding with the {forced!r} profile so you can still measure "
                f"raw protocol behaviour.\n",
                file=sys.stderr,
            )
        assert self.auth is not None
        device = Device(DeviceInfo(api=info, static=static), self.auth)
        mqtt = MqttClient(
            create_mqtt_config(device_id=self.device_id, country=self.args.country.upper()),
            self.auth,
        )
        self.mqtt = mqtt
        await device.initialize(mqtt)
        self.device = device
        print(
            f"connected: {info.get('deviceName')} class={device_class} "
            f"did={str(info.get('did'))[:8]}… uilogic={info.get('UILogicId')}",
            file=sys.stderr,
        )
        return device

    # -- command primitives ------------------------------------------------------------
    async def send(
        self, name: str, body: dict[str, Any] | list[Any] | None = None, *, quiet: bool = False
    ) -> tuple[dict[str, Any], float]:
        """Fire one RCP and return (raw reply, round-trip seconds)."""
        device = await self.open_robot()
        sent_at = time.monotonic()
        reply = await device.execute_command(CustomCommand(name, body))
        rtt = time.monotonic() - sent_at
        if not quiet:
            code = reply_code(reply)
            verdict = "ok" if code == 0 else f"code={code}"
            print(f"  {name:<14} {json.dumps(body) if body is not None else '':<52} -> {verdict}  {rtt * 1000:.0f} ms")
            if code != 0:
                print(f"      msg: {reply_message(reply)}")
                hint = explain_code(code, str(body.get("act")) if isinstance(body, dict) else "?")
                if hint:
                    print(f"      hint: {hint}")
                    print(f"            valid acts: {describe_acts()}")
                print(f"      raw: {json.dumps(reply)[:400]}")
        return reply, rtt

    async def send_map(
        self,
        name: str,
        body: dict[str, Any] | list[Any] | None = None,
        *,
        quiet: bool = False,
    ) -> tuple[dict[str, Any], float]:
        """Map RCPs via the library's typed commands.

        `CustomCommand` re-dispatches its reply through the message layer; for
        `getMapSet_V2` that lands in a stale V1-shaped handler and prints a parse traceback.
        The typed commands parse the real V2 shapes, so `mapdump` stays quiet.
        """
        device = await self.open_robot()
        args = body if isinstance(body, dict) else {}
        if name == "getCachedMapInfo":
            command: Any = GetCachedMapInfo()
        elif name == "getMapInfo_V2":
            command = GetMapInfoV2(str(args.get("mid", "")))
        elif name == "getMapSet_V2":
            command = GetMapSetV2(str(args.get("mid", "")), str(args.get("type", "ar")))
        else:
            return await self.send(name, body, quiet=quiet)
        sent_at = time.monotonic()
        reply = await device.execute_command(command)
        rtt = time.monotonic() - sent_at
        if not quiet:
            code = reply_code(reply)
            verdict = "ok" if code == 0 else f"code={code}"
            print(f"  {name:<14} {json.dumps(body) if body is not None else '':<52} -> {verdict}  {rtt * 1000:.0f} ms")
        return reply, rtt


# --------------------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------------------
async def cmd_devices(args: argparse.Namespace) -> int:
    async with Session(args) as sess:
        found = await sess.all_devices()
        print(
            json.dumps(
                {
                    "supported": [device.api for device in found.mqtt],
                    "unknown_profile": found.not_supported,
                    "legacy_xmpp": found.xmpp,
                },
                indent=2,
            )
        )
        print("\nsummary:", file=sys.stderr)
        rows = [(device.api, True) for device in found.mqtt]
        rows += [(api, False) for api in found.not_supported]
        for api, known in rows:
            service = api.get("service") or {}
            print(
                f"  class={api.get('class'):<8} profile={'yes' if known else 'NO ':>3} "
                f"model={api.get('model')} name={api.get('deviceName')} "
                f"jmq={service.get('jmq')}",
                file=sys.stderr,
            )
        if found.not_supported:
            print(
                "\n  A device in `unknown_profile` can still be driven by this probe — pass\n"
                f"  --force-class {FALLBACK_CLASS} to borrow the T90 profile for measurements.",
                file=sys.stderr,
            )
    return 0


async def cmd_dump(args: argparse.Namespace) -> int:
    """Subscribe, nudge the robot for fresh state, print what comes in."""
    async with Session(args) as sess:
        device = await sess.open_robot()

        seen: dict[str, Any] = {}

        def handler_for(label: str) -> Any:
            async def handler(event: Any) -> None:
                seen[label] = event
                print(f"  [{label}] {event}")

            return handler

        unwinders = [
            device.events.subscribe(BatteryEvent, handler_for("battery")),
            device.events.subscribe(StateEvent, handler_for("state")),
            device.events.subscribe(PositionsEvent, handler_for("position")),
            device.events.subscribe(CachedMapInfoEvent, handler_for("map")),
            device.events.subscribe(RoomsEvent, handler_for("rooms")),
        ]
        try:
            # Ask the robot to re-publish rather than waiting for a natural update.
            for rcp, body in (
                ("getBattery", None),
                ("getChargeState", None),
                ("getPos", ["deebotPos", "chargePos"]),
                ("getCachedMapInfo", None),
                ("getWorkState", None),
            ):
                try:
                    await sess.send(rcp, body, quiet=True)
                except Exception as exc:  # noqa: BLE001 - probe: report and continue
                    print(f"  {rcp} failed: {type(exc).__name__}: {exc}")
            await asyncio.sleep(args.wait)
        finally:
            for unsub in unwinders:
                unsub()
        print(f"\n{len(seen)} event type(s) observed in {args.wait}s")
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(seen, indent=2, default=str), encoding="utf-8")
            print(f"written to {args.json_out}")
    return 0



async def cmd_raw(args: argparse.Namespace) -> int:
    async with Session(args) as sess:
        body = json.loads(args.body) if args.body else None
        # quiet=True keeps stdout pure JSON, so `| jq` and `> file` work.
        reply, rtt = await sess.send(args.rcp, body, quiet=True)
        print(json.dumps(reply, indent=2))
        headers = reply_headers(reply)
        print(
            f"code {reply_code(reply)} · firmware {headers.get('fwVer')} · "
            f"protocol {headers.get('ver')} · rtt {rtt * 1000:.0f} ms",
            file=sys.stderr,
        )
    return 0


async def cmd_move(args: argparse.Namespace) -> int:
    """Single manual-control command."""
    _require_yes(args, f"drive the robot with act={args.act}")
    async with Session(args) as sess:
        await sess.send("move", move_payload(T90_MODEL, args.act, angle=args.angle))
    return 0


async def cmd_run(args: argparse.Namespace) -> int:
    """Scripted manual-control sequence, with latency stats. This is the RC feasibility test."""
    _require_yes(args, "drive the robot through a scripted sequence")
    steps = _parse_steps(args.steps)
    async with Session(args) as sess:
        rtts: list[float] = []
        try:
            for act, hold_ms in steps:
                _, rtt = await sess.send(
                    "move", move_payload(T90_MODEL, act, angle=args.angle), quiet=True
                )
                code = "?"
                print(f"  {act:<10} rtt={rtt * 1000:>6.0f} ms")
                rtts.append(rtt)
                if act != "stop":
                    await asyncio.sleep(hold_ms / 1000)
            # Always leave the robot stopped.
            _, rtt = await sess.send("move", {"act": "stop"}, quiet=True)
            print(f"  {'stop':<10} rtt={rtt * 1000:>6.0f} ms")
            rtts.append(rtt)
        finally:
            if rtts:
                ordered = sorted(rtts)
                print(
                    f"\nlatency over {len(rtts)} cmds: "
                    f"min={min(rtts) * 1000:.0f} p50={ordered[len(ordered) // 2] * 1000:.0f} "
                    f"max={max(rtts) * 1000:.0f} ms"
                )
    return 0


async def cmd_stop(args: argparse.Namespace) -> int:
    _require_yes(args, "send a stop command")
    async with Session(args) as sess:
        ok = False
        for act in ("stop",):
            try:
                await sess.send("move", {"act": act})
                ok = True
            except Exception as exc:  # noqa: BLE001
                print(f"  move/{act} failed: {exc}")
        if not ok:
            await sess.send("clean_V2", {"act": "stop_and_return", "content": {"type": ""}})
    return 0


async def cmd_goto(args: argparse.Namespace) -> int:
    """Send the robot to a map coordinate (this is the 'clean that exact spot' primitive)."""
    _require_yes(args, f"send the robot to ({args.x}, {args.y})")
    async with Session(args) as sess:
        await sess.send(
            "clean_V2",
            {"act": "start", "content": {"type": "mapPoint", "value": f"{args.x},{args.y}"}},
        )
    return 0


async def cmd_rooms(args: argparse.Namespace) -> int:
    """Clean specific room ids via freeClean. Value format: '<count>,<room>[;<count>,<room>]'."""
    _require_yes(args, f"clean rooms {args.rooms}")
    value = ";".join(f"{args.count},{room}" for room in args.rooms)
    async with Session(args) as sess:
        await sess.send("clean_V2", {"act": "start", "content": {"type": "freeClean", "value": value}})
    return 0


async def cmd_mode(args: argparse.Namespace) -> int:
    """Switch vacuum / mop / both. This is the lever for 'vacuum this spot' vs 'mop this spot'."""
    async with Session(args) as sess:
        await sess.send("setWorkMode", {"workMode": args.mode})
    return 0


def turn_candidates(heading: int) -> list[tuple[str, dict[str, Any]]]:
    """Act payloads worth trying, least surprising first.

    Ordering matters: the first one that is accepted turns the robot, and we stop there, so
    put the most likely candidates before the exotic ones.
    """
    return [
        ("move", {"act": "turnLeft", "a": heading}),
        ("move", {"act": "turnRight", "a": heading}),
        ("move", {"act": "SpinLeft", "a": heading}),
        ("move", {"act": "SpinLeft", "a": 90}),
        ("move", {"act": "left"}),
        ("move", {"act": "left", "a": 90}),
        ("move", {"act": "turnLeft", "a": heading}),
        ("move", {"act": "rotateLeft"}),
        ("move", {"act": "trunAround"}),
        ("spin", {"act": "left"}),
        ("rotate", {"act": "left"}),
        ("move", {"act": "SpinLeft", "speed": 1}),
    ]


async def cmd_trial(args: argparse.Namespace) -> int:
    """Send one arbitrary `move` body and report code + measured motion.

    This is the sweep instrument: paste a candidate payload, get back whether the firmware
    accepted it *and* what the robot actually did, so a parameter hunt is measured rather
    than guessed.
    """
    _require_yes(args, "send an arbitrary move payload (it may rotate the robot)")
    body = json.loads(args.body)
    if not isinstance(body, dict):
        sys.exit("--body must be a JSON object, e.g. '{\"act\":\"turnLeft\",\"a\":0}'")

    async with Session(args) as sess:
        await sess.open_robot()
        start = await _read_pose(sess)
        print(f"start  x={start['x']} y={start['y']} a={start['a']}" if start else "start  unknown")
        print(f"send   move {json.dumps(body)}")
        reply, rtt = await sess.send("move", body, quiet=True)
        code, message = reply_code(reply), reply_message(reply)
        print(f"reply  code={code} msg={message!r}  {rtt * 1000:.0f} ms")
        samples = await _sample_poses(sess, args.duration, args.interval)
        await sess.send("move", {"act": "stop"}, quiet=True)

    if start is None or not samples:
        return 0 if code == 0 else 1
    final = samples[-1][1]
    cumulative = 0.0
    previous = start
    for _, pose in samples:
        cumulative += (pose["a"] - previous["a"] + 180) % 360 - 180
        previous = pose
    distance = math.hypot(final["x"] - start["x"], final["y"] - start["y"])
    print()
    print(f"rotation     : {cumulative:+.0f}°")
    print(f"translation  : {distance:.0f} mm")
    return 0 if code == 0 else 1


async def cmd_turn(args: argparse.Namespace) -> int:
    """Turn for a chosen time, then stop it — the fine-angle primitive.

    A turn command runs ~4.2 s and covers ~200°, which is far too coarse to aim with. But
    `move stop` is honoured mid-motion, so the usable primitive is "turn, then interrupt".
    This measures whether that actually works on your firmware, and at what rate.
    """
    if not args.dry_run:
        _require_yes(args, f"turn {args.direction} and interrupt it with stop")
    act = "turnLeft" if args.direction == "left" else "turnRight"
    hold_ms = args.ms if args.ms is not None else int(round(1000 * args.degrees / args.rate))

    async with Session(args) as sess:
        await sess.open_robot()
        start = await _read_pose(sess)
        if start is None:
            sys.exit("the robot reported no position")
        print(f"start  x={start['x']} y={start['y']} a={start['a']}")
        print(f"plan   move {act} (a={start['a']}), wait {hold_ms} ms, then move stop")

        if args.dry_run:
            print("dry run: robot not driven.")
            return 0

        await sess.send("move", move_payload(T90_MODEL, act, start["a"]), quiet=True)
        # Deliberately no sampling during the hold: getPos costs a round trip and would make
        # the stop late, which is exactly what we are trying to measure precisely.
        hold_started = time.monotonic()
        await asyncio.sleep(hold_ms / 1000)
        await sess.send("move", {"act": "stop"}, quiet=True)
        stop_sent = time.monotonic() - hold_started
        print(f"       stop sent after {stop_sent * 1000:.0f} ms")

        await _sample_poses(sess, 1.5, 0.3)
        final = await _read_pose(sess)

    if final is None:
        sys.exit("lost the pose after the turn")
    delta = (final["a"] - start["a"] + 180) % 360 - 180
    print()
    print(f"rotation     : {delta:+.0f}°   ({abs(delta):.0f}° across {stop_sent * 1000:.0f} ms)")
    if abs(delta) >= 170:
        print("verdict      : FULL TURN — the stop did not interrupt it (or the hold was too long).")
        print("               `move stop` is not a usable angle control on this firmware.")
    else:
        rate = abs(delta) / stop_sent if stop_sent else 0
        print(f"rate         : ~{rate:.0f}°/s")
        print("verdict      : INTERRUPTED — `turn` + timed `stop` gives controllable angles.")
        print(f"               for 45°: --ms {int(45 / rate * 1000) if rate else 0}, "
              f"for 90°: --ms {int(90 / rate * 1000) if rate else 0}")
    return 0


async def cmd_acts(args: argparse.Namespace) -> int:
    """Try the candidate turn payloads, stopping at the first one the robot accepts."""
    _require_yes(args, "try a series of turn commands (an accepted one will rotate the robot)")
    async with Session(args) as sess:
        await sess.open_robot()
        pose = await _read_pose(sess)
        heading = pose["a"] if pose else 0
        print(f"pose        : {pose}")
        print(f"candidates  : {len(turn_candidates(heading))}; stopping at the first reply code 0\n")

        for rcp, body in turn_candidates(heading):
            try:
                reply, rtt = await sess.send(rcp, body, quiet=True)
            except Exception as exc:  # noqa: BLE001 - one bad candidate must not end the run
                print(f"  {rcp:<8} {json.dumps(body):<44} -> error {type(exc).__name__}: {exc}")
                continue
            code, message = reply_code(reply), reply_message(reply)
            print(f"  {rcp:<8} {json.dumps(body):<44} -> {code} {message}  {rtt * 1000:.0f} ms")
            if code == 0:
                print("\naccepted. Sampling the pose to measure the rotation:\n")
                start = await _read_pose(sess) or pose or {"x": 0, "y": 0, "a": heading}
                samples = await _sample_poses(sess, args.duration, args.interval)
                await sess.send("move", {"act": "stop"}, quiet=True)
                _summarise_step("SpinLeft", start, samples, code)
                print(f"\nworking payload: {rcp} {json.dumps(body)}")
                return 0

        print("\nnone of the candidates was accepted.")
        print("  The firmware exposes no turning act on `move`, or it needs a field we have not")
        print("  guessed. Fall back to `clean_V2`/`mapPoint`: the robot turns itself when it")
        print("  navigates to a nearby coordinate.")
        return 1


MAP_TRACE_PAGE_POINTS = 200


async def cmd_mapdump(args: argparse.Namespace) -> int:
    """Fetch and decode the V2 map payloads. Strictly read-only.

    The only RCPs this command can send are the four in the loop below (plus ``getPos``
    when ``--pose`` is asked for). There is no ``--yes`` path and no call into the motion
    helpers, so a mapdump cannot move the robot.
    """
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    requests: dict[str, dict[str, Any]] = {}

    async with Session(args) as sess:
        await sess.open_robot()

        async def fetch(name: str, body: Any) -> Any:
            try:
                reply, rtt = await sess.send_map(name, body, quiet=True)
            except Exception as exc:  # noqa: BLE001 - one failed RCP must not lose the dump
                reply, rtt = {"error": f"{type(exc).__name__}: {exc}"}, 0.0
            _write_json(out_dir / f"{name}.json", reply)
            requests[name] = {
                "body": body,
                "code": reply_code(reply),
                "msg": reply_message(reply),
                "rtt_ms": round(rtt * 1000),
                "raw_file": f"{name}.json",
            }
            verdict = "ok" if reply_code(reply) == 0 else f"code={reply_code(reply)}"
            print(f"  {name:<18} {verdict:<9} {rtt * 1000:>5.0f} ms  -> {name}.json")
            if reply_code(reply) not in (0, None):
                print(f"      msg: {reply_message(reply)}")
            return reply

        cached_reply = await fetch("getCachedMapInfo", None)
        if reply_code(cached_reply) != 0:
            print("cannot select a map: getCachedMapInfo failed", file=sys.stderr)
            return 1

        try:
            active = mapdata.select_active_map(cached_reply, args.mid)
            mid = mapdata.map_id(active)
        except mapdata.MapDataError as exc:
            print(f"cannot select a map: {exc}", file=sys.stderr)
            return 1

        info_body = {"mid": mid, "type": "0"}
        set_body = {"mid": mid, "type": "ar"}
        trace_body = {"pointCount": MAP_TRACE_PAGE_POINTS, "traceStart": 0}
        info_reply = await fetch("getMapInfo_V2", info_body)
        set_reply = await fetch("getMapSet_V2", set_body)
        trace_reply = await fetch("getMapTrace", trace_body)

        pose_reply: Any = None
        if args.pose:
            pose_reply = await fetch("getPos", ["deebotPos", "chargePos"])

        # -- decode --------------------------------------------------------------------
        info_data = _reply_data(info_reply)
        decoded_info: dict[str, Any] | None = None
        if reply_code(info_reply) == 0 and isinstance(info_data.get("info"), str):
            try:
                decoded_info = mapdata.decode_map_info(info_data["info"])
                _write_json(out_dir / "map-info.decoded.json", decoded_info)
            except mapdata.MapDataError as exc:
                problems.append(f"getMapInfo_V2 could not be decoded: {exc}")
        else:
            problems.append("getMapInfo_V2 returned no data.info string")

        if decoded_info is not None:
            declared = info_data.get("infoSize")
            actual = decoded_info["decompressed_bytes"]
            if isinstance(declared, int) and declared != actual:
                problems.append(
                    f"getMapInfo_V2 infoSize={declared} does not match the {actual} "
                    "decompressed bytes"
                )

        set_data = _reply_data(set_reply)
        decoded_set: dict[str, Any] | None = None
        if reply_code(set_reply) == 0 and isinstance(set_data.get("subsets"), str):
            try:
                decoded_set = mapdata.decode_map_set(set_data["subsets"])
                _write_json(out_dir / "map-set.decoded.json", decoded_set)
            except mapdata.MapDataError as exc:
                problems.append(f"getMapSet_V2 could not be decoded: {exc}")
        else:
            problems.append("getMapSet_V2 returned no data.subsets string")

        if decoded_set is not None:
            declared = set_data.get("infoSize")
            actual = decoded_set["decompressed_bytes"]
            if isinstance(declared, int) and declared != actual:
                problems.append(
                    f"getMapSet_V2 infoSize={declared} does not match the {actual} "
                    "decompressed bytes"
                )

        trace_data = _reply_data(trace_reply)
        decoded_trace: dict[str, Any] | None = None
        if reply_code(trace_reply) == 0:
            try:
                decoded_trace = mapdata.decode_trace(
                    trace_data.get("traceValue"),
                    start=_int_or_zero(trace_data.get("traceStart")),
                    total=_int_or_zero(trace_data.get("totalCount")),
                )
                _write_json(out_dir / "map-trace.decoded.json", decoded_trace)
            except mapdata.MapDataError as exc:
                problems.append(f"getMapTrace could not be decoded: {exc}")
        else:
            problems.append("getMapTrace failed")

        pose_data = _reply_data(pose_reply) if pose_reply is not None else None

        # -- summary -------------------------------------------------------------------
        summary: dict[str, Any] = {
            "generated_at": _utc_now(),
            "map": {
                "mid": mid,
                "name": active.get("name", ""),
                "angle_deg": active.get("angle", 0),
                "using": active.get("using"),
                "userUsing": active.get("userUsing"),
                "backupId": active.get("backupId"),
                "selection": "override" if args.mid else "active",
            },
            "requests": requests,
        }
        if decoded_info is not None:
            summary["map_info"] = {
                "raw_file": "getMapInfo_V2.json",
                "declared_size": info_data.get("infoSize"),
                "compression": decoded_info["compression"],
                "compressed_bytes": decoded_info["compressed_bytes"],
                "decompressed_bytes": decoded_info["decompressed_bytes"],
                "layer_count": decoded_info["layer_count"],
                "layers": [
                    {
                        "type": layer["type"],
                        "meaning": layer["meaning"],
                        "entry_count": layer["entry_count"],
                        "point_count": layer["point_count"],
                    }
                    for layer in decoded_info["layers"]
                ],
                "bounds": decoded_info["bounds"],
            }
        if decoded_set is not None:
            summary["map_set"] = {
                "raw_file": "getMapSet_V2.json",
                "declared_size": set_data.get("infoSize"),
                "compression": decoded_set["compression"],
                "compressed_bytes": decoded_set["compressed_bytes"],
                "decompressed_bytes": decoded_set["decompressed_bytes"],
                "room_count": decoded_set["room_count"],
                "rooms": [
                    {
                        "id": room["id"],
                        "name": room["name"],
                        "center_x_mm": room["center_x_mm"],
                        "center_y_mm": room["center_y_mm"],
                    }
                    for room in decoded_set["rooms"]
                ],
            }
        if decoded_trace is not None:
            summary["map_trace"] = {
                "raw_file": "getMapTrace.json",
                "start": decoded_trace["start"],
                "total_count": decoded_trace["total_count"],
                "point_count": decoded_trace["point_count"],
                "compression": decoded_trace["compression"],
                "compressed_bytes": decoded_trace["compressed_bytes"],
                "decompressed_bytes": decoded_trace["decompressed_bytes"],
            }
        if pose_data is not None:
            summary["pose"] = pose_data
        _write_json(out_dir / "summary.json", summary)

        # -- report --------------------------------------------------------------------
        selection = "override" if args.mid else "active"
        print(
            f"\nmap        : {mid} {active.get('name', '')!r} "
            f"angle={active.get('angle', 0)}° ({selection})"
        )
        if decoded_info is not None:
            layers = ", ".join(
                f"{layer['meaning']} {layer['entry_count']}/{layer['point_count']}pts"
                for layer in decoded_info["layers"]
            )
            print(f"map info   : {decoded_info['layer_count']} layer(s): {layers}")
            print(f"             {mapdata.bounds_text(decoded_info['bounds'])}")
        if decoded_set is not None:
            ids = ", ".join(str(room["id"]) for room in decoded_set["rooms"])
            print(
                f"map set    : {decoded_set['room_count']} rooms (ids {ids}); "
                "polygons live in map info, not here"
            )
        if decoded_trace is not None:
            print(
                f"map trace  : {decoded_trace['point_count']} points "
                f"(traceStart={decoded_trace['start']}, "
                f"totalCount={decoded_trace['total_count']})"
            )
        print(f"wrote      : {out_dir} (raw replies, decoded JSON, summary.json)")
        print()
        if decoded_info is not None:
            print("floorplan  : vector outlines in millimetres — no bitmap and no pixel dimensions.")
            print("transform  : none between map and robot frames; the UI only needs a viewport")
            print("             scale/offset (and the map angle). See docs/map-format.md.")
        else:
            print("floorplan  : not decoded — see the problems below; raw replies are still written.")
        print()
        print(f"!! {out_dir} reveals the flat's layout and room names.")
        print("!! Keep map dumps out of git; the default docs/map-raw/ is gitignored.")

    if problems:
        print("\nproblems:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


def _pose_from(reply: Any) -> dict[str, Any] | None:
    """Pull the robot's x/y/heading out of a getPos reply."""
    body = reply_body(reply)
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    for key in ("deebotPos", "chargePos"):
        entry = data.get(key)
        if isinstance(entry, list):
            entry = entry[0] if entry else None
        if isinstance(entry, dict) and "x" in entry:
            return {"x": int(entry["x"]), "y": int(entry["y"]), "a": int(entry.get("a", 0))}
    return None


async def _read_pose(sess: Session) -> dict[str, Any] | None:
    reply, _ = await sess.send("getPos", ["deebotPos", "chargePos"], quiet=True)
    return _pose_from(reply)


async def cmd_step(args: argparse.Namespace) -> int:
    """Send exactly one pulse and watch the pose: settles distance *and* pulse-vs-continuous."""
    if not args.dry_run:
        _require_yes(args, f"send one {args.act} pulse and drive the robot")
    async with Session(args) as sess:
        await sess.open_robot()
        start = await _read_pose(sess)
        if start is None:
            sys.exit("the robot reported no position; is it on its map?")
        print(f"start  x={start['x']} y={start['y']} a={start['a']}")
        if args.dry_run:
            print(f"dry run: would send move {to_firmware(args.act)}, then sample getPos every "
                  f"{args.interval}s for {args.duration}s. Robot not driven.")
            return 0
        heading = (start or {}).get("a")
        reply, _ = await sess.send(
            "move", move_payload(T90_MODEL, args.act, heading, angle=args.angle)
        )
        samples = await _sample_poses(sess, args.duration, args.interval)
        # Always end with an explicit stop, whatever the sampling showed.
        await sess.send("move", {"act": "stop"}, quiet=True)

    _summarise_step(args.act, start, samples, reply_code(reply))
    return 0


async def _sample_poses(
    sess: Session, duration: float, interval: float
) -> list[tuple[float, dict[str, Any]]]:
    """Poll getPos for `duration` seconds, printing and returning a timeline."""
    started = time.monotonic()
    samples: list[tuple[float, dict[str, Any]]] = []
    while time.monotonic() - started < duration:
        await asyncio.sleep(interval)
        pose = await _read_pose(sess)
        if pose is None:
            continue
        elapsed = time.monotonic() - started
        samples.append((elapsed, pose))
        print(f"  t+{elapsed:5.2f}s  x={pose['x']:>6} y={pose['y']:>6} a={pose['a']:>5}")
    return samples


def _summarise_step(
    act: str,
    start: dict[str, Any],
    samples: list[tuple[float, dict[str, Any]]],
    code: int | None = None,
) -> None:
    if not samples:
        print("no poses sampled — cannot measure", file=sys.stderr)
        return
    final = samples[-1][1]
    dx, dy = final["x"] - start["x"], final["y"] - start["y"]
    distance = math.hypot(dx, dy)

    # When did it stop moving? Last sample that differs from the one before it.
    settled_at: float | None = None
    for index in range(1, len(samples)):
        prev, cur = samples[index - 1][1], samples[index][1]
        if (cur["x"], cur["y"]) != (prev["x"], prev["y"]):
            settled_at = samples[index][0]
    still_moving = len(samples) >= 2 and (
        (samples[-1][1]["x"], samples[-1][1]["y"])
        != (samples[-2][1]["x"], samples[-2][1]["y"])
    )
    # Net shortest delta is misleading for a 200° spin (it folds to -160°), so accumulate
    # the per-sample change instead: that is the rotation actually performed.
    cumulative = 0.0
    for index in range(1, len(samples)):
        step = samples[index][1]["a"] - samples[index - 1][1]["a"]
        cumulative += (step + 180) % 360 - 180
    heading_delta = (final["a"] - start["a"] + 180) % 360 - 180

    print()
    print(f"command      : move {act}   (reply code {code})")
    print(f"raw delta    : dx={dx} dy={dy} |distance|={distance:.0f} units, heading {heading_delta:+.0f}°")
    if act in {"turnLeft", "turnRight", "turnAround"}:
        direction = "left (heading increases)" if cumulative > 0 else "right (heading decreases)"
        print(f"turn         : {abs(cumulative):.0f}° per command, {direction}")
        print(f"net heading  : {start['a']}° -> {final['a']}° (shortest delta {heading_delta:+.0f}°)")
    else:
        print(f"if units=mm  : {distance / 1000:.2f} m")
        print(f"if units=cm  : {distance / 100:.2f} m")
    if settled_at is not None and not still_moving:
        print(f"settled by   : t+{settled_at:.1f}s")
    if distance == 0 and heading_delta == 0:
        print("verdict      : NO MOTION — the command was rejected or ignored (see the reply code).")
    else:
        print(
            "verdict      : "
            + (
                "STILL MOVING at the end of the window — the command is continuous; it needs a stop."
                if still_moving
                else "self-terminating pulse — the robot stops on its own."
            )
        )


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def _require_yes(args: argparse.Namespace, what: str) -> None:
    if not args.yes:
        sys.exit(f"refusing to {what} without --yes (this physically moves the robot)")


def _write_json(path: Path, value: Any) -> None:
    """Write one reply or decoded payload, preserving non-ASCII room names."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )


def _reply_data(reply: Any) -> dict[str, Any]:
    data = reply_body(reply).get("data")
    return data if isinstance(data, dict) else {}


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_steps(spec: str) -> list[tuple[str, int]]:
    """forward:1500,turnLeft:800,stop:300 -> [('forward',1500), ...]"""
    steps: list[tuple[str, int]] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        act, _, hold = chunk.partition(":")
        if act not in {"forward", "backward", "turnLeft", "turnRight", "stop"}:
            sys.exit(f"bad act {act!r}; use forward|backward|turnLeft|turnRight|stop")
        steps.append((act, int(hold or 0)))
    return steps


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ecovacs DEEBOT T90 protocol probe (manual control + spot cleaning research)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--email", help="Ecovacs account e-mail (else $ECOVACS_EMAIL)")
    common.add_argument("--password", help="Ecovacs password (else $ECOVACS_PASSWORD)")
    common.add_argument("--country", default=DEFAULT_COUNTRY, help=f"alpha-2 country (default {DEFAULT_COUNTRY})")
    common.add_argument("--device", help="device id or name fragment, if the account has several")
    common.add_argument("--force-class", help=f"use this hardware profile if the real class is unknown (default {FALLBACK_CLASS})")

    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("devices", parents=[common], help="list devices and whether they are supported")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("dump", parents=[common], help="observe live events for N seconds")
    p.add_argument("--wait", type=float, default=8.0)
    p.add_argument("--json-out", help="write observed events to a JSON file")
    p.set_defaults(func=cmd_dump)

    p = sub.add_parser("raw", parents=[common], help="send an arbitrary RCP with a raw body")
    p.add_argument("rcp", help="command name, e.g. getPos")
    p.add_argument("body", nargs="?", help="JSON body/args, e.g. '[\"deebotPos\"]'")
    p.set_defaults(func=cmd_raw)

    p = sub.add_parser("move", parents=[common], help="one manual-control command")
    p.add_argument("act", choices=["forward", "backward", "turnLeft", "turnRight", "turnAround", "stop"])
    p.add_argument("--angle", type=int, help="value for the 'a' field (try current heading or 0)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_move)

    p = sub.add_parser("run", parents=[common], help="scripted manual-control sequence with latency stats")
    p.add_argument("--steps", required=True, help="act:holdMillis,... e.g. forward:1500,stop:300,turnLeft:800,stop:300")
    p.add_argument("--angle", type=int, help="value for the 'a' field")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("step", parents=[common], help="send ONE pulse and measure it (distance, degrees, pulse-vs-continuous)")
    p.add_argument("act", choices=["forward", "backward", "turnLeft", "turnRight", "turnAround"])
    p.add_argument("--duration", type=float, default=10.0, help="sampling window in seconds")
    p.add_argument("--interval", type=float, default=0.4, help="seconds between position polls")
    p.add_argument("--angle", type=int, help="value for the 'a' field (turns require it; default = current heading)")
    p.add_argument("--dry-run", action="store_true", help="read the pose and stop, without driving")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_step)

    p = sub.add_parser("acts", parents=[common], help="try the candidate turn payloads, stop at the first accepted one")
    p.add_argument("--duration", type=float, default=8.0, help="sampling window after an accepted act")
    p.add_argument("--interval", type=float, default=0.4)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_acts)

    p = sub.add_parser("turn", parents=[common], help="turn for N ms then stop (fine-angle test)")
    p.add_argument("direction", choices=["left", "right"])
    p.add_argument("--ms", type=int, help="hold time before sending stop")
    p.add_argument("--degrees", type=float, help="target angle; converts using --rate")
    p.add_argument("--rate", type=float, default=48.0, help="assumed deg/s for --degrees (default 48)")
    p.add_argument("--dry-run", action="store_true", help="print the plan, do not move")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_turn)

    p = sub.add_parser("trial", parents=[common], help="send one arbitrary move body, measure what happened")
    p.add_argument("--body", required=True, help='JSON object, e.g. \'{"act":"turnLeft","a":0,"speed":1}\'')
    p.add_argument("--duration", type=float, default=8.0)
    p.add_argument("--interval", type=float, default=0.4)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_trial)

    p = sub.add_parser("stop", parents=[common], help="panic stop")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("goto", parents=[common], help="send robot to map coordinate (mapPoint)")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_goto)

    p = sub.add_parser("rooms", parents=[common], help="clean specific rooms (freeClean)")
    p.add_argument("rooms", nargs="+", help="room ids as reported by the app / map set")
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_rooms)

    p = sub.add_parser("mode", parents=[common], help="set work mode")
    p.add_argument("mode", help="e.g. vacuum | mop | vacuumAndMop (must match the enum on your firmware)")
    p.set_defaults(func=cmd_mode)

    p = sub.add_parser(
        "mapdump",
        parents=[common],
        help="dump and decode all V2 map payloads (read-only: cannot move the robot)",
    )
    p.add_argument("--mid", help="map id override (default: discover the active map)")
    p.add_argument(
        "--out",
        default="docs/map-raw",
        help="directory for raw replies + decoded JSON (default docs/map-raw)",
    )
    p.add_argument(
        "--pose",
        action="store_true",
        help="also fetch getPos, as a frame anchor (still read-only)",
    )
    p.set_defaults(func=cmd_mapdump)

    return parser


def main() -> int:
    _load_env()
    args = build_parser().parse_args()
    try:
        return asyncio.run(args.func(args))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except InvalidAuthenticationError:
        print(
            "login rejected by Ecovacs.\n"
            "  Check ECOVACS_EMAIL / ECOVACS_PASSWORD / ECOVACS_COUNTRY in .env.\n"
            "  ECOVACS_COUNTRY must be the country your account was registered in.",
            file=sys.stderr,
        )
        return 2
    except DeviceVerificationRequiredError:
        print(
            "Ecovacs requires this client to be verified (error 1013).\n"
            "  Run once, in a terminal:  .venv/bin/python tools/login.py\n"
            "  It e-mails you a code, completes the login, and caches the token.",
            file=sys.stderr,
        )
        return 6
    except ClientError as exc:
        print(f"network error talking to Ecovacs: {exc}", file=sys.stderr)
        return 3
    except DeebotError as exc:
        print(f"deebot error: {exc}", file=sys.stderr)
        return 4


def _load_env() -> None:
    """Read credentials from `.env` if present (real env vars still win)."""
    load_env_file()


if __name__ == "__main__":
    raise SystemExit(main())
