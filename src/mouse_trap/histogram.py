"""Learn-mode histograms and percentile estimation (DOCUMENTATION.md §8, §4).

Fixed-size integer histograms only: bounded memory, mergeable across restarts,
and the shape of the distribution is itself the diagnostic (D8).  A bimodal
|delta| distribution with an isolated far-out cluster *is* the jump signature.
"""

from __future__ import annotations

import bisect
import json
import os
import tempfile

#: Statistics are aggregate motion counts -- no keys, no content -- and
#: `mouse_trap report` reads them unprivileged, so they are world-readable,
#: matching the captures written beside them.
FILE_MODE = 0o644

#: log-ish magnitude buckets: 0, 1, 2, 4, ... 32768, overflow
MAGNITUDE_BUCKETS = 18
MAGNITUDE_LABELS = ["0"] + [str(1 << i) for i in range(16)] + [">=65536"]

#: inter-report gap buckets in microseconds (DOCUMENTATION.md §8)
GAP_EDGES = [0, 125, 250, 500, 1000, 2000, 4000, 8000, 16000, 32000, 64000]
GAP_LABELS = [
    "0-124", "125-249", "250-499", "500-999", "1000-1999", "2000-3999",
    "4000-7999", "8000-15999", "16000-31999", "32000-63999", ">=64000",
]
GAP_BUCKETS = len(GAP_EDGES)


def magnitude_bucket(value: int) -> int:
    """Bucket index for a magnitude.  Negatives use their absolute value.

    0 -> 0, 1 -> 1, 2..3 -> 2, 4..7 -> 3, ... 32768..65535 -> 16,
    >=65536 -> 17 (overflow).
    """
    v = -value if value < 0 else value
    if v == 0:
        return 0
    return min(v.bit_length(), MAGNITUDE_BUCKETS - 1)


def magnitude_bucket_range(index: int) -> tuple[int, int | None]:
    """Inclusive (lo, hi) covered by a magnitude bucket; hi None = unbounded."""
    if index <= 0:
        return 0, 0
    if index >= MAGNITUDE_BUCKETS - 1:
        return 1 << (MAGNITUDE_BUCKETS - 2), None
    lo = 1 << (index - 1)
    return lo, (1 << index) - 1


def gap_bucket(micros: int) -> int:
    """Bucket index for an inter-report gap in microseconds."""
    if micros < 0:
        micros = 0
    return bisect.bisect_right(GAP_EDGES, micros) - 1


class Histogram:
    """All learn-mode accumulators, plus the counters coverage depends on."""

    FIELDS_MAG = ("dx", "dy", "displacement", "events_per_drain", "wake_to_drain_us")
    VERSION = 2

    def __init__(self):
        self.dx = [0] * MAGNITUDE_BUCKETS
        self.dy = [0] * MAGNITUDE_BUCKETS
        self.displacement = [0] * MAGNITUDE_BUCKETS
        self.events_per_drain = [0] * MAGNITUDE_BUCKETS
        self.wake_to_drain_us = [0] * MAGNITUDE_BUCKETS
        self.gap_us = [0] * GAP_BUCKETS
        self.reports = 0
        self.drains = 0
        self.max_abs_dx = 0
        self.max_abs_dy = 0
        self.max_displacement = 0
        self.max_events_per_drain = 0
        self.max_wake_to_drain_us = 0
        self.max_gap_us = 0
        self.syn_dropped = 0
        self.started_realtime: float | None = None
        self.updated_realtime: float | None = None

    # -- accumulation -------------------------------------------------------

    def add_report(self, dx: int, dy: int, gap_us: int | None = None) -> None:
        self.reports += 1
        self.dx[magnitude_bucket(dx)] += 1
        self.dy[magnitude_bucket(dy)] += 1
        disp = _isqrt(dx * dx + dy * dy)
        self.displacement[magnitude_bucket(disp)] += 1
        self.max_abs_dx = max(self.max_abs_dx, abs(dx))
        self.max_abs_dy = max(self.max_abs_dy, abs(dy))
        self.max_displacement = max(self.max_displacement, disp)
        if gap_us is not None:
            self.gap_us[gap_bucket(gap_us)] += 1
            self.max_gap_us = max(self.max_gap_us, gap_us)

    def add_reports(self, reports, last_micros: int | None = None) -> int | None:
        """Batch form of :meth:`add_report` with locals bound.

        This is the one per-report loop in the hot path, so attribute lookups
        are hoisted out of it; the gap to the previous report is computed here
        rather than by a second pass.  Returns the new ``last_micros``.
        """
        if not reports:
            return last_micros
        dx_h, dy_h, disp_h, gap_h = self.dx, self.dy, self.displacement, self.gap_us
        gap_edges = GAP_EDGES
        bisect_right = bisect.bisect_right
        limit = MAGNITUDE_BUCKETS - 1
        max_dx, max_dy, max_disp, max_gap = (
            self.max_abs_dx, self.max_abs_dy, self.max_displacement, self.max_gap_us)
        from math import isqrt
        for report in reports:
            dx = report.dx
            dy = report.dy
            adx = -dx if dx < 0 else dx
            ady = -dy if dy < 0 else dy
            disp = isqrt(dx * dx + dy * dy)
            dx_h[min(adx.bit_length(), limit)] += 1
            dy_h[min(ady.bit_length(), limit)] += 1
            disp_h[min(disp.bit_length(), limit)] += 1
            if adx > max_dx:
                max_dx = adx
            if ady > max_dy:
                max_dy = ady
            if disp > max_disp:
                max_disp = disp
            micros = report.micros
            if last_micros is not None:
                gap = micros - last_micros
                if gap < 0:
                    gap = 0
                gap_h[bisect_right(gap_edges, gap) - 1] += 1
                if gap > max_gap:
                    max_gap = gap
            last_micros = micros
        self.reports += len(reports)
        self.max_abs_dx, self.max_abs_dy = max_dx, max_dy
        self.max_displacement, self.max_gap_us = max_disp, max_gap
        return last_micros

    def add_drain(self, events: int, wake_to_drain_us: int | None = None) -> None:
        """Record one drain.

        ``wake_to_drain_us`` is the delay from the kernel reporting the device
        readable to the drain completing -- the number that detects scheduling
        stalls.  It is None when a drain was not triggered by a poll wakeup, in
        which case there is no meaningful delay to record.
        """
        self.drains += 1
        self.events_per_drain[magnitude_bucket(events)] += 1
        self.max_events_per_drain = max(self.max_events_per_drain, events)
        if wake_to_drain_us is not None:
            self.wake_to_drain_us[magnitude_bucket(wake_to_drain_us)] += 1
            self.max_wake_to_drain_us = max(self.max_wake_to_drain_us,
                                            wake_to_drain_us)

    def note_syn_dropped(self, count: int = 1) -> None:
        self.syn_dropped += count

    # -- persistence --------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "version": self.VERSION,
            "dx": list(self.dx),
            "dy": list(self.dy),
            "displacement": list(self.displacement),
            "events_per_drain": list(self.events_per_drain),
            "wake_to_drain_us": list(self.wake_to_drain_us),
            "gap_us": list(self.gap_us),
            "reports": self.reports,
            "drains": self.drains,
            "max_abs_dx": self.max_abs_dx,
            "max_abs_dy": self.max_abs_dy,
            "max_displacement": self.max_displacement,
            "max_events_per_drain": self.max_events_per_drain,
            "max_wake_to_drain_us": self.max_wake_to_drain_us,
            "max_gap_us": self.max_gap_us,
            "syn_dropped": self.syn_dropped,
            "started_realtime": self.started_realtime,
            "updated_realtime": self.updated_realtime,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Histogram":
        """Tolerant loader: wrong lengths, wrong types and missing keys all
        degrade to zeros rather than losing the daemon's ability to start."""
        hist = cls()
        for name, size in (
            ("dx", MAGNITUDE_BUCKETS), ("dy", MAGNITUDE_BUCKETS),
            ("displacement", MAGNITUDE_BUCKETS),
            ("events_per_drain", MAGNITUDE_BUCKETS),
            ("wake_to_drain_us", MAGNITUDE_BUCKETS),
            ("gap_us", GAP_BUCKETS),
        ):
            setattr(hist, name, _coerce_counts(data.get(name), size))
        for name in ("reports", "drains", "max_abs_dx", "max_abs_dy",
                     "max_displacement", "max_events_per_drain",
                     "max_wake_to_drain_us", "max_gap_us", "syn_dropped"):
            setattr(hist, name, _coerce_int(data.get(name)))
        for name in ("started_realtime", "updated_realtime"):
            value = data.get(name)
            setattr(hist, name, float(value) if isinstance(value, (int, float)) else None)
        return hist

    def merge(self, other: "Histogram") -> "Histogram":
        """Add ``other`` into self (restart continuity, DOCUMENTATION.md §8)."""
        for name in self.FIELDS_MAG:
            mine = getattr(self, name)
            theirs = getattr(other, name)
            setattr(self, name, [a + b for a, b in zip(mine, theirs)])
        self.gap_us = [a + b for a, b in zip(self.gap_us, other.gap_us)]
        self.reports += other.reports
        self.drains += other.drains
        self.syn_dropped += other.syn_dropped
        self.max_abs_dx = max(self.max_abs_dx, other.max_abs_dx)
        self.max_abs_dy = max(self.max_abs_dy, other.max_abs_dy)
        self.max_displacement = max(self.max_displacement, other.max_displacement)
        self.max_events_per_drain = max(self.max_events_per_drain,
                                        other.max_events_per_drain)
        self.max_wake_to_drain_us = max(self.max_wake_to_drain_us,
                                        other.max_wake_to_drain_us)
        self.max_gap_us = max(self.max_gap_us, other.max_gap_us)
        starts = [t for t in (self.started_realtime, other.started_realtime)
                  if t is not None]
        self.started_realtime = min(starts) if starts else None
        updates = [t for t in (self.updated_realtime, other.updated_realtime)
                   if t is not None]
        self.updated_realtime = max(updates) if updates else None
        return self

    def save(self, path: str, now: float | None = None) -> None:
        """Atomic write: temp file in the same directory, fsync, rename."""
        if now is not None:
            self.updated_realtime = now
            if self.started_realtime is None:
                self.started_realtime = now
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".histogram-", suffix=".tmp")
        try:
            # mkstemp always creates 0600 whatever the umask, and os.replace
            # preserves it -- which would leave this file readable only by the
            # daemon's own user, while `report` runs unprivileged.
            os.fchmod(fd, FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.to_dict(), handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @classmethod
    def load(cls, path: str) -> "Histogram":
        """Load, or return an empty histogram if absent, corrupt or stale.

        A file written by an older version is discarded rather than merged:
        the accumulators have changed meaning between versions, and silently
        mixing two different measurements into one distribution would be worse
        than starting over.
        """
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict) or data.get("version") != cls.VERSION:
            return cls()
        return cls.from_dict(data)

    # -- analysis -----------------------------------------------------------

    def total(self, name: str) -> int:
        return sum(getattr(self, name))

    #: the exact maximum recorded alongside each bucketed distribution
    MAX_FIELDS = {
        "dx": "max_abs_dx",
        "dy": "max_abs_dy",
        "displacement": "max_displacement",
        "events_per_drain": "max_events_per_drain",
        "wake_to_drain_us": "max_wake_to_drain_us",
        "gap_us": "max_gap_us",
    }

    def percentile(self, name: str, pct: float) -> int | None:
        """Tightest upper bound on the given percentile.

        Buckets are coarse by design, so this is the top of the bucket the
        percentile falls in -- except that no observation can exceed the
        recorded maximum, which is exact. Taking the smaller of the two keeps
        the bound honest and stops a percentile from reading higher than the
        maximum beside it, which looks like a fault and is not.
        """
        counts = getattr(self, name)
        edges = GAP_EDGES if name == "gap_us" else None
        value = percentile_from_counts(counts, pct, edges)
        if value is None:
            return None
        ceiling = getattr(self, self.MAX_FIELDS[name], None)
        return min(value, ceiling) if ceiling is not None else value


def percentile_from_counts(counts, pct: float, gap_edges=None) -> int | None:
    """Percentile as the inclusive upper bound of the containing bucket."""
    total = sum(counts)
    if total == 0:
        return None
    pct = min(max(pct, 0.0), 100.0)
    target = total * pct / 100.0
    cumulative = 0
    for index, count in enumerate(counts):
        cumulative += count
        if cumulative >= target:
            if gap_edges is not None:
                if index >= len(gap_edges) - 1:
                    return gap_edges[-1]
                return gap_edges[index + 1] - 1
            lo, hi = magnitude_bucket_range(index)
            return hi if hi is not None else lo
    return None  # pragma: no cover - unreachable: cumulative reaches total


def recommend_thresholds(hist: Histogram, safety: float = 2.0) -> dict:
    """Derive watch-mode thresholds from observed data (D8, P3).

    p99.9 is the "normal hard flick" ceiling; the recommendation sits a safety
    factor above it, and is never below the observed maximum unless the
    maximum *is* the jump we are hunting.  Both numbers are reported so the
    user can judge.
    """
    p999_disp = hist.percentile("displacement", 99.9)
    p999_dx = hist.percentile("dx", 99.9)
    p999_dy = hist.percentile("dy", 99.9)
    if p999_disp is None:
        return {
            "sufficient_data": False,
            "reports": hist.reports,
            "reason": "no reports recorded yet",
        }
    single = int(max(p999_dx or 0, p999_dy or 0) * safety)
    window = int(p999_disp * safety)
    return {
        "sufficient_data": hist.reports >= 100_000,
        "reports": hist.reports,
        "p99_9_dx": p999_dx,
        "p99_9_dy": p999_dy,
        "p99_9_displacement": p999_disp,
        "max_abs_dx": hist.max_abs_dx,
        "max_abs_dy": hist.max_abs_dy,
        "max_displacement": hist.max_displacement,
        "safety_factor": safety,
        "single_report_delta": max(single, 1),
        "window_displacement": max(window, 1),
        "window_ms": 20,
    }


def _isqrt(value: int) -> int:
    from math import isqrt
    return isqrt(value)


def _coerce_counts(value, size: int) -> list[int]:
    if not isinstance(value, list):
        return [0] * size
    out = [0] * size
    for index in range(min(size, len(value))):
        item = value[index]
        out[index] = int(item) if isinstance(item, (int, float)) and item >= 0 else 0
    return out


def _coerce_int(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    return 0
