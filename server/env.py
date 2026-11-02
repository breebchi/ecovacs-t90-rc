"""Tiny `.env` reader for local secrets.

Deliberately hand-rolled instead of pulling in a dotenv package:

* no **variable expansion** — a password containing `$` is not mangled;
* no inline-comment stripping — a password containing `#` is not mangled;
* values are never logged, echoed or reported anywhere;
* real environment variables always win, so `ECOVACS_PASSWORD=x python tools/probe.py`
  overrides the file.

Format: one `KEY=value` per line. `#` at the start of a line is a comment. Surrounding
single or double quotes are stripped. No `export` prefixes, no expansion, no inline
comments. Unset means leave alone.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

ENV_FILE_VAR = "ECOVACS_ENV_FILE"
DEFAULT_NAME = ".env"


def env_file_path(explicit: Path | None = None) -> Path:
    """Where to look for the secrets file."""
    if explicit is not None:
        return explicit
    override = os.environ.get(ENV_FILE_VAR)
    if override:
        return Path(override).expanduser()
    return Path.cwd() / DEFAULT_NAME


def load_env_file(path: Path | None = None) -> Path | None:
    """Load `KEY=value` pairs into os.environ. Returns the file used, or None.

    Never raises on a malformed line: a typo in `.env` should not break startup with a
    stack trace that might contain neighbouring lines.
    """
    candidate = env_file_path(path)
    if not candidate.is_file():
        return None

    try:
        text = candidate.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"warning: cannot read {candidate}: {exc}", file=sys.stderr)
        return None

    _warn_if_loose_permissions(candidate)

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip().removeprefix("export ").strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        # setdefault, so a real environment variable is never clobbered by the file.
        os.environ.setdefault(key, value)

    return candidate


def _warn_if_loose_permissions(path: Path) -> None:
    """A secrets file the whole machine can read deserves a nudge (path only, no values)."""
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(
            f"warning: {path} is readable by other users — `chmod 600 {path}` is recommended",
            file=sys.stderr,
        )
