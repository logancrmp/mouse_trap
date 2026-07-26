"""evdev access: the EventSource seam, stride-6 decoding and SYN_DROPPED
resync (DOCUMENTATION.md §4).

Two rules govern this module:

* **Read-only, never EVIOCGRAB** (D1).  The device is opened O_RDONLY and
  nothing here can affect the pointer.
* **No per-event Python loop in the hot path** (DOCUMENTATION.md §12).
  Steady state uses ``array('i')`` slices, which run in C; full decoding
  happens only when a capture is produced.
"""

from __future__ import annotations

import ctypes
import errno
import os
from array import array
from dataclasses import dataclass

# struct input_event on x86-64: timeval(16) + type(2) + code(2) + value(4)
EVENT_SIZE = 24
INTS_PER_EVENT = 6

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
EV_MSC = 0x04

SYN_REPORT = 0
SYN_DROPPED = 3

REL_X = 0x00
REL_Y = 0x01

#: index 4 of each stride-6 record packs ``type | (code << 16)``
_SYN_REPORT_PACKED = EV_SYN | (SYN_REPORT << 16)
_SYN_DROPPED_PACKED = EV_SYN | (SYN_DROPPED << 16)
_REL_X_PACKED = EV_REL | (REL_X << 16)
_REL_Y_PACKED = EV_REL | (REL_Y << 16)


class DeviceGone(Exception):
    """The device vanished mid-read (ENODEV/EIO) -- reconnect, never exit."""


def unpack_type_code(packed: int) -> tuple[int, int]:
    """Split the stride-6 index-4 word into (type, code).

    The word is read as a signed int32, so a code with bit 15 set makes it
    negative; mask before shifting.
    """
    word = packed & 0xFFFFFFFF
    return word & 0xFFFF, (word >> 16) & 0xFFFF


def pack_type_code(type_: int, code: int) -> int:
    """Inverse of :func:`unpack_type_code`, as a signed int32."""
    word = (type_ & 0xFFFF) | ((code & 0xFFFF) << 16)
    return word - (1 << 32) if word >= (1 << 31) else word


def _as_signed32(word: int) -> int:
    word &= 0xFFFFFFFF
    return word - (1 << 32) if word >= (1 << 31) else word


def make_event(sec: int, usec: int, type_: int, code: int, value: int) -> bytes:
    """Build one raw ``struct input_event``.  Used by tests and by
    ``calibrate``; not on the hot path."""
    return array("i", [
        _as_signed32(sec),
        sec >> 32,
        _as_signed32(usec),
        usec >> 32,
        pack_type_code(type_, code),
        value,
    ]).tobytes()


def decode(data: bytes | bytearray | memoryview) -> array:
    """Wrap whole records as ``array('i')``.  A trailing partial record is
    ignored (the caller is expected to carry it over)."""
    whole = len(data) - (len(data) % EVENT_SIZE)
    arr = array("i")
    if whole:
        arr.frombytes(bytes(data[:whole]))
    return arr


def event_count(data) -> int:
    return len(data) // EVENT_SIZE


def event_seconds(arr: array, index: int) -> float:
    """CLOCK_REALTIME seconds of event ``index`` as a float."""
    base = index * INTS_PER_EVENT
    sec = (arr[base] & 0xFFFFFFFF) | (arr[base + 1] << 32)
    usec = (arr[base + 2] & 0xFFFFFFFF) | (arr[base + 3] << 32)
    return sec + usec / 1_000_000.0


def event_micros(arr: array, index: int) -> int:
    """CLOCK_REALTIME microseconds of event ``index`` as an int."""
    base = index * INTS_PER_EVENT
    sec = (arr[base] & 0xFFFFFFFF) | (arr[base + 1] << 32)
    usec = (arr[base + 2] & 0xFFFFFFFF) | (arr[base + 3] << 32)
    return sec * 1_000_000 + usec


def decode_events(arr: array) -> list[dict]:
    """Full per-event decode.  Capture-time only -- never in steady state."""
    out = []
    for i in range(len(arr) // INTS_PER_EVENT):
        base = i * INTS_PER_EVENT
        type_, code = unpack_type_code(arr[base + 4])
        out.append({
            "us": event_micros(arr, i),
            "type": type_,
            "code": code,
            "value": arr[base + 5],
        })
    return out


@dataclass
class ResyncResult:
    """Outcome of SYN_DROPPED handling for one drain."""
    kept: array
    dropped_events: int
    syn_dropped_count: int
    pending: bool
    gap_micros: list[int]


def resync(arr: array, pending: bool = False) -> ResyncResult:
    """Apply SYN_DROPPED policy (DOCUMENTATION.md §4).

    A SYN_DROPPED means the kernel overwrote events: discard everything up to
    and including the next SYN_REPORT.  ``pending`` carries an unterminated
    drop across drains -- if a drain ends mid-drop, the next drain keeps
    discarding until it finds a SYN_REPORT.
    """
    codes = arr[4::INTS_PER_EVENT]
    n = len(codes)
    kept = array("i")
    dropped = 0
    syn_dropped_count = 0
    gaps: list[int] = []
    keep_from = 0
    i = 0
    while i < n:
        word = codes[i]
        if word == _SYN_DROPPED_PACKED:
            syn_dropped_count += 1
            if not pending:
                # flush the good prefix before this drop
                kept.extend(arr[keep_from * INTS_PER_EVENT:i * INTS_PER_EVENT])
                gaps.append(event_micros(arr, i))
            pending = True
            dropped += 1
            i += 1
            continue
        if pending:
            dropped += 1
            if word == _SYN_REPORT_PACKED:
                pending = False
                keep_from = i + 1
            i += 1
            continue
        i += 1
    if not pending:
        kept.extend(arr[keep_from * INTS_PER_EVENT:n * INTS_PER_EVENT])
    return ResyncResult(kept, dropped, syn_dropped_count, pending, gaps)


@dataclass
class BatchSummary:
    """Cheap C-level summary of one drain (no Python per-event loop)."""
    events: int
    max_abs_value: int
    has_syn_dropped: bool


def summarize(arr: array) -> BatchSummary:
    """C-speed scan used to decide whether the slow path is worth entering."""
    n = len(arr) // INTS_PER_EVENT
    if n == 0:
        return BatchSummary(0, 0, False)
    values = arr[5::INTS_PER_EVENT]
    codes = arr[4::INTS_PER_EVENT]
    max_abs = max(max(values), -min(values))
    return BatchSummary(n, max_abs, _SYN_DROPPED_PACKED in codes)


@dataclass
class Report:
    """One SYN_REPORT-delimited packet's relative motion."""
    micros: int
    dx: int
    dy: int

    @property
    def displacement(self) -> int:
        """Integer approximation of sqrt(dx^2 + dy^2) (DOCUMENTATION.md §8)."""
        return isqrt_displacement(self.dx, self.dy)


def isqrt_displacement(dx: int, dy: int) -> int:
    from math import isqrt
    return isqrt(dx * dx + dy * dy)


def extract_reports(arr: array, dx: int = 0, dy: int = 0
                    ) -> tuple[list[Report], int, int]:
    """Group events into reports by SYN_REPORT.

    ``dx``/``dy`` seed the accumulator with an unterminated report carried
    over from the previous drain.  Returns ``(reports, trailing_dx,
    trailing_dy)``; the trailing values must be carried into the next call.
    """
    reports: list[Report] = []
    n = len(arr) // INTS_PER_EVENT
    for i in range(n):
        base = i * INTS_PER_EVENT
        word = arr[base + 4]
        if word == _REL_X_PACKED:
            dx += arr[base + 5]
        elif word == _REL_Y_PACKED:
            dy += arr[base + 5]
        elif word == _SYN_REPORT_PACKED:
            reports.append(Report(event_micros(arr, i), dx, dy))
            dx = dy = 0
    return reports, dx, dy


class AdaptiveWindow:
    """Adaptive batch window (DOCUMENTATION.md §4).

    Shrink fast (halve above 60% fill) to protect the margin, grow slowly
    (x1.25 below 20% fill) to avoid oscillation.  Between the two bands the
    window is left alone, which is what keeps it from ringing.
    """

    HIGH_FILL = 0.60
    LOW_FILL = 0.20

    def __init__(self, window_ms: float, min_ms: float, max_ms: float,
                 capacity: int, adaptive: bool = True):
        self.min_ms = float(min_ms)
        self.max_ms = float(max_ms)
        self.capacity = max(1, int(capacity))
        self.adaptive = adaptive
        self.window_ms = min(max(float(window_ms), self.min_ms), self.max_ms)
        self.max_events_per_drain = 0

    def update(self, events_read: int) -> float:
        """Feed one drain's event count; returns the new window in ms."""
        if events_read > self.max_events_per_drain:
            self.max_events_per_drain = events_read
        if not self.adaptive:
            return self.window_ms
        fill = events_read / self.capacity
        if fill > self.HIGH_FILL:
            self.window_ms = max(self.min_ms, self.window_ms / 2)
        elif fill < self.LOW_FILL:
            self.window_ms = min(self.max_ms, self.window_ms * 1.25)
        return self.window_ms

    @property
    def fill_high_water(self) -> float:
        return self.max_events_per_drain / self.capacity


# --------------------------------------------------------------------------
# EventSource seam
# --------------------------------------------------------------------------

class EventSource:
    """Abstract evdev source.  Tests substitute :class:`FakeEventSource`."""

    def open(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def fileno(self) -> int:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self, size: int) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    @property
    def is_open(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class DeviceEventSource(EventSource):
    """The real thing: O_RDONLY|O_NONBLOCK on an evdev node.  Never grabs."""

    def __init__(self, path: str, opener=os.open, reader=os.read, closer=os.close):
        self.path = path
        self._fd: int | None = None
        self._open = opener
        self._read = reader
        self._close = closer

    @property
    def is_open(self) -> bool:
        return self._fd is not None

    def open(self) -> None:
        if self._fd is not None:
            return
        try:
            self._fd = self._open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            raise DeviceGone(f"{self.path}: {exc}") from exc

    def close(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            self._close(fd)
        except OSError:
            pass

    def fileno(self) -> int:
        if self._fd is None:
            raise DeviceGone(f"{self.path}: not open")
        return self._fd

    def read(self, size: int) -> bytes:
        if self._fd is None:
            raise DeviceGone(f"{self.path}: not open")
        try:
            return self._read(self._fd, size)
        except BlockingIOError:
            # EAGAIN/EWOULDBLOCK: nothing more to read right now.  Python
            # raises these as BlockingIOError, so no errno check is needed.
            return b""
        except OSError as exc:
            if exc.errno in (errno.ENODEV, errno.EIO, errno.EBADF):
                raise DeviceGone(f"{self.path}: {exc}") from exc
            raise


class FakeEventSource(EventSource):
    """Scriptable source for tests.

    ``chunks`` is a list of byte strings (or exceptions to raise).  ``b""``
    models "nothing more right now"; a :class:`DeviceGone` instance models a
    mid-read disconnect.
    """

    def __init__(self, chunks=None, present: bool = True, fd: int = 999):
        self.chunks = list(chunks or [])
        self.present = present
        self._fd = fd
        self._is_open = False
        self.open_calls = 0
        self.close_calls = 0

    @property
    def is_open(self) -> bool:
        return self._is_open

    def open(self) -> None:
        self.open_calls += 1
        if not self.present:
            raise DeviceGone("fake device absent")
        self._is_open = True

    def close(self) -> None:
        if self._is_open:
            self.close_calls += 1
        self._is_open = False

    def fileno(self) -> int:
        if not self._is_open:
            raise DeviceGone("fake device not open")
        return self._fd

    def read(self, size: int) -> bytes:
        if not self._is_open:
            raise DeviceGone("fake device not open")
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk


def drain(source: EventSource, buffer_size: int = 1 << 16,
          max_bytes: int = 1 << 22) -> bytes:
    """Read until the source would block.

    Returns concatenated whole-record bytes.  evdev only ever writes whole
    records, but a bounded read can still split one, so a trailing partial is
    stitched onto the next read inside this call.  ``max_bytes`` bounds the
    loop so a pathologically fast source cannot hold the loop hostage.
    """
    parts = []
    remainder = b""
    total = 0
    while total < max_bytes:
        data = source.read(buffer_size)
        if not data:
            break
        total += len(data)
        if remainder:
            data = remainder + data
            remainder = b""
        extra = len(data) % EVENT_SIZE
        if extra:
            remainder = data[len(data) - extra:]
            data = data[:len(data) - extra]
        if data:
            parts.append(data)
    return b"".join(parts)


# --------------------------------------------------------------------------
# Kernel buffer calibration (PLACEHOLDER P1)
#
# The obvious measurement -- stall, read, count the events delivered before
# the first SYN_DROPPED -- CANNOT WORK, and this is worth recording so nobody
# tries it again.  On overrun the kernel's __pass_event() discards the whole
# queued backlog, keeping only SYN_DROPPED plus the newest event:
#
#     client->tail = (client->head - 2) & (client->bufsize - 1);
#     client->buffer[client->tail] = (struct input_event){ .type = EV_SYN,
#                                                          .code = SYN_DROPPED };
#
# So SYN_DROPPED is always the *first* event a client reads back after an
# overrun, and the events that were in the buffer at the moment it filled --
# exactly the ones we wanted to count -- are gone.  Confirmed empirically on
# the target machine: the naive method reported "0 events before the first
# drop" with only 41 events left in a buffer derived to hold 128.
#
# What does work is bracketing.  Drain to empty, stall for a known time while
# the mouse moves, and read.  A clean read of N events proves the buffer holds
# at least N.  Take the largest such N, confirm with at least one trial that
# did overrun, and the capacity is the next power of two -- because
# evdev_compute_buffer_size() rounds up to one (DOCUMENTATION.md §4).
# --------------------------------------------------------------------------

#: Probe durations in seconds.  At 1000 Hz a mouse in motion emits ~3 events
#: per ms (REL_X, REL_Y, SYN_REPORT), so 128 events accumulate in ~43 ms;
#: this schedule brackets that from well below to well above.
CALIBRATION_STALLS = (
    0.010, 0.015, 0.020, 0.025, 0.030, 0.035, 0.040, 0.045, 0.050,
    0.060, 0.075, 0.090, 0.110, 0.140, 0.180, 0.240, 0.300,
)

#: Events per report for a plain relative mouse: REL_X + REL_Y + SYN_REPORT.
EVENTS_PER_REPORT = 3


def calibration_schedule(max_stall: float = 0.300, rounds: int = 3) -> list[float]:
    """Probe durations, shortest first, repeated so a moment of stillness in
    one round does not spoil the measurement."""
    stalls = [s for s in CALIBRATION_STALLS if s <= max_stall]
    if not stalls:
        stalls = [max_stall]
    return stalls * max(1, int(rounds))


def round_up_pow2(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def analyze_calibration(trials, configured: int) -> dict:
    """Turn probe results into a capacity estimate.

    ``trials`` is a sequence of dicts with ``stall``, ``events`` and
    ``dropped``.  Returns a verdict plus everything needed to explain it; it
    never invents a number it cannot justify.
    """
    clean = [t for t in trials if not t["dropped"]]
    drops = [t for t in trials if t["dropped"]]
    total_events = sum(t["events"] for t in trials)
    best = max(clean, key=lambda t: t["events"]) if clean else None
    max_clean = best["events"] if best else 0

    result = {
        "trials": list(trials),
        "clean_trials": len(clean),
        "dropped_trials": len(drops),
        "total_events": total_events,
        "max_clean_events": max_clean,
        "configured": configured,
        "estimate": None,
        "reports_per_second": None,
    }

    if best and best["stall"] > 0 and best["events"] > 0:
        rate = best["events"] / EVENTS_PER_REPORT / best["stall"]
        result["reports_per_second"] = round(rate)

    if total_events == 0:
        result.update(
            status="no_events",
            message=("No events arrived at all. The mouse was not moving, or "
                     "the device is not the one being read."))
        return result

    if not drops:
        result.update(
            status="no_overrun",
            message=(f"No overrun in any trial: the buffer holds at least "
                     f"{max_clean} events. Swipe harder and continuously, or "
                     f"raise --max-stall, then run this again."))
        return result

    if not clean:
        result.update(
            status="always_overran",
            message=("Every trial overran, even the shortest, so there is no "
                     "lower bracket. Re-run with a smaller --max-stall."))
        return result

    estimate = round_up_pow2(max_clean)
    shortest_drop = min(t["stall"] for t in drops)
    result.update(
        status="ok",
        estimate=estimate,
        shortest_dropping_stall=shortest_drop,
        message=(f"The buffer held {max_clean} events without overrunning and "
                 f"overran by a {shortest_drop * 1000:.0f} ms stall, so its "
                 f"capacity is {estimate} events."))
    return result


# --------------------------------------------------------------------------
# mlockall (DOCUMENTATION.md §4) -- best effort, never fatal
# --------------------------------------------------------------------------

MCL_CURRENT = 1
MCL_FUTURE = 2


def try_mlockall(libc_loader=None) -> tuple[bool, str]:
    """Pin the ring buffer against swap.  Failure is a warning, never fatal."""
    try:
        if libc_loader is None:  # pragma: no cover - thin syscall wrapper
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
        else:
            libc = libc_loader()
        rc = libc.mlockall(MCL_CURRENT | MCL_FUTURE)
        if rc != 0:
            return False, f"mlockall failed: errno {ctypes.get_errno()}"
        return True, "mlockall ok"
    except Exception as exc:  # noqa: BLE001 - never fatal
        return False, f"mlockall unavailable: {exc}"
