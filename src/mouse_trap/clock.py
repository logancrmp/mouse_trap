"""Injectable time source (DOCUMENTATION.md §15).

Every module that needs the time takes a Clock.  Nothing calls ``time.*``
directly, so debounce, rate limiting, scan intervals and the adaptive window
are all deterministic under test and no unit test ever really sleeps.
"""

from __future__ import annotations

import time


class Clock:
    """Real time.  ``monotonic`` for durations, ``realtime`` for correlation
    with ``journalctl`` (evdev timestamps are CLOCK_REALTIME -- DOCUMENTATION.md §4)."""

    def monotonic(self) -> float:
        return time.monotonic()

    def realtime(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class FakeClock(Clock):
    """Manually advanced clock for tests.

    ``sleep()`` advances instead of blocking, so batch windows and backoffs
    behave exactly as in production without wall-clock cost.
    """

    def __init__(self, monotonic: float = 1000.0, realtime: float = 1_700_000_000.0):
        self._mono = float(monotonic)
        self._real = float(realtime)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self._mono

    def realtime(self) -> float:
        return self._real

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if seconds > 0:
            self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self._mono += seconds
        self._real += seconds
