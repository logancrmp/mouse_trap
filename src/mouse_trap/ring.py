"""Fixed-capacity event ring buffer (DOCUMENTATION.md §4, D7).

Sized by *event count*, not wall-clock, so the stated retention window is a
floor rather than a target.  Capacity is a power of two so the write index
wraps with a mask.  The backing store is preallocated once: there is zero
allocation on the append path.
"""

from __future__ import annotations

import bisect
from array import array

from .evdev import EVENT_SIZE, INTS_PER_EVENT


class RingBuffer:
    """Raw evdev bytes in, ordered raw evdev bytes out.

    Events are stored verbatim -- decoding happens only when a capture is
    produced (DOCUMENTATION.md §4).
    """

    def __init__(self, capacity_events: int):
        if capacity_events <= 0 or capacity_events & (capacity_events - 1):
            raise ValueError("capacity_events must be a positive power of two")
        self.capacity = capacity_events
        self._mask = capacity_events - 1
        self._buf = bytearray(capacity_events * EVENT_SIZE)
        self._view = memoryview(self._buf)
        self._write = 0      # next event slot to write
        self._count = 0      # events currently held (<= capacity)
        self.total_appended = 0

    def __len__(self) -> int:
        return self._count

    @property
    def nbytes(self) -> int:
        return len(self._buf)

    def clear(self) -> None:
        self._write = 0
        self._count = 0

    def append(self, data: bytes | bytearray | memoryview) -> int:
        """Append whole records.  Returns the number of events stored.

        A trailing partial record is ignored.  Data longer than the ring keeps
        only its newest ``capacity`` events.
        """
        n = len(data) // EVENT_SIZE
        if n == 0:
            return 0
        self.total_appended += n
        if n > self.capacity:
            skip = n - self.capacity
            data = memoryview(data)[skip * EVENT_SIZE: n * EVENT_SIZE]
            n = self.capacity
        src = memoryview(data)[: n * EVENT_SIZE]
        start = self._write
        first = min(n, self.capacity - start)
        self._view[start * EVENT_SIZE:(start + first) * EVENT_SIZE] = src[: first * EVENT_SIZE]
        if first < n:
            rest = n - first
            self._view[0: rest * EVENT_SIZE] = src[first * EVENT_SIZE:]
        self._write = (start + n) & self._mask
        self._count = min(self.capacity, self._count + n)
        return n

    def snapshot_last(self, n_events: int) -> bytes:
        """Newest ``n_events`` in chronological order (fewer if not held)."""
        n = min(max(0, int(n_events)), self._count)
        if n == 0:
            return b""
        start = (self._write - n) & self._mask
        end = start + n
        if end <= self.capacity:
            return bytes(self._view[start * EVENT_SIZE:end * EVENT_SIZE])
        head = self.capacity - start
        return (bytes(self._view[start * EVENT_SIZE:self.capacity * EVENT_SIZE])
                + bytes(self._view[0:(n - head) * EVENT_SIZE]))

    def snapshot_all(self) -> bytes:
        return self.snapshot_last(self._count)

    def snapshot_since(self, realtime_seconds: float) -> bytes:
        """All held events whose CLOCK_REALTIME stamp is >= the cutoff.

        Event timestamps are non-decreasing, so this is a bisect over the
        second/microsecond slices rather than a per-event walk.
        """
        raw = self.snapshot_all()
        if not raw:
            return b""
        arr = array("i")
        arr.frombytes(raw)
        n = len(arr) // INTS_PER_EVENT

        cutoff_us = int(realtime_seconds * 1_000_000)
        secs_lo = arr[0::INTS_PER_EVENT]
        secs_hi = arr[1::INTS_PER_EVENT]
        usecs = arr[2::INTS_PER_EVENT]

        if max(secs_hi) == 0 and min(secs_hi) == 0 and min(secs_lo) >= 0:
            # fast path: 32-bit positive seconds (true until 2038)
            micros = _MicrosView(secs_lo, usecs)
            index = bisect.bisect_left(micros, cutoff_us)
        else:  # pragma: no cover - post-2038 / negative-stamp fallback
            index = 0
            while index < n:
                sec = (arr[index * INTS_PER_EVENT] & 0xFFFFFFFF) | (
                    arr[index * INTS_PER_EVENT + 1] << 32)
                usec = arr[index * INTS_PER_EVENT + 2] & 0xFFFFFFFF
                if sec * 1_000_000 + usec >= cutoff_us:
                    break
                index += 1
        if index >= n:
            return b""
        return raw[index * EVENT_SIZE:]


class _MicrosView:
    """Read-only sequence of per-event microseconds, for bisect.

    Materialising 1M ints would cost tens of MB at capture time; this computes
    each element on demand and bisect only touches O(log n) of them.
    """

    __slots__ = ("_secs", "_usecs")

    def __init__(self, secs: array, usecs: array):
        self._secs = secs
        self._usecs = usecs

    def __len__(self) -> int:
        return len(self._secs)

    def __getitem__(self, index: int) -> int:
        return self._secs[index] * 1_000_000 + self._usecs[index]
