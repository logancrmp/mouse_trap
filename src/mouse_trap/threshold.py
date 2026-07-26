"""Watch-mode trigger evaluation (DOCUMENTATION.md §8 [threshold], D8).

Inert in learn mode and inert while ``enabled = false``: no threshold fires
until the learn-mode data has produced one (P3).  Two independent tests:

* **single report** -- one report's |dx|, |dy| or displacement exceeds a bound.
  This is the classic corrupt-report signature.
* **sliding window** -- summed displacement over ``window_ms`` exceeds a bound.
  Catches a jump smeared across a handful of consecutive reports.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .evdev import Report, isqrt_displacement


@dataclass
class Trigger:
    """Why a capture fired.  Recorded verbatim in the capture header."""
    kind: str                     # "single_report" | "window"
    micros: int                   # CLOCK_REALTIME us of the tripping report
    dx: int
    dy: int
    displacement: int
    limit: int
    window_reports: int = 0
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "micros": self.micros,
            "dx": self.dx,
            "dy": self.dy,
            "displacement": self.displacement,
            "limit": self.limit,
            "window_reports": self.window_reports,
            **({"details": self.details} if self.details else {}),
        }


class ThresholdEvaluator:
    """Feed reports in order; get a Trigger back the moment one trips."""

    def __init__(self, enabled: bool, single_report_delta: int,
                 window_ms: int, window_displacement: int):
        self.enabled = bool(enabled)
        self.single_report_delta = int(single_report_delta)
        self.window_us = int(window_ms) * 1000
        self.window_displacement = int(window_displacement)
        self._window: deque[tuple[int, int]] = deque()  # (micros, displacement)
        self._window_sum = 0
        self.last_report_micros: int | None = None

    @property
    def active(self) -> bool:
        """A disabled evaluator, or one with both limits at 0, never fires."""
        return self.enabled and (self.single_report_delta > 0
                                 or self.window_displacement > 0)

    def reset(self) -> None:
        self._window.clear()
        self._window_sum = 0

    def gap_micros(self, report: Report) -> int | None:
        """Inter-report gap -- the RF fingerprint (DOCUMENTATION.md §3).

        None for the first
        report seen (there is nothing to measure against)."""
        if self.last_report_micros is None:
            return None
        gap = report.micros - self.last_report_micros
        return gap if gap >= 0 else 0

    def observe(self, report: Report) -> Trigger | None:
        """Record one report; return a Trigger if it tripped a limit."""
        gap = self.gap_micros(report)
        self.last_report_micros = report.micros
        if not self.active:
            return None

        displacement = report.displacement

        if self.single_report_delta > 0:
            worst = max(abs(report.dx), abs(report.dy), displacement)
            if worst >= self.single_report_delta:
                self.reset()
                return Trigger(
                    kind="single_report", micros=report.micros,
                    dx=report.dx, dy=report.dy, displacement=displacement,
                    limit=self.single_report_delta,
                    details={"gap_us": gap} if gap is not None else {},
                )

        if self.window_displacement > 0:
            self._window.append((report.micros, displacement))
            self._window_sum += displacement
            cutoff = report.micros - self.window_us
            while self._window and self._window[0][0] < cutoff:
                _, old = self._window.popleft()
                self._window_sum -= old
            if self._window_sum >= self.window_displacement:
                count = len(self._window)
                total = self._window_sum
                self.reset()
                return Trigger(
                    kind="window", micros=report.micros,
                    dx=report.dx, dy=report.dy, displacement=total,
                    limit=self.window_displacement, window_reports=count,
                    details={"gap_us": gap} if gap is not None else {},
                )
        return None

    def observe_all(self, reports) -> Trigger | None:
        """Evaluate a batch, returning the first trigger.  Remaining reports
        are still observed so gap accounting stays continuous."""
        first: Trigger | None = None
        for report in reports:
            trigger = self.observe(report)
            if trigger is not None and first is None:
                first = trigger
        return first


def summarize_deltas(reports) -> dict:
    """Compact stats over a batch of reports, for capture context."""
    if not reports:
        return {"reports": 0}
    dxs = [r.dx for r in reports]
    dys = [r.dy for r in reports]
    disps = [isqrt_displacement(r.dx, r.dy) for r in reports]
    return {
        "reports": len(reports),
        "sum_dx": sum(dxs),
        "sum_dy": sum(dys),
        "max_abs_dx": max(max(dxs), -min(dxs)),
        "max_abs_dy": max(max(dys), -min(dys)),
        "max_displacement": max(disps),
        "first_us": reports[0].micros,
        "last_us": reports[-1].micros,
    }
