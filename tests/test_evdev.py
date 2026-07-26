"""evdev decoding, SYN_DROPPED resync, EventSource, adaptive window."""

from __future__ import annotations

import errno
import os

import pytest
from conftest import (BASE_SEC, motion, motion_stream, rel, syn_dropped,
                      syn_report)

from mouse_trap import evdev as ev


# -- decoding ---------------------------------------------------------------

def test_pack_unpack_roundtrip():
    for type_, code in ((0, 0), (2, 1), (4, 4), (1, 0xFFFF), (3, 0x8000)):
        packed = ev.pack_type_code(type_, code)
        assert ev.unpack_type_code(packed) == (type_, code)


def test_unpack_handles_high_bit_code():
    """A code with bit 15 set makes the packed word negative as int32."""
    packed = ev.pack_type_code(ev.EV_REL, 0xFFFF)
    assert packed < 0
    assert ev.unpack_type_code(packed) == (ev.EV_REL, 0xFFFF)


def test_make_event_layout_is_24_bytes():
    raw = ev.make_event(BASE_SEC, 123456, ev.EV_REL, ev.REL_X, -7)
    assert len(raw) == ev.EVENT_SIZE
    arr = ev.decode(raw)
    assert ev.event_micros(arr, 0) == BASE_SEC * 1_000_000 + 123456
    assert ev.event_seconds(arr, 0) == pytest.approx(BASE_SEC + 0.123456)
    assert arr[5] == -7


def test_decode_ignores_trailing_partial_record():
    raw = motion(1, 2, 0) + b"\x01\x02\x03"
    arr = ev.decode(raw)
    assert len(arr) // ev.INTS_PER_EVENT == 3
    assert ev.event_count(raw) == 3


def test_decode_empty():
    assert len(ev.decode(b"")) == 0
    assert len(ev.decode(b"\x00" * 10)) == 0


def test_decode_events_full_decode():
    raw = motion(5, -6, 42)
    events = ev.decode_events(ev.decode(raw))
    assert [e["type"] for e in events] == [ev.EV_REL, ev.EV_REL, ev.EV_SYN]
    assert [e["value"] for e in events] == [5, -6, 0]
    assert events[0]["us"] == BASE_SEC * 1_000_000 + 42


def test_summarize():
    raw = motion_stream([(3, -9000), (1, 1)])
    summary = ev.summarize(ev.decode(raw))
    assert summary.events == 6
    assert summary.max_abs_value == 9000
    assert summary.has_syn_dropped is False


def test_summarize_empty():
    summary = ev.summarize(ev.decode(b""))
    assert summary == ev.BatchSummary(0, 0, False)


def test_summarize_detects_syn_dropped():
    raw = motion(1, 1, 0) + syn_dropped(10)
    assert ev.summarize(ev.decode(raw)).has_syn_dropped is True


def test_isqrt_displacement():
    assert ev.isqrt_displacement(3, 4) == 5
    assert ev.isqrt_displacement(0, 0) == 0
    assert ev.isqrt_displacement(-3, -4) == 5


# -- report extraction ------------------------------------------------------

def test_extract_reports_groups_by_syn_report():
    raw = motion_stream([(1, 2), (-3, 4)])
    reports, dx, dy = ev.extract_reports(ev.decode(raw))
    assert [(r.dx, r.dy) for r in reports] == [(1, 2), (-3, 4)]
    assert (dx, dy) == (0, 0)
    assert reports[0].displacement == 2


def test_extract_reports_carries_unterminated_tail():
    raw = motion(1, 1, 0) + rel(ev.REL_X, 50, 1000) + rel(ev.REL_Y, 60, 1000)
    reports, dx, dy = ev.extract_reports(ev.decode(raw))
    assert len(reports) == 1
    assert (dx, dy) == (50, 60)
    # the carried remainder completes on the next drain
    reports2, dx2, dy2 = ev.extract_reports(
        ev.decode(syn_report(1000)), dx, dy)
    assert [(r.dx, r.dy) for r in reports2] == [(50, 60)]
    assert (dx2, dy2) == (0, 0)


def test_extract_reports_accumulates_multiple_axis_events():
    raw = (rel(ev.REL_X, 3, 0) + rel(ev.REL_X, 4, 0)
           + rel(ev.REL_Y, -1, 0) + syn_report(0))
    reports, _, _ = ev.extract_reports(ev.decode(raw))
    assert (reports[0].dx, reports[0].dy) == (7, -1)


def test_extract_reports_ignores_other_event_types():
    raw = (ev.make_event(BASE_SEC, 0, ev.EV_MSC, 4, 99)
           + rel(ev.REL_X, 2, 0) + syn_report(0))
    reports, _, _ = ev.extract_reports(ev.decode(raw))
    assert [(r.dx, r.dy) for r in reports] == [(2, 0)]


def test_extract_reports_empty():
    assert ev.extract_reports(ev.decode(b"")) == ([], 0, 0)


# -- SYN_DROPPED resync -----------------------------------------------------

def test_resync_without_drops_keeps_everything():
    arr = ev.decode(motion_stream([(1, 1), (2, 2)]))
    result = ev.resync(arr)
    assert len(result.kept) == len(arr)
    assert result.dropped_events == 0
    assert result.syn_dropped_count == 0
    assert result.pending is False
    assert result.gap_micros == []


def test_resync_discards_up_to_and_including_next_syn_report():
    raw = (motion(1, 1, 0)          # good report, kept
           + syn_dropped(100)       # drop marker
           + rel(ev.REL_X, 999, 110)  # garbage after the drop
           + syn_report(120)        # resync point (also discarded)
           + motion(2, 2, 130))     # good report, kept
    result = ev.resync(ev.decode(raw))
    reports, _, _ = ev.extract_reports(result.kept)
    assert [(r.dx, r.dy) for r in reports] == [(1, 1), (2, 2)]
    assert result.syn_dropped_count == 1
    assert result.dropped_events == 3
    assert result.pending is False
    assert result.gap_micros == [BASE_SEC * 1_000_000 + 100]


def test_resync_drop_at_very_start():
    raw = syn_dropped(0) + rel(ev.REL_X, 5, 1) + syn_report(2) + motion(1, 1, 3)
    result = ev.resync(ev.decode(raw))
    reports, _, _ = ev.extract_reports(result.kept)
    assert [(r.dx, r.dy) for r in reports] == [(1, 1)]


def test_resync_drop_at_end_sets_pending():
    raw = motion(1, 1, 0) + syn_dropped(100) + rel(ev.REL_X, 9, 110)
    result = ev.resync(ev.decode(raw))
    assert result.pending is True
    # the prefix before the drop is still valid and is emitted; everything
    # after it waits for a SYN_REPORT that this drain never delivered
    reports, _, _ = ev.extract_reports(result.kept)
    assert [(r.dx, r.dy) for r in reports] == [(1, 1)]
    assert result.syn_dropped_count == 1


def test_resync_pending_continues_into_next_drain():
    first = ev.resync(ev.decode(motion(1, 1, 0) + syn_dropped(10)))
    assert first.pending is True
    second = ev.resync(ev.decode(rel(ev.REL_X, 7, 20) + syn_report(21)
                                 + motion(3, 3, 22)), pending=True)
    assert second.pending is False
    assert second.syn_dropped_count == 0
    reports, _, _ = ev.extract_reports(second.kept)
    assert [(r.dx, r.dy) for r in reports] == [(3, 3)]


def test_resync_pending_with_no_resync_point_stays_pending():
    result = ev.resync(ev.decode(rel(ev.REL_X, 7, 20)), pending=True)
    assert result.pending is True
    assert len(result.kept) == 0
    assert result.dropped_events == 1


def test_resync_consecutive_drops():
    raw = (motion(1, 1, 0) + syn_dropped(10) + syn_dropped(11)
           + rel(ev.REL_X, 5, 12) + syn_report(13) + motion(4, 4, 14))
    result = ev.resync(ev.decode(raw))
    assert result.syn_dropped_count == 2
    assert len(result.gap_micros) == 1   # one coverage gap, not two
    reports, _, _ = ev.extract_reports(result.kept)
    assert [(r.dx, r.dy) for r in reports] == [(1, 1), (4, 4)]


def test_resync_empty_input():
    result = ev.resync(ev.decode(b""))
    assert len(result.kept) == 0 and result.pending is False


# -- adaptive window (§6.4) -------------------------------------------------

def make_window(**kwargs):
    params = dict(window_ms=10.0, min_ms=1.0, max_ms=20.0, capacity=128,
                  adaptive=True)
    params.update(kwargs)
    return ev.AdaptiveWindow(**params)


def test_window_shrinks_fast_above_60_percent():
    window = make_window()
    assert window.update(100) == 5.0     # 78% fill
    assert window.update(100) == 2.5


def test_window_grows_slowly_below_20_percent():
    window = make_window(window_ms=4.0)
    assert window.update(1) == 5.0
    assert window.update(1) == 6.25


def test_window_unchanged_in_the_middle_band():
    window = make_window()
    assert window.update(50) == 10.0     # 39% fill: neither branch
    assert window.update(76) == 10.0     # exactly 59.4%


def test_window_clamps_at_both_bounds():
    window = make_window(window_ms=1.5)
    for _ in range(10):
        window.update(128)
    assert window.window_ms == 1.0
    for _ in range(30):
        window.update(0)
    assert window.window_ms == 20.0


def test_window_constructor_clamps_initial_value():
    assert make_window(window_ms=100.0).window_ms == 20.0
    assert make_window(window_ms=0.01).window_ms == 1.0


def test_window_non_adaptive_never_moves_but_still_tracks_high_water():
    window = make_window(adaptive=False)
    assert window.update(128) == 10.0
    assert window.update(0) == 10.0
    assert window.max_events_per_drain == 128
    assert window.fill_high_water == 1.0


def test_window_capacity_floor():
    window = make_window(capacity=0)
    assert window.capacity == 1


def test_window_high_water_tracks_max():
    window = make_window()
    window.update(10)
    window.update(70)
    window.update(3)
    assert window.max_events_per_drain == 70
    assert window.fill_high_water == pytest.approx(70 / 128)


# -- EventSource ------------------------------------------------------------

def test_fake_source_lifecycle():
    source = ev.FakeEventSource([motion(1, 1, 0)])
    assert source.is_open is False
    with pytest.raises(ev.DeviceGone):
        source.fileno()
    with pytest.raises(ev.DeviceGone):
        source.read(10)
    source.open()
    assert source.is_open and source.fileno() == 999
    assert source.read(4096) == motion(1, 1, 0)
    assert source.read(4096) == b""
    source.close()
    assert source.close_calls == 1
    source.close()  # idempotent
    assert source.close_calls == 1


def test_fake_source_absent_device():
    source = ev.FakeEventSource(present=False)
    with pytest.raises(ev.DeviceGone):
        source.open()
    assert source.open_calls == 1


def test_fake_source_can_raise_mid_read():
    source = ev.FakeEventSource([motion(1, 1, 0), ev.DeviceGone("unplugged")])
    source.open()
    source.read(4096)
    with pytest.raises(ev.DeviceGone):
        source.read(4096)


def test_drain_reads_until_empty():
    source = ev.FakeEventSource([motion(1, 1, 0), motion(2, 2, 1000), b""])
    source.open()
    raw = ev.drain(source)
    reports, _, _ = ev.extract_reports(ev.decode(raw))
    assert [(r.dx, r.dy) for r in reports] == [(1, 1), (2, 2)]


def test_drain_stitches_a_split_record():
    whole = motion(7, 8, 0)
    source = ev.FakeEventSource([whole[:30], whole[30:]])
    source.open()
    raw = ev.drain(source)
    assert raw == whole


def test_drain_drops_an_unfinished_trailing_record():
    whole = motion(7, 8, 0)
    source = ev.FakeEventSource([whole[:40]])
    source.open()
    raw = ev.drain(source)
    assert len(raw) == ev.EVENT_SIZE      # one whole event, 16 bytes withheld


def test_drain_respects_max_bytes():
    chunk = motion(1, 1, 0)
    source = ev.FakeEventSource([chunk] * 100)
    source.open()
    raw = ev.drain(source, max_bytes=ev.EVENT_SIZE * 3)
    assert len(raw) <= ev.EVENT_SIZE * 3 + ev.EVENT_SIZE


def test_drain_empty_source():
    source = ev.FakeEventSource([])
    source.open()
    assert ev.drain(source) == b""


def test_device_source_open_read_close(tmp_path):
    path = tmp_path / "node"
    path.write_bytes(motion(3, 4, 0))
    source = ev.DeviceEventSource(str(path))
    source.open()
    source.open()  # idempotent
    assert source.is_open
    assert isinstance(source.fileno(), int)
    raw = ev.drain(source)
    assert len(raw) == 3 * ev.EVENT_SIZE
    source.close()
    assert not source.is_open
    source.close()


def test_device_source_missing_path_raises_device_gone(tmp_path):
    source = ev.DeviceEventSource(str(tmp_path / "nope"))
    with pytest.raises(ev.DeviceGone):
        source.open()
    with pytest.raises(ev.DeviceGone):
        source.fileno()
    with pytest.raises(ev.DeviceGone):
        source.read(10)


@pytest.mark.parametrize("code", [errno.ENODEV, errno.EIO, errno.EBADF])
def test_device_source_read_errors_become_device_gone(code):
    def reader(fd, size):
        raise OSError(code, os.strerror(code))
    source = ev.DeviceEventSource("/dev/null", opener=lambda *a: 7,
                                  reader=reader, closer=lambda fd: None)
    source.open()
    with pytest.raises(ev.DeviceGone):
        source.read(16)


def test_device_source_blocking_io_error_returns_empty():
    def reader(fd, size):
        raise BlockingIOError()
    source = ev.DeviceEventSource("/dev/null", opener=lambda *a: 7,
                                  reader=reader, closer=lambda fd: None)
    source.open()
    assert source.read(16) == b""


def test_device_source_other_oserror_propagates():
    def reader(fd, size):
        raise OSError(errno.EPERM, "nope")
    source = ev.DeviceEventSource("/dev/null", opener=lambda *a: 7,
                                  reader=reader, closer=lambda fd: None)
    source.open()
    with pytest.raises(OSError):
        source.read(16)


def test_device_source_close_error_is_swallowed():
    def closer(fd):
        raise OSError(errno.EBADF, "bad fd")
    source = ev.DeviceEventSource("/dev/null", opener=lambda *a: 7,
                                  reader=lambda *a: b"", closer=closer)
    source.open()
    source.close()
    assert not source.is_open


# -- mlockall ---------------------------------------------------------------

def test_mlockall_success():
    class Libc:
        def mlockall(self, flags):
            assert flags == ev.MCL_CURRENT | ev.MCL_FUTURE
            return 0
    ok, message = ev.try_mlockall(libc_loader=Libc)
    assert ok and "ok" in message


def test_mlockall_failure_is_reported_not_raised():
    class Libc:
        def mlockall(self, flags):
            return -1
    ok, message = ev.try_mlockall(libc_loader=Libc)
    assert not ok and "failed" in message


def test_mlockall_unavailable_is_reported_not_raised():
    def loader():
        raise OSError("no libc")
    ok, message = ev.try_mlockall(libc_loader=loader)
    assert not ok and "unavailable" in message


def test_device_source_eagain_is_reported_as_blocking_io_error():
    """Python raises EAGAIN as BlockingIOError, which read() treats as 'no
    more data right now' rather than an error."""
    def reader(fd, size):
        raise OSError(errno.EAGAIN, "again")
    source = ev.DeviceEventSource("/dev/null", opener=lambda *a: 7,
                                  reader=reader, closer=lambda fd: None)
    source.open()
    assert source.read(16) == b""


def test_drain_where_a_read_yields_only_a_partial_record():
    whole = motion(1, 2, 0)
    source = ev.FakeEventSource([whole[:10], whole[10:24], whole[24:]])
    source.open()
    assert ev.drain(source) == whole


# -- buffer calibration (P1) ------------------------------------------------
#
# The naive measurement -- events delivered before the first SYN_DROPPED --
# is structurally always zero, because the kernel discards the backlog on
# overrun.  These tests pin the bracketing method that replaces it.

def trial(stall, events, dropped):
    return {"stall": stall, "events": events, "dropped": dropped}


def test_calibration_schedule_is_ordered_and_repeated():
    schedule = ev.calibration_schedule(max_stall=0.030, rounds=2)
    assert schedule == [0.010, 0.015, 0.020, 0.025, 0.030] * 2
    assert schedule == sorted(schedule[:5]) + sorted(schedule[5:])


def test_calibration_schedule_below_the_shortest_probe():
    assert ev.calibration_schedule(max_stall=0.001, rounds=1) == [0.001]


def test_calibration_schedule_clamps_rounds():
    assert len(ev.calibration_schedule(0.010, rounds=0)) == 1


@pytest.mark.parametrize("value,expected", [
    (0, 1), (1, 1), (60, 64), (64, 64), (65, 128), (120, 128), (128, 128),
    (129, 256),
])
def test_round_up_pow2(value, expected):
    assert ev.round_up_pow2(value) == expected


def test_analyze_calibration_brackets_the_capacity():
    result = ev.analyze_calibration(
        [trial(0.02, 60, False), trial(0.04, 120, False),
         trial(0.06, 9, True), trial(0.08, 9, True)], configured=128)
    assert result["status"] == "ok"
    assert result["max_clean_events"] == 120
    assert result["estimate"] == 128
    assert result["shortest_dropping_stall"] == 0.06
    assert "capacity is 128 events" in result["message"]


def test_analyze_calibration_estimates_a_small_buffer():
    result = ev.analyze_calibration(
        [trial(0.02, 60, False), trial(0.04, 9, True)], configured=128)
    assert result["estimate"] == 64


def test_analyze_calibration_measures_the_report_rate():
    """Three events per report at 1000 Hz -> 3000 events/s (resolves P5)."""
    result = ev.analyze_calibration(
        [trial(0.040, 120, False), trial(0.060, 9, True)], configured=128)
    assert result["reports_per_second"] == 1000


def test_analyze_calibration_rate_uses_the_largest_clean_trial():
    result = ev.analyze_calibration(
        [trial(0.010, 3, False), trial(0.040, 120, False),
         trial(0.060, 9, True)], configured=128)
    assert result["reports_per_second"] == 1000


def test_analyze_calibration_without_an_overrun_refuses_to_estimate():
    result = ev.analyze_calibration(
        [trial(0.02, 60, False), trial(0.04, 90, False)], configured=128)
    assert result["status"] == "no_overrun"
    assert result["estimate"] is None
    assert "at least 90 events" in result["message"]


def test_analyze_calibration_when_everything_overran():
    result = ev.analyze_calibration(
        [trial(0.02, 9, True), trial(0.04, 9, True)], configured=128)
    assert result["status"] == "always_overran"
    assert result["estimate"] is None
    assert "no lower bracket" in result["message"]


def test_analyze_calibration_with_no_events_at_all():
    result = ev.analyze_calibration(
        [trial(0.02, 0, False), trial(0.04, 0, False)], configured=128)
    assert result["status"] == "no_events"
    assert result["estimate"] is None
    assert result["reports_per_second"] is None


def test_analyze_calibration_ignores_a_zero_length_stall():
    result = ev.analyze_calibration(
        [trial(0.0, 5, False), trial(0.04, 9, True)], configured=128)
    assert result["reports_per_second"] is None
    assert result["estimate"] == 8


def test_analyze_calibration_with_no_trials():
    result = ev.analyze_calibration([], configured=128)
    assert result["status"] == "no_events"
    assert result["total_events"] == 0
