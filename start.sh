#!/usr/bin/env bash
#
# Prepare and start the DEEBOT control gateway.
#
#   ./start.sh                 set up if needed, then start against the real robot
#   ./start.sh --simulate      same, but with a fake robot (no account, nothing moves)
#   ./start.sh --login         run the one-time interactive login first, then start
#   ./start.sh --port 9000     listen somewhere else
#   ./start.sh --setup-only    install dependencies and stop
#
# The gateway connects to the robot on startup, so the page is live when you open it.
#
# Safe to re-run: the virtualenv is created once, dependencies are reinstalled only when
# requirements.txt changes, and .env is never overwritten.

set -euo pipefail

cd "$(dirname "$0")"

PORT=8766
HOST=127.0.0.1
SIMULATE=0
DO_LOGIN=0
SETUP_ONLY=0
MIN_PY="3.12"

usage() {
  sed -n '3,12p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --simulate)   SIMULATE=1 ;;
    --login)      DO_LOGIN=1 ;;
    --setup-only) SETUP_ONLY=1 ;;
    --port)       PORT="${2:?--port needs a value}"; shift ;;
    --host)       HOST="${2:?--host needs a value}"; shift ;;
    -h|--help)    usage 0 ;;
    *)            echo "unknown option: $1" >&2; usage 1 ;;
  esac
  shift
done

say()  { printf '\033[36m▸\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m✖\033[0m %s\n' "$*" >&2; exit 1; }

# --------------------------------------------------------------------------------------
# 1. a usable interpreter
# --------------------------------------------------------------------------------------
PY=""
for candidate in python3.13 python3.12 python3; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c "import sys; raise SystemExit(0 if sys.version_info >= (${MIN_PY//./,}) else 1)" 2>/dev/null; then
    PY="$candidate"
    break
  fi
done
[ -n "$PY" ] || die "need Python >= ${MIN_PY} (tried python3.13, python3.12, python3)"

# --------------------------------------------------------------------------------------
# 2. virtualenv + dependencies (idempotent)
# --------------------------------------------------------------------------------------
if [ ! -x .venv/bin/python ]; then
  say "creating .venv with $PY"
  "$PY" -m venv .venv
fi

STAMP=.venv/.requirements-installed
if [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
  say "installing dependencies"
  ./.venv/bin/python -m pip install --quiet --upgrade pip
  ./.venv/bin/python -m pip install --quiet -r requirements.txt
  touch "$STAMP"
else
  say "dependencies up to date"
fi

[ "$SETUP_ONLY" -eq 1 ] && { say "setup complete"; exit 0; }

# --------------------------------------------------------------------------------------
# 3. credentials
# --------------------------------------------------------------------------------------
if [ "$SIMULATE" -eq 0 ]; then
  if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    warn "created .env from .env.example"
    die "fill in ECOVACS_EMAIL and ECOVACS_PASSWORD in .env, then run ./start.sh again"
  fi

  if ! ./.venv/bin/python - <<'PYCHECK'
import sys
from pathlib import Path
sys.path.insert(0, ".")
from server.env import load_env_file
load_env_file()
import os
sys.exit(0 if os.environ.get("ECOVACS_EMAIL") and os.environ.get("ECOVACS_PASSWORD") else 1)
PYCHECK
  then
    die "ECOVACS_EMAIL / ECOVACS_PASSWORD are empty in .env"
  fi

  # A cached token means login is done. Without one, Ecovacs will answer 1013.
  if [ ! -f .ecovacs-account.json ] && [ "$DO_LOGIN" -eq 0 ]; then
    say "no cached login found — running the one-time login first"
    DO_LOGIN=1
  fi
fi

if [ "$DO_LOGIN" -eq 1 ]; then
  say "logging in (Ecovacs may e-mail a verification code)"
  ./.venv/bin/python tools/login.py || die "login failed — fix the cause above and re-run"
  say "login cached"
fi

# --------------------------------------------------------------------------------------
# 4. start
# --------------------------------------------------------------------------------------
URL="http://${HOST}:${PORT}"
# Connect on startup so the page is usable the moment it opens. If the login has lapsed the
# gateway logs it and the UI still offers the Connect button.
export ROBOT_AUTOCONNECT=1
if [ "$SIMULATE" -eq 1 ]; then
  export ROBOT_SIMULATE=1
  export ECOVACS_ENV_FILE=/dev/null
  say "starting in SIMULATION mode (no robot, nothing moves)"
fi

# Refuse to start a second gateway on a busy port: two writers fight over one robot.
if ./.venv/bin/python - "$HOST" "$PORT" <<'PORTCHECK'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
with socket.socket() as s:
    s.settimeout(0.4)
    sys.exit(0 if s.connect_ex((host, port)) != 0 else 1)
PORTCHECK
then :; else
  die "something is already listening on ${HOST}:${PORT} — stop it or use --port"
fi

say "serving on ${URL}   (Ctrl-C to stop)"
echo
exec ./.venv/bin/python -m uvicorn server.main:app --host "$HOST" --port "$PORT"
