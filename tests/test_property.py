"""Property-based tests (DOCUMENTATION.md §15).

``hypothesis`` is a dev-venv-only dependency and must never reach the daemon's
runtime path, so these skip cleanly when it is absent -- the hand-written
randomized equivalents in test_ring.py and test_histogram.py still run.
"""

from __future__ import annotations

import pytest

hypothesis = pytest.importorskip("hypothesis")

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from mouse_trap.evdev import EV_REL, REL_X, decode, make_event  # noqa: E402
from mouse_trap.histogram import (MAGNITUDE_BUCKETS, gap_bucket,  # noqa: E402
                                  magnitude_bucket, magnitude_bucket_range)
from mouse_trap.ring import RingBuffer  # noqa: E402

CAPACITIES = st.sampled_from([1, 2, 4, 8, 16, 32])
BATCHES = st.lists(st.lists(st.integers(0, 10_000), max_size=12), max_size=12)


def record(value: int) -> bytes:
    return make_event(1_700_000_000, 0, EV_REL, REL_X, value)


def values(raw: bytes) -> list[int]:
    return list(decode(raw)[5::6])


@settings(max_examples=200, deadline=None)
@given(capacity=CAPACITIES, batches=BATCHES)
def test_ring_holds_the_newest_events_in_order(capacity, batches):
    """However appends are chunked, the ring is exactly the newest ``capacity``
    events of the concatenated stream, in order."""
    ring = RingBuffer(capacity)
    written: list[int] = []
    for batch in batches:
        ring.append(b"".join(record(v) for v in batch))
        written.extend(batch)
        expected = written[-capacity:]
        assert len(ring) == len(expected)
        assert values(ring.snapshot_all()) == expected


@settings(max_examples=200, deadline=None)
@given(capacity=CAPACITIES, batches=BATCHES, take=st.integers(-3, 40))
def test_snapshot_last_is_always_a_suffix(capacity, batches, take):
    ring = RingBuffer(capacity)
    for batch in batches:
        ring.append(b"".join(record(v) for v in batch))
    everything = ring.snapshot_all()
    part = ring.snapshot_last(take)
    assert everything.endswith(part)
    assert len(part) <= len(everything)


@given(value=st.integers(-2 ** 31, 2 ** 31 - 1))
def test_magnitude_bucket_is_within_range(value):
    index = magnitude_bucket(value)
    assert 0 <= index < MAGNITUDE_BUCKETS
    lo, hi = magnitude_bucket_range(index)
    magnitude = abs(value)
    assert magnitude >= lo
    if hi is not None:
        assert magnitude <= hi


@given(a=st.integers(0, 2 ** 30), b=st.integers(0, 2 ** 30))
def test_magnitude_bucket_is_monotonic(a, b):
    lo, hi = min(a, b), max(a, b)
    assert magnitude_bucket(lo) <= magnitude_bucket(hi)


@given(a=st.integers(-1000, 10 ** 7), b=st.integers(-1000, 10 ** 7))
def test_gap_bucket_is_monotonic(a, b):
    lo, hi = min(a, b), max(a, b)
    assert gap_bucket(lo) <= gap_bucket(hi)
