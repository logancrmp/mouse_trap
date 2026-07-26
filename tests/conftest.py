"""Shared test fixtures and synthetic evdev stream builders.

No test in this suite touches real hardware, real time, real privilege or a
real socket path outside a tmpdir (DOCUMENTATION.md §15).
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mouse_trap import config as config_module  # noqa: E402
from mouse_trap.clock import FakeClock  # noqa: E402
from mouse_trap.evdev import (EV_REL, EV_SYN, REL_X, REL_Y, SYN_DROPPED,  # noqa: E402
                              SYN_REPORT, make_event)

BASE_SEC = 1_700_000_000


def event(sec, usec, type_, code, value) -> bytes:
    return make_event(sec, usec, type_, code, value)


def motion(dx: int, dy: int, usec: int, sec: int = BASE_SEC) -> bytes:
    """One complete report: REL_X, REL_Y, SYN_REPORT."""
    return (event(sec, usec, EV_REL, REL_X, dx)
            + event(sec, usec, EV_REL, REL_Y, dy)
            + event(sec, usec, EV_SYN, SYN_REPORT, 0))


def motion_stream(deltas, start_usec: int = 0, step_usec: int = 1000,
                  sec: int = BASE_SEC) -> bytes:
    """A run of reports at a fixed cadence (default 1000 Hz)."""
    out = []
    usec = start_usec
    for dx, dy in deltas:
        out.append(motion(dx, dy, usec, sec))
        usec += step_usec
    return b"".join(out)


def syn_dropped(usec: int, sec: int = BASE_SEC) -> bytes:
    return event(sec, usec, EV_SYN, SYN_DROPPED, 0)


def syn_report(usec: int, sec: int = BASE_SEC) -> bytes:
    return event(sec, usec, EV_SYN, SYN_REPORT, 0)


def rel(code: int, value: int, usec: int, sec: int = BASE_SEC) -> bytes:
    return event(sec, usec, EV_REL, code, value)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def cfg(tmp_path):
    """Defaults, redirected entirely into a tmpdir."""
    return config_module.parse_string(f"""
[capture]
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096

[control]
socket_path = {tmp_path / 'control.sock'}
socket_group =

[device]
path = {tmp_path / 'fake-event-mouse'}
""", source_path=str(tmp_path / "mouse_trap.conf"))


@pytest.fixture
def watch_cfg(tmp_path):
    """Watch mode with live thresholds, for capture-path tests."""
    return config_module.parse_string(f"""
[capture]
mode = watch
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
post_capture_seconds = 0.0
pre_capture_seconds = 60

[threshold]
enabled = true
single_report_delta = 1000
window_ms = 20
window_displacement = 5000

[control]
socket_path = {tmp_path / 'control.sock'}
socket_group =

[device]
path = {tmp_path / 'fake-event-mouse'}
""", source_path=str(tmp_path / "mouse_trap.conf"))
