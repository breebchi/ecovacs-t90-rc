"""Canonical command results shared by every brand.

A driver answers a command with a `CommandResult`. It deliberately carries the *wire* rcp
and body as well as the decoded code/message, so the gateway command log and `/api/raw`
keep showing what actually went over the link. The smoke test and anyone debugging a
firmware quirk both depend on that being visible.

Failures are two different things and are not interchangeable:

* `UnsupportedCommand` - the robot does not implement the action; the API answers 400.
* `RobotCommandError` - the link failed before the robot could answer; the API answers 502.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


class UnsupportedCommand(ValueError):
    """The robot does not implement this action (the capability is absent)."""


class RobotCommandError(RuntimeError):
    """The link failed before the robot could answer."""


@dataclass(frozen=True)
class CommandResult:
    """One command, its wire payload and the decoded reply."""

    rcp: str
    body: Any = None
    code: int | None = None
    message: str = ""
    reply: Mapping[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Firmware codes: 0 is ok; None means the link carries no code at all."""
        return self.code in (0, None)

    def as_log_entry(self) -> dict[str, Any]:
        """The `state.log` shape. Wire-level keys are the contract the smoke test checks."""
        return {"rcp": self.rcp, "body": self.body, "code": self.code}

