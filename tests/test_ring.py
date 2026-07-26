"""Ring buffer: append, wrap, snapshots, capacity edges (DOCUMENTATION.md §15)."""

from __future__ import annotations

import random

import pytest
from conftest import BASE_SEC, motion, motion_stream

from mouse_trap.evdev import EVENT_SIZE, decode, event_micros
from mouse_trap.ring import RingBuffer


def one(value: int, usec: int = 0) -> bytes:
    """A single-event record whose value identifies it."""
    from mouse_trap.evdev import EV_REL, REL_X, make_event
    return make_event(BASE_SEC, usec, EV_REL, REL_X, value)


def values(raw: bytes) -> list[int]:
    arr = decode(raw)
    return list(arr[5::6])


@pytest.mark.parametrize("bad", [0, 3, 6, 100, -8])
def test_capacity_must_be_power_of_two(bad):
    with pytest.raises(ValueError):
        RingBuffer(bad)


def test_empty_ring():
    ring = RingBuffer(8)
    assert len(ring) == 0
    assert ring.snapshot_all() == b""
    assert ring.snapshot_last(5) == b""
    assert ring.snapshot_last(0) == b""
    assert ring.snapshot_since(0) == b""
    assert ring.nbytes == 8 * EVENT_SIZE


def test_append_returns_event_count_and_ignores_partial():
    ring = RingBuffer(8)
    assert ring.append(one(1) + one(2)) == 2
    assert ring.append(b"\x00" * 5) == 0          # partial record alone
    assert ring.append(one(3) + b"\x00" * 7) == 1  # trailing partial ignored
    assert values(ring.snapshot_all()) == [1, 2, 3]
    assert ring.total_appended == 3


def test_append_empty():
    ring = RingBuffer(4)
    assert ring.append(b"") == 0
    assert len(ring) == 0


def test_exactly_full():
    ring = RingBuffer(4)
    ring.append(b"".join(one(i) for i in range(4)))
    assert len(ring) == 4
    assert values(ring.snapshot_all()) == [0, 1, 2, 3]


def test_wrap_overwrites_oldest():
    ring = RingBuffer(4)
    ring.append(b"".join(one(i) for i in range(6)))
    assert len(ring) == 4
    assert values(ring.snapshot_all()) == [2, 3, 4, 5]


def test_append_larger_than_capacity_keeps_newest():
    ring = RingBuffer(4)
    ring.append(b"".join(one(i) for i in range(100)))
    assert len(ring) == 4
    assert values(ring.snapshot_all()) == [96, 97, 98, 99]
    assert ring.total_appended == 100


def test_append_exactly_capacity_after_partial_fill():
    ring = RingBuffer(4)
    ring.append(one(0) + one(1))
    ring.append(b"".join(one(i) for i in range(2, 6)))
    assert values(ring.snapshot_all()) == [2, 3, 4, 5]


def test_snapshot_last_subset_without_wrap():
    ring = RingBuffer(8)
    ring.append(b"".join(one(i) for i in range(5)))
    assert values(ring.snapshot_last(2)) == [3, 4]
    assert values(ring.snapshot_last(99)) == [0, 1, 2, 3, 4]
    assert values(ring.snapshot_last(-1)) == []


def test_snapshot_across_wrap_boundary():
    ring = RingBuffer(8)
    ring.append(b"".join(one(i) for i in range(6)))   # write index at 6
    ring.append(b"".join(one(i) for i in range(6, 12)))  # wraps
    assert values(ring.snapshot_all()) == [4, 5, 6, 7, 8, 9, 10, 11]
    assert values(ring.snapshot_last(3)) == [9, 10, 11]


def test_clear():
    ring = RingBuffer(4)
    ring.append(one(1))
    ring.clear()
    assert len(ring) == 0
    ring.append(one(2))
    assert values(ring.snapshot_all()) == [2]


def test_snapshot_since_filters_by_timestamp():
    ring = RingBuffer(64)
    ring.append(motion_stream([(1, 1)] * 10, start_usec=0, step_usec=100_000))
    # reports at t+0.0s .. t+0.9s, three events each
    cutoff = BASE_SEC + 0.55
    raw = ring.snapshot_since(cutoff)
    arr = decode(raw)
    assert len(arr) // 6 == 12  # reports 6..9 inclusive
    assert event_micros(arr, 0) >= int(cutoff * 1_000_000)


def test_snapshot_since_everything_and_nothing():
    ring = RingBuffer(64)
    ring.append(motion_stream([(1, 1)] * 4, step_usec=1000))
    assert len(decode(ring.snapshot_since(0))) // 6 == 12
    assert ring.snapshot_since(BASE_SEC + 10) == b""


def test_snapshot_since_across_wrap():
    ring = RingBuffer(8)
    ring.append(motion_stream([(1, 1)] * 5, step_usec=100_000))  # 15 events
    assert len(ring) == 8
    raw = ring.snapshot_since(BASE_SEC + 0.35)
    arr = decode(raw)
    assert len(arr) // 6 == 3  # only the 0.4 s report survives the cutoff


def test_snapshot_since_handles_wide_seconds():
    """Post-2038 / high-word seconds take the slow path but stay correct."""
    from mouse_trap.evdev import EV_REL, REL_X, make_event
    ring = RingBuffer(4)
    big = 1 << 33
    ring.append(make_event(big, 0, EV_REL, REL_X, 1)
                + make_event(big + 10, 0, EV_REL, REL_X, 2))
    raw = ring.snapshot_since(big + 5)
    assert values(raw) == [2]


def test_randomized_append_snapshot_never_loses_order():
    """Property: whatever the append pattern, the ring holds the newest N in
    order and never exceeds capacity (DOCUMENTATION.md §15, fixed seed)."""
    rng = random.Random(20260725)
    for _ in range(200):
        capacity = 1 << rng.randint(1, 6)
        ring = RingBuffer(capacity)
        expected: list[int] = []
        counter = 0
        for _ in range(rng.randint(1, 20)):
            count = rng.randint(0, 10)
            chunk = []
            for _ in range(count):
                chunk.append(one(counter))
                expected.append(counter)
                counter += 1
            ring.append(b"".join(chunk))
            expected = expected[-capacity:]
            assert len(ring) == len(expected)
            assert values(ring.snapshot_all()) == expected
            take = rng.randint(0, capacity)
            assert values(ring.snapshot_last(take)) == expected[len(expected) - min(take, len(expected)):] \
                if take else values(ring.snapshot_last(take)) == []


def test_snapshot_since_is_a_suffix_of_snapshot_all():
    ring = RingBuffer(1024)
    ring.append(motion_stream([(2, 3)] * 100, step_usec=1000))
    everything = ring.snapshot_all()
    for cutoff_us in (0, 25_000, 99_000, 200_000):
        part = ring.snapshot_since(BASE_SEC + cutoff_us / 1e6)
        assert everything.endswith(part)


def test_ring_of_one():
    ring = RingBuffer(1)
    ring.append(one(1) + one(2))
    assert values(ring.snapshot_all()) == [2]


def test_capacity_bytes_are_preallocated_once():
    ring = RingBuffer(16)
    before = ring.nbytes
    ring.append(motion(1, 1, 0))
    assert ring.nbytes == before
