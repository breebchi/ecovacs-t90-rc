"""The `move` payload the firmware actually accepts.

Two separate traps, both found by measurement on a T90 PRO OMNI (firmware 1.103.0), and both
of which return a misleading error:

1. **Turns need an `a` field.** `{"act": "turnLeft"}` is refused with

       20011  "format error"

   which reads like a malformed command. Add `a` and the same act is accepted:

       {"act": "turnLeft", "a": 178}  ->  code 0, robot rotates

   `forward` and `backward` work without `a`, so only turns require it.

2. **`SpinLeft` / `SpinRight` are the older protocol's names, not this one's.** Sending them
   here yields `20004 "unkown act type"` (their typo). The `MOVE_ACTION` table in
   `ecovacs-deebot.js` maps left→SpinLeft, which is correct for older models and misleading
   for this generation.

What `a` *means* is not fully settled: it may be the current heading used as a reference, or
the angle to turn. The measured rotation with `a` = the current heading was ~205°, which is
consistent with either "a is ignored filler" or "a is an angle with overshoot". Use
`probe.py step turnLeft --angle <n> --yes` to settle it on your firmware.
"""

from __future__ import annotations

import os
from typing import Any

# Measured on a T90 PRO OMNI with three holds (319 ms → 17°, 565 ms → 28°, 1065 ms → 55°).
# A least-squares fit gives 51.4 °/s with an intercept of ≈0°, i.e. rotation is simply
# proportional to how long the turn is left running. `move stop` interrupts it, so an
# arbitrary angle is "turn, wait degrees/rate seconds, stop". Override per firmware.
DEFAULT_TURN_RATE_DEG_S = float(os.environ.get("ECOVACS_TURN_RATE_DEG_S", "51.4"))
MIN_TURN_HOLD_MS = 60
MAX_TURN_DEGREES = 360.0

# Acts that are rejected unless an `a` field accompanies them (measured: turnLeft).
TURN_ACTS: frozenset[str] = frozenset({"turnLeft", "turnRight", "turnAround"})

# Everything the UI and the HTTP API may ask for.
DRIVE_ACTS: frozenset[str] = frozenset({"forward", "backward", "turnLeft", "turnRight", "turnAround", "stop"})

# Names other Ecovacs generations use, kept so the error message can explain a 20004.
_LEGACY_HINTS: dict[str, str] = {
    "SpinLeft": "turnLeft",
    "SpinRight": "turnRight",
    "trunAround": "turnAround",
}


def to_firmware(act: str) -> str:
    """This firmware uses the friendly act names as-is.

    Unknown values pass through so `probe.py raw` can still experiment.
    """
    return act


def move_payload(act: str, heading: int | None = None, *, angle: int | None = None) -> dict[str, Any]:
    """Build the `body.data` for a `move` command.

    `angle` wins over `heading` when both are given: `heading` is the robot's current pose,
    used as a sensible default for the required `a` field.
    """
    body: dict[str, Any] = {"act": to_firmware(act)}
    if act in TURN_ACTS or angle is not None:
        body["a"] = int(angle if angle is not None else (heading or 0))
    return body


def turn_hold_ms(degrees: float, rate_deg_s: float = DEFAULT_TURN_RATE_DEG_S) -> int:
    """How long to hold a turn command to rotate approximately `degrees`.

    Clamped rather than validated: a 0° request becomes the minimum 60 ms (a nudge), and a
    720° request becomes one full revolution, because the firmware stops a turn by itself
    at ~200° anyway — anything longer is a wasted hold.
    """
    magnitude = min(abs(float(degrees)), MAX_TURN_DEGREES)
    if rate_deg_s <= 0:
        raise ValueError("turn rate must be positive")
    return max(MIN_TURN_HOLD_MS, int(round(1000.0 * magnitude / rate_deg_s)))


def turn_act(direction: str) -> str:
    if direction not in {"left", "right"}:
        raise ValueError(f"turn direction must be 'left' or 'right', not {direction!r}")
    return "turnLeft" if direction == "left" else "turnRight"


def describe_acts() -> str:
    return (
        "forward, backward, turnLeft, turnRight, turnAround, stop "
        "(turns also require the 'a' field)"
    )


def explain_code(code: int | None, act: str) -> str | None:
    """Turn a numeric reply code into something actionable."""
    if code in (0, None):
        return None
    if code == 20004:
        legacy = _LEGACY_HINTS.get(act)
        if legacy:
            return f"{act!r} is the older protocol's name — this firmware wants {legacy!r}"
        return "the act is not implemented on this firmware"
    if code == 20011:
        if act in TURN_ACTS:
            return "a turn needs the 'a' field alongside 'act' (it is required for turns)"
        return "the command shape was rejected — a required field is probably missing"
    if code == 20003:
        return "this firmware does not implement that RCP at all"
    return None
