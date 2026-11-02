"""Unwrapping the reply envelope.

Ecovacs answers a robot RCP in one of two shapes:

    {"body": {"code": 0, "msg": "ok"}, "header": {...}}                    # direct
    {"ret": "ok", "resp": {"body": {...}, "header": {...}}, "id": "9mrZ"}  # p2p wrapped

The wrapped form is what the robot actually sends over `iot/p2p/...`, and it carries the
firmware version, so both callers need it. Keep this in one place: getting it wrong makes
every successful command look like a failure.
"""

from __future__ import annotations

from typing import Any


def _unwrap(reply: Any) -> dict[str, Any]:
    if not isinstance(reply, dict):
        return {}
    resp = reply.get("resp")
    if isinstance(resp, dict):
        return resp
    return reply


def reply_body(reply: Any) -> dict[str, Any]:
    """The `body` of a reply, whichever envelope it arrived in."""
    body = _unwrap(reply).get("body")
    return body if isinstance(body, dict) else {}


def reply_code(reply: Any) -> int | None:
    """The numeric `code`, or None when the reply carries none."""
    code = reply_body(reply).get("code")
    return code if isinstance(code, int) else None


def reply_message(reply: Any) -> str:
    message = reply_body(reply).get("msg")
    return message if isinstance(message, str) else ""


def reply_headers(reply: Any) -> dict[str, Any]:
    """Reply header: firmware version, protocol version, timezone."""
    header = _unwrap(reply).get("header")
    return header if isinstance(header, dict) else {}
