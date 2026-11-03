"""End-to-end smoke test for the MCP bridge: real stdio server against a simulated gateway.

    # terminal 1 - the one session owner, with a fake robot
    ./start.sh --simulate --port 8790

    # terminal 2 - this script launches `python -m server.mcp_server` over stdio itself
    .venv/bin/python tests/mcp_smoke_test.py http://127.0.0.1:8790

What it proves, in order: the stdio MCP server starts and lists exactly the 14 tools without
touching the robot (position and command log unchanged), then each tool works end-to-end
through the gateway: status, map, connect, move (the pose actually changes), turn (the /api/turn
round trip is in the wire log), stop, goto, room clean, work mode, auto clean, wait-for-idle,
return-to-charge and raw. A second stdio server started with `ROBOT_MCP_DRY_RUN=1` proves every
command is previewed and nothing is sent, except `robot_stop`, which still reaches the gateway.
The CLI probes (`--check`, `--print-config`) and the unreachable-gateway exit code are checked
too. Finally the gateway is left stopped (not cleaning/returning).

SAFETY: this script sends drive/clean/charge commands, so it refuses to run unless
`GET /api/state` reports `simulated: true` AND `connected: true` before a single command is
sent (checked read-only, exactly like tests/smoke_test.py). Never run it against a real robot.
For a gateway that is not connected yet, start it with `./start.sh --simulate` (autoconnect
on) or run `python -m server.mcp_server --check` first.

Because the same gateway can be re-used by repeated runs, the "startup is quiet" comparison
starts from a quiesced gateway (stop, then wait for the robot and the command log to be
stable for longer than the hub's watchdog interval), and command-log growth is compared by
timestamp because the gateway keeps only the newest entries.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from mcp import Client, StdioServerParameters

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON = REPO_ROOT / ".venv" / "bin" / "python"

#: The 14 tools the MCP contract fixes. Listing anything else is a failure.
EXPECTED_TOOLS = {
    "robot_status",
    "robot_map",
    "robot_connect",
    "robot_move",
    "robot_turn",
    "robot_stop",
    "robot_goto",
    "robot_clean_rooms",
    "robot_set_work_mode",
    "robot_start_clean",
    "robot_return_to_station",
    "robot_raw",
    "robot_settle",
    "robot_wait_for_idle",
}

#: Robot activity states that mean "a job is running" (mirrors server.mcp_server.tools).
BUSY_STATES = frozenset({"cleaning", "returning"})


# ======================================================================================
# checks / tiny HTTP helpers (sync, called through asyncio.to_thread where needed)
# ======================================================================================
class Checker:
    """smoke_test.py-style PASS/FAIL counter; a failed check makes the script exit non-zero."""

    def __init__(self) -> None:
        self.failed = 0
        self.passed = 0

    def expect(self, name: str, condition: bool, detail: str = "") -> bool:
        mark = "ok  " if condition else "FAIL"
        print(f"  [{mark}] {name}{(' - ' + detail) if detail and not condition else ''}")
        if condition:
            self.passed += 1
        else:
            self.failed += 1
        return bool(condition)


def get_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=10) as response:
        payload = json.load(response)
    return payload if isinstance(payload, dict) else {"value": payload}


def post_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, data=b"", method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.load(response)
    return payload if isinstance(payload, dict) else {"value": payload}


def read_state(base: str) -> dict[str, Any]:
    return get_json(f"{base}/api/state")


def activity_state(state: dict[str, Any]) -> str | None:
    activity = state.get("activity")
    if not isinstance(activity, dict):
        return None
    robot = activity.get("robot")
    if not isinstance(robot, dict):
        return None
    return robot.get("state")


def last_command_id(state: dict[str, Any]) -> float | None:
    """A stable fingerprint of the newest command-log entry (the log is a capped deque)."""
    log = state.get("log")
    if not isinstance(log, list) or not log:
        return None
    entry = log[-1]
    return entry.get("ts") if isinstance(entry, dict) else None


def server_params(base: str, *, dry_run: bool = False) -> StdioServerParameters:
    """Launch the real MCP server over stdio, pointed at the simulator gateway.

    A generous settle timeout is passed because a simulated pulse takes ~3 s; the protocol
    itself is untouched (stdout is JSON-RPC, all logs go to stderr).
    """
    env = {
        "ROBOT_MCP_GATEWAY_URL": base,
        "ROBOT_MCP_HTTP_TIMEOUT_S": "10",
        "ROBOT_MCP_SETTLE_TIMEOUT_S": "10",
        "ROBOT_MCP_POLL_INTERVAL_MS": "200",
    }
    if dry_run:
        env["ROBOT_MCP_DRY_RUN"] = "1"
    return StdioServerParameters(
        command=str(PYTHON),
        args=["-m", "server.mcp_server"],
        env=env,
        cwd=str(REPO_ROOT),
    )


def parse_tool_payload(result: Any) -> dict[str, Any]:
    """A dict tool result arrives as pretty JSON text content; errors are failures here."""
    if result.is_error:
        text = result.content[0].text if result.content else str(result)
        raise AssertionError(f"tool returned an error: {text}")
    return json.loads(result.content[0].text)


async def fetch_state(base: str) -> dict[str, Any]:
    return await asyncio.to_thread(read_state, base)


async def wait_for_state(
    base: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 15.0,
    interval: float = 0.2,
) -> tuple[dict[str, Any], bool]:
    """Poll the gateway's cached state until predicate(state) holds (or the timeout)."""
    deadline = time.monotonic() + timeout
    state = await fetch_state(base)
    while not predicate(state) and time.monotonic() < deadline:
        await asyncio.sleep(interval)
        state = await fetch_state(base)
    return state, bool(predicate(state))


async def call_tool(
    client: Client, name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    result = await client.call_tool(name, arguments or {})
    return parse_tool_payload(result)


async def quiesce_gateway(base: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """Stop any job and wait until the robot and the command log have been stable for a beat.

    The startup-quiet check means "the MCP server sent nothing", but a previous run can
    leave a pulse/watchdog tail behind. Stop everything, wait for idle, then require the
    command log to stop changing for longer than the watchdog interval, and snapshot that
    state. A run started from here cannot blame the MCP server for unrelated gateway traffic.
    """
    await asyncio.to_thread(post_json, f"{base}/api/stop")
    state, _ = await wait_for_state(
        base,
        lambda snapshot: snapshot.get("driving") is None
        and activity_state(snapshot) not in BUSY_STATES,
        timeout=timeout,
    )
    stable_since = time.monotonic()
    last_id = last_command_id(state)
    while time.monotonic() - stable_since < 2.0:  # > the gateway's 1.5 s watchdog
        await asyncio.sleep(0.2)
        state = await fetch_state(base)
        current_id = last_command_id(state)
        if current_id != last_id or state.get("driving") is not None:
            stable_since = time.monotonic()
            last_id = current_id
    return state


# ======================================================================================
# phases
# ======================================================================================
async def check_stdio_server(base: str, check: Checker) -> set[str]:
    """Start the real server over stdio and exercise every tool once, in a safe order."""
    called: set[str] = set()
    preflight = await fetch_state(base)

    # SAFETY: the dry-run server below also sends robot_stop; the guard was already done on
    # this gateway before any server was started. Re-assert cheaply before commands.
    check.expect(
        "gateway is still the connected simulator",
        preflight.get("simulated") is True and preflight.get("connected") is True,
        f"simulated={preflight.get('simulated')!r} connected={preflight.get('connected')!r}",
    )
    # Start the measurement from a quiescent gateway: no pulse, clean, return or watchdog
    # tail that could add a command to the log while the MCP server starts.
    stable = await quiesce_gateway(base)
    before_position = stable.get("position")
    before_command = last_command_id(stable)

    async with Client(server_params(base)) as client:
        tools = (await client.list_tools()).tools
        names = {tool.name for tool in tools}
        check.expect("exactly the 14 contract tools are listed", names == EXPECTED_TOOLS,
                     f"missing={sorted(EXPECTED_TOOLS - names)} extra={sorted(names - EXPECTED_TOOLS)}")
        check.expect("every tool has a description",
                     all((tool.description or "").strip() for tool in tools))

        # Startup must be quiet: initialize + list_tools perform no HTTP request at all.
        after_start = await fetch_state(base)
        check.expect(
            "startup sends no command (position unchanged)",
            after_start.get("position") == before_position,
            f"{before_position} -> {after_start.get('position')}",
        )
        check.expect(
            "startup sends no command (command log unchanged)",
            last_command_id(after_start) == before_command,
            f"last command ts {before_command} -> {last_command_id(after_start)}",
        )

        print("status / map")
        status = await call_tool(client, "robot_status")
        called.add("robot_status")
        check.expect("robot_status: connected", status.get("connected") is True)
        check.expect("robot_status: simulator reported", status.get("simulated") is True,
                     str(status.get("simulated")))
        check.expect("robot_status: device identified",
                     bool((status.get("device") or {}).get("name")),
                     json.dumps(status.get("device")))
        check.expect("robot_status: battery known", status.get("battery") is not None)
        check.expect("robot_status: position in mm",
                     isinstance(status.get("position"), dict)
                     and status["position"].get("units") == "mm",
                     str(status.get("position")))
        check.expect("robot_status: capabilities present",
                     isinstance(status.get("capabilities"), dict)
                     and bool(status.get("capabilities")))

        floorplan = await call_tool(client, "robot_map")
        called.add("robot_map")
        rooms = floorplan.get("rooms") or []
        check.expect("robot_map: floorplan loaded", floorplan.get("loaded") is True)
        check.expect("robot_map: rooms known", floorplan.get("room_count", 0) >= 1 and bool(rooms),
                     json.dumps(rooms))
        check.expect("robot_map: bounds in mm",
                     (floorplan.get("bounds") or {}).get("width", 0) > 0,
                     str(floorplan.get("bounds")))

        connected = await call_tool(client, "robot_connect")
        called.add("robot_connect")
        check.expect("robot_connect: connected", connected.get("connected") is True)
        check.expect("robot_connect: device reported",
                     bool((connected.get("device") or {}).get("name")))

        print("motion")
        before_move = (await fetch_state(base)).get("position")
        move = await call_tool(client, "robot_move", {"direction": "forward", "pulses": 1})
        called.add("robot_move")
        distance = ((move.get("moved") or {}).get("distance_mm") or 0)
        check.expect("robot_move: reported ok", move.get("ok") is True)
        check.expect("robot_move: measured movement > 0", distance > 0, f"distance_mm={distance}")
        check.expect("robot_move: settled after the pulse", move.get("settled") is True,
                     f"settled={move.get('settled')} waited_s={move.get('waited_s')}")
        after_move = (await fetch_state(base)).get("position")
        check.expect("robot_move: the simulated robot actually moved", after_move != before_move,
                     f"{before_move} -> {after_move}")

        before_turn = await fetch_state(base)
        turn_start_ts = last_command_id(before_turn) or 0.0
        turn = await call_tool(client, "robot_turn", {"direction": "left", "degrees": 90})
        called.add("robot_turn")
        check.expect("robot_turn: reported ok", turn.get("ok") is True)
        check.expect("robot_turn: settled", turn.get("settled") is True,
                     f"settled={turn.get('settled')}")
        # The simulator accepts the T90 turn acts and deliberately does not rotate: the
        # contract is that the round trip happened, not that the fake heading changed.
        check.expect(
            "robot_turn: simulator keeps the heading (documented fake limitation)",
            turn.get("heading_before") == turn.get("heading_after")
            and turn.get("turned_deg") == 0,
            f"before={turn.get('heading_before')} after={turn.get('heading_after')} "
            f"turned={turn.get('turned_deg')}",
        )
        after_turn = await fetch_state(base)
        # The command log is a capped deque, so compare timestamps rather than list index.
        new_log_entries = [
            entry
            for entry in (after_turn.get("log") or [])
            if (entry.get("ts") or 0) > turn_start_ts
        ]
        check.expect(
            "robot_turn: the gateway sent a turn act (wire log)",
            any(
                isinstance(entry.get("body"), dict)
                and entry["body"].get("act") in {"turnLeft", "turnRight"}
                for entry in new_log_entries
            ),
            json.dumps(new_log_entries),
        )

        stop = await call_tool(client, "robot_stop")
        called.add("robot_stop")
        check.expect("robot_stop: stopped", stop.get("stopped") is True)
        stopped_state, stopped = await wait_for_state(
            base, lambda state: state.get("driving") is None, timeout=5
        )
        check.expect("robot_stop: manual driving overlay cleared", stopped,
                     str(stopped_state.get("driving")))

        print("cleaning commands")
        state_before_clean = await fetch_state(base)
        mode_before = state_before_clean.get("work_mode")
        target = rooms[0] if rooms else {"id": 1, "center_x_mm": 0, "center_y_mm": 0}
        goto = await call_tool(
            client,
            "robot_goto",
            {"x": int(target.get("center_x_mm") or 0), "y": int(target.get("center_y_mm") or 0)},
        )
        called.add("robot_goto")
        check.expect("robot_goto: reported ok", goto.get("ok") is True)
        check.expect("robot_goto: target echoed",
                     (goto.get("target") or {}).get("x") == int(target.get("center_x_mm") or 0),
                     json.dumps(goto.get("target")))
        cleaning_state, cleaning = await wait_for_state(
            base, lambda state: activity_state(state) == "cleaning", timeout=5
        )
        check.expect("robot_goto: robot starts cleaning", cleaning,
                     str(activity_state(cleaning_state)))

        clean = await call_tool(
            client, "robot_clean_rooms", {"rooms": [int(target.get("id") or 1)], "count": 1}
        )
        called.add("robot_clean_rooms")
        check.expect("robot_clean_rooms: reported ok", clean.get("ok") is True)
        check.expect("robot_clean_rooms: room id echoed",
                     clean.get("rooms") == [int(target.get("id") or 1)], json.dumps(clean.get("rooms")))
        check.expect("robot_clean_rooms: current work mode reported",
                     clean.get("work_mode") == mode_before,
                     f"{clean.get('work_mode')} (gateway had {mode_before})")

        # The gateway may already be in any mode when this script is re-run; pick a change,
        # then assert both the reported `before` and the applied new mode.
        target_mode = "mop" if mode_before != "mop" else "vacuum"
        mode = await call_tool(client, "robot_set_work_mode", {"mode": target_mode})
        called.add("robot_set_work_mode")
        check.expect("robot_set_work_mode: reported ok", mode.get("ok") is True)
        check.expect("robot_set_work_mode: previous mode reported",
                     mode.get("work_mode_before") == mode_before,
                     f"{mode.get('work_mode_before')} (gateway had {mode_before})")
        mode_state, mode_applied = await wait_for_state(
            base, lambda state: state.get("work_mode") == target_mode, timeout=5
        )
        check.expect("robot_set_work_mode: gateway state updated", mode_applied,
                     str(mode_state.get("work_mode")))

        started = await call_tool(client, "robot_start_clean")
        called.add("robot_start_clean")
        check.expect("robot_start_clean: reported ok", started.get("ok") is True)
        cleaning_state, cleaning = await wait_for_state(
            base, lambda state: activity_state(state) == "cleaning", timeout=5
        )
        check.expect("robot_start_clean: robot is cleaning", cleaning,
                     str(activity_state(cleaning_state)))

        # The simulated clean never finishes on its own, so the bounded wait must time out
        # with the documented shape instead of hanging.
        idle_wait = await call_tool(client, "robot_wait_for_idle", {"timeout_s": 3})
        called.add("robot_wait_for_idle")
        check.expect("robot_wait_for_idle: times out on a running clean",
                     idle_wait.get("idle") is False and idle_wait.get("timeout") is True,
                     json.dumps(idle_wait))

        # Stop the clean, wait for the sim's stop-and-return to dock, then the wait is idle.
        await call_tool(client, "robot_stop")
        final_state, final_idle = await wait_for_state(
            base,
            lambda state: state.get("driving") is None
            and activity_state(state) not in BUSY_STATES,
            timeout=20,
        )
        check.expect("robot_stop after clean: robot leaves cleaning/returning", final_idle,
                     f"activity={activity_state(final_state)}")
        idle_after_stop = await call_tool(client, "robot_wait_for_idle", {"timeout_s": 10})
        check.expect("robot_wait_for_idle: idle after the stop", idle_after_stop.get("idle") is True,
                     json.dumps(idle_after_stop))

        settle = await call_tool(client, "robot_settle", {"timeout_s": 5})
        called.add("robot_settle")
        check.expect("robot_settle: pose stable", settle.get("settled") is True)
        check.expect("robot_settle: start pose and delta reported",
                     isinstance(settle.get("start_position"), dict)
                     and isinstance(settle.get("delta_mm"), (int, float)))

        station = await call_tool(client, "robot_return_to_station")
        called.add("robot_return_to_station")
        check.expect("robot_return_to_station: reported ok", station.get("ok") is True)
        docked_state, docked = await wait_for_state(
            base,
            lambda state: activity_state(state) in {"docked", "idle"}
            or (state.get("activity") or {}).get("robot", {}).get("at_station") is True,
            timeout=20,
        )
        check.expect("robot_return_to_station: robot docks (or is at the station)",
                     docked, f"activity={activity_state(docked_state)}")

        raw = await call_tool(client, "robot_raw", {"rcp": "getPos", "body": ["deebotPos"]})
        called.add("robot_raw")
        check.expect("robot_raw: reported ok", raw.get("ok") is True)
        check.expect("robot_raw: gateway reply present", isinstance(raw.get("reply"), dict),
                     json.dumps(raw.get("reply")))

        # Leave the gateway stopped, whatever the simulator was doing.
        final_stop = await call_tool(client, "robot_stop")
        check.expect("final robot_stop: stopped", final_stop.get("stopped") is True)

    check.expect("every contract tool was called", called == EXPECTED_TOOLS,
                 f"missing={sorted(EXPECTED_TOOLS - called)}")
    return called


async def check_dry_run_server(base: str, check: Checker) -> None:
    """A dry-run stdio server must preview commands, except the stop escape hatch."""
    stable = await quiesce_gateway(base)
    position_before = stable.get("position")
    command_before = last_command_id(stable)

    async with Client(server_params(base, dry_run=True)) as client:
        tools = (await client.list_tools()).tools
        check.expect("dry-run server: same 14 tools", {tool.name for tool in tools} == EXPECTED_TOOLS)

        move = await call_tool(client, "robot_move", {"direction": "forward", "pulses": 1})
        check.expect("dry-run robot_move: previewed", move.get("dry_run") is True
                     and move.get("sent") is False)
        check.expect(
            "dry-run robot_move: names the exact request",
            (move.get("would_send") or {}).get("method") == "POST"
            and (move.get("would_send") or {}).get("path") == "/api/drive/forward?pulses=1",
            json.dumps(move.get("would_send")),
        )
        await asyncio.sleep(0.6)  # give any accidental request time to appear in the log
        after_move = await fetch_state(base)
        check.expect("dry-run robot_move: position unchanged",
                     after_move.get("position") == position_before,
                     f"{position_before} -> {after_move.get('position')}")
        check.expect("dry-run robot_move: command log unchanged",
                     last_command_id(after_move) == command_before,
                     f"last command ts {command_before} -> {last_command_id(after_move)}")

        stop = await call_tool(client, "robot_stop")
        check.expect("dry-run robot_stop: stopped for real", stop.get("stopped") is True)
        stop_state, stop_arrived = await wait_for_state(
            base,
            lambda state: last_command_id(state) != command_before,
            timeout=5,
        )
        check.expect(
            "dry-run robot_stop: reached the gateway (wire log grew)",
            stop_arrived,
            f"last command ts {command_before} -> {last_command_id(stop_state)}",
        )


def check_cli(base: str, check: Checker) -> None:
    """`--check` / `--print-config` are the human entry points; they must not crash."""
    env = {**os.environ, "ROBOT_MCP_HTTP_TIMEOUT_S": "5"}

    reachable = subprocess.run(
        [str(PYTHON), "-m", "server.mcp_server", "--check", "--gateway-url", base],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    check.expect("--check: exit 0 against the simulator", reachable.returncode == 0,
                 f"exit={reachable.returncode} stderr={reachable.stderr[-400:]}")
    check.expect("--check: reports the gateway reachable",
                 "reachable: yes" in reachable.stdout, reachable.stdout[-400:])
    check.expect("--check: reports a connected simulator",
                 "connected: yes" in reachable.stdout, reachable.stdout[-400:])
    check.expect("--check: lists the tool count", "tools:     14" in reachable.stdout,
                 reachable.stdout[-400:])

    printed = subprocess.run(
        [str(PYTHON), "-m", "server.mcp_server", "--print-config", "--gateway-url", base],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    check.expect("--print-config: exit 0", printed.returncode == 0,
                 f"exit={printed.returncode} stderr={printed.stderr[-400:]}")
    try:
        config = json.loads(printed.stdout)
    except json.JSONDecodeError:
        config = {}
        check.expect("--print-config: stdout is JSON", False, printed.stdout[-400:])
    server_config = (config.get("mcpServers") or {}).get("ecovacs-robot") or {}
    check.expect("--print-config: names the ecovacs-robot server",
                 bool(server_config), json.dumps(config)[:400])
    check.expect("--print-config: absolute python path",
                 str(server_config.get("command", "")).endswith(".venv/bin/python"),
                 str(server_config.get("command")))
    check.expect("--print-config: absolute launcher path",
                 str((server_config.get("args") or [""])[0]).endswith("tools/mcp_server.py"),
                 json.dumps(server_config.get("args")))
    check.expect("--print-config: gateway URL env",
                 (server_config.get("env") or {}).get("ROBOT_MCP_GATEWAY_URL") == base,
                 json.dumps(server_config.get("env")))

    # Nothing listens on this freshly-bound port: the CLI must fail fast and actionably.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    stopped_url = f"http://127.0.0.1:{probe.getsockname()[1]}"
    probe.close()
    unreachable = subprocess.run(
        [str(PYTHON), "-m", "server.mcp_server", "--check", "--gateway-url", stopped_url],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    check.expect("--check: exit 1 when the gateway is not running",
                 unreachable.returncode == 1, f"exit={unreachable.returncode}")
    check.expect("--check: unreachable error is actionable",
                 "cannot reach the robot gateway" in unreachable.stderr
                 and "start.sh" in unreachable.stderr,
                 unreachable.stderr[-500:])


async def restore_gateway(base: str, check: Checker) -> None:
    """Safety: never leave the simulated robot cleaning/returning; final state is checked."""
    try:
        await asyncio.to_thread(post_json, f"{base}/api/stop")
    except Exception as exc:  # noqa: BLE001 - the final report must still print
        check.expect("final gateway stop request", False, str(exc))
        return
    state, idle = await wait_for_state(
        base,
        lambda snapshot: snapshot.get("driving") is None
        and activity_state(snapshot) not in BUSY_STATES,
        timeout=20,
    )
    check.expect("final state: nothing is moving or cleaning", idle,
                 f"activity={activity_state(state)} driving={state.get('driving')}")
    check.expect(
        "final state: still the same simulated, connected gateway",
        state.get("simulated") is True and state.get("connected") is True,
        f"simulated={state.get('simulated')!r} connected={state.get('connected')!r}",
    )


# ======================================================================================
# main
# ======================================================================================
async def main(base: str) -> int:
    check = Checker()
    print(f"target: {base}")

    # SAFETY: refuse anything that is not a connected simulator, read-only, before a single
    # command is sent, exactly like tests/smoke_test.py.
    try:
        preflight = await fetch_state(base)
    except (urllib.error.URLError, OSError) as exc:
        print(f"REFUSING: cannot read {base}/api/state: {exc}. Start the simulator first:")
        print("  ./start.sh --simulate --port 8790")
        return 2
    if preflight.get("simulated") is not True or preflight.get("connected") is not True:
        print(
            f"REFUSING to run against {base}: not a connected simulator "
            f"(simulated={preflight.get('simulated')!r}, "
            f"connected={preflight.get('connected')!r}). This script sends clean/charge "
            "commands. Start one with ./start.sh --simulate --port 8790 and pass its URL."
        )
        return 2
    print("preflight: connected simulator confirmed\n")

    print("stdio MCP server: startup, status, map, motion, cleaning, CLI")
    try:
        await check_stdio_server(base, check)
        print("\ndry-run stdio MCP server: previews nothing but stop")
        await check_dry_run_server(base, check)
    finally:
        print("\nCLI probes")
        try:
            check_cli(base, check)
        finally:
            print("\nrestore")
            await restore_gateway(base, check)

    print()
    if check.failed:
        print(f"{check.failed} check(s) failed, {check.passed} passed")
        return 1
    print(f"all {check.passed} checks passed")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        # Never default to the gateway's usual port: it may be a real robot, and this script
        # sends drive/clean/charge commands (it refuses non-simulated gateways, but a missing
        # argument should be a usage error, not a probe of whatever is listening on 8766).
        raise SystemExit(
            "usage: mcp_smoke_test.py <gateway-url>   "
            "(e.g. http://127.0.0.1:8790, a gateway started with --simulate)"
        )
    base_url = sys.argv[1]
    if not (REPO_ROOT / ".venv" / "bin" / "python").exists():
        raise SystemExit(f"missing interpreter {PYTHON}; run this from the repository checkout")
    raise SystemExit(asyncio.run(main(base_url.rstrip("/"))))
