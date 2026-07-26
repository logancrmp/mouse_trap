#!/usr/bin/env bash
#
# Unit tests with branch coverage.  No privilege, no hardware, no real sleeps.
# Integration tests are separate and privilege-gated (see the bottom).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

VENV=.venv
PY="$VENV/bin/python"
BRANCH_TARGET=90

if [[ ! -x "$PY" ]]; then
    echo "==> creating dev venv (pytest, coverage, hypothesis)"
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -q --upgrade pip
    "$VENV/bin/pip" install -q pytest coverage hypothesis
fi

export PYTHONPATH=src

echo "==> unit tests with branch coverage"
"$PY" -m coverage run -m pytest tests/ "$@"
"$PY" -m coverage report -m

echo
echo "==> checking the coverage floor (${BRANCH_TARGET}%)"
"$PY" -m coverage report --fail-under="$BRANCH_TARGET" >/dev/null && \
    echo "    OK: at or above ${BRANCH_TARGET}%"

echo
if [[ $EUID -eq 0 && -e /dev/uinput ]]; then
    echo "==> integration tests (uinput)"
    "$PY" -m pytest tests/integration -m integration -v
else
    echo "==> integration tests skipped (need root and /dev/uinput)"
    echo "    sudo PYTHONPATH=src $PY -m pytest tests/integration -m integration -v"
fi
