"""The injectable clock (DOCUMENTATION.md §15)."""

from __future__ import annotations

import time

from mouse_trap.clock import Clock, FakeClock


def test_real_clock_moves_forward():
    clock = Clock()
    first = clock.monotonic()
    clock.sleep(0.001)
    assert clock.monotonic() >= first
    assert abs(clock.realtime() - time.time()) < 1.0


def test_real_clock_ignores_non_positive_sleeps():
    clock = Clock()
    started = time.monotonic()
    clock.sleep(0)
    clock.sleep(-5)
    assert time.monotonic() - started < 0.5


def test_fake_clock_sleep_advances_instead_of_blocking():
    clock = FakeClock(monotonic=100.0, realtime=1000.0)
    clock.sleep(2.5)
    assert clock.monotonic() == 102.5
    assert clock.realtime() == 1002.5
    assert clock.sleeps == [2.5]


def test_fake_clock_zero_sleep_is_recorded_but_does_not_advance():
    clock = FakeClock(monotonic=10.0)
    clock.sleep(0)
    assert clock.monotonic() == 10.0
    assert clock.sleeps == [0]


def test_fake_clock_advance():
    clock = FakeClock(monotonic=1.0, realtime=2.0)
    clock.advance(3.0)
    assert (clock.monotonic(), clock.realtime()) == (4.0, 5.0)
