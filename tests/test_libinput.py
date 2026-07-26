"""Layer 2: parsing, subprocess management and history (DOCUMENTATION.md §6).

The parser is the fragile part -- `libinput debug-events` output has shifted
across releases -- so it is tested against every format variation known, and
`mouse_trap layer2` exists so the user can verify it against their own build
rather than trusting these samples.
"""

from __future__ import annotations

import pytest

from mouse_trap import libinput as li
from mouse_trap.clock import FakeClock

# Real-shaped samples across libinput releases.
MODERN = " event3   POINTER_MOTION   +1.234s\t  0.36/  0.00 ( +1.00/ +0.00)"
WITH_WORD = (" event3   POINTER_MOTION   +1.234s\t  0.36/  0.00 "
             "( +1.00/ +0.00 unaccelerated)")
NEGATIVE = " event3   POINTER_MOTION   +12.500s\t -28.40/-17.25 (-29.00/-18.00)"
NO_UNACCEL = " event3   POINTER_MOTION   +0.001s\t  1.06/  2.00"
WIDE = "  event12  POINTER_MOTION      +103.918s     123.45/ -67.80 ( +120.00/ -70.00)"


def test_parses_the_modern_format():
    event = li.parse_motion_line(MODERN)
    assert event.offset == 1.234
    assert (event.dx, event.dy) == (0.36, 0.0)
    assert (event.ux, event.uy) == (1.0, 0.0)


def test_parses_the_trailing_unaccelerated_word():
    assert li.parse_motion_line(WITH_WORD) == li.parse_motion_line(MODERN)


def test_parses_negative_deltas():
    event = li.parse_motion_line(NEGATIVE)
    assert (event.dx, event.dy) == (-28.40, -17.25)
    assert (event.ux, event.uy) == (-29.0, -18.0)
    assert event.displacement == pytest.approx(33.22, abs=0.01)


def test_parses_a_line_without_unaccelerated_values():
    event = li.parse_motion_line(NO_UNACCEL)
    assert (event.dx, event.dy) == (1.06, 2.0)
    assert event.ux is None and event.uy is None
    assert event.unaccel_displacement is None


def test_parses_wide_columns_and_large_offsets():
    event = li.parse_motion_line(WIDE)
    assert event.offset == 103.918
    assert (event.dx, event.dy) == (123.45, -67.80)


def test_unaccel_displacement():
    assert li.parse_motion_line(NEGATIVE).unaccel_displacement == pytest.approx(
        34.13, abs=0.01)


@pytest.mark.parametrize("line", [
    "",
    " event3   POINTER_MOTION_ABSOLUTE   +1.0s\t  0.36/  0.00",  # not relative
    " event3   POINTER_BUTTON   +1.0s\tBTN_LEFT (272) pressed",
    " event3   KEYBOARD_KEY   +1.0s\t*** (-1) pressed",
    "-event2   DEVICE_ADDED     Power Button   seat0 default group1  cap:k",
    "Failed to open /dev/input/event9 (Permission denied)",
    "garbage",
])
def test_non_motion_lines_are_ignored(line):
    assert li.parse_motion_line(line) is None


def test_absolute_motion_is_not_mistaken_for_relative():
    """POINTER_MOTION_ABSOLUTE shares a prefix and must not match."""
    assert li.parse_motion_line(
        " event3  POINTER_MOTION_ABSOLUTE  +1.0s\t 1.0/2.0 (0.0/0.0)") is None


def test_build_command_restricts_to_one_device():
    """The keyboard must never be opened -- that is what --device guarantees."""
    command = li.build_command("/dev/input/by-id/mouse")
    assert command == ["libinput", "debug-events", "--device",
                       "/dev/input/by-id/mouse"]


def test_build_command_honours_a_custom_binary():
    assert li.build_command("/dev/x", binary="/opt/libinput")[0] == "/opt/libinput"


def test_is_available():
    assert li.is_available("sh") is True
    assert li.is_available("definitely-not-a-real-binary") is False


# -- subprocess management --------------------------------------------------

class FakePipe:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self._fd = 77

    def read(self, size):
        if not self.chunks:
            raise BlockingIOError()
        item = self.chunks.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def fileno(self):
        return self._fd


class FakeProc:
    def __init__(self, chunks=(), returncode=None):
        self.stdout = FakePipe(chunks)
        self.stderr = FakePipe([])
        self._returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self):
        return self._returncode

    def terminate(self):
        self.terminated = True
        self._returncode = 0

    def kill(self):
        self.killed = True
        self._returncode = -9

    def wait(self, timeout=None):
        return self._returncode


def monitor(chunks=(), **kwargs):
    proc = FakeProc(chunks)
    mon = li.LibinputMonitor("/dev/input/x", FakeClock(),
                             spawner=lambda cmd: proc, **kwargs)
    mon._fake_proc = proc
    return mon


def test_start_and_stop(monkeypatch):
    monkeypatch.setattr(li, "is_available", lambda binary: True)
    mon = monitor()
    assert mon.running is False
    mon.start()
    assert mon.running is True
    assert mon.fileno() == 77
    mon.start()                       # idempotent
    mon.stop()
    assert mon._fake_proc.terminated is True
    assert mon.running is False
    assert mon.fileno() is None


def test_stop_before_start_is_a_no_op():
    mon = monitor()
    mon.stop()
    assert mon.running is False


def test_start_without_libinput_installed(monkeypatch):
    monkeypatch.setattr(li, "is_available", lambda binary: False)
    with pytest.raises(li.LibinputUnavailable) as exc:
        monitor().start()
    assert "not found" in str(exc.value)


def test_start_when_the_process_cannot_spawn(monkeypatch):
    monkeypatch.setattr(li, "is_available", lambda binary: True)
    mon = li.LibinputMonitor(
        "/dev/input/x", FakeClock(),
        spawner=lambda cmd: (_ for _ in ()).throw(OSError("no exec")))
    with pytest.raises(li.LibinputUnavailable) as exc:
        mon.start()
    assert "could not start" in str(exc.value)
    assert mon.running is False


def test_stop_falls_back_to_kill(monkeypatch):
    monkeypatch.setattr(li, "is_available", lambda binary: True)
    mon = monitor()
    mon.start()

    def bad_terminate():
        raise OSError("no")
    mon.proc.terminate = bad_terminate
    mon.stop()
    assert mon._fake_proc.killed is True


def test_stop_survives_a_kill_that_also_fails(monkeypatch):
    monkeypatch.setattr(li, "is_available", lambda binary: True)
    mon = monitor()
    mon.start()
    mon.proc.terminate = lambda: (_ for _ in ()).throw(OSError("no"))
    mon.proc.kill = lambda: (_ for _ in ()).throw(OSError("also no"))
    mon.stop()
    assert mon.running is False


# -- draining ---------------------------------------------------------------

def started(chunks, monkeypatch, **kwargs):
    monkeypatch.setattr(li, "is_available", lambda binary: True)
    mon = monitor(chunks, **kwargs)
    mon.start()
    return mon


def test_drain_parses_motion(monkeypatch):
    mon = started([(MODERN + "\n" + NEGATIVE + "\n").encode()], monkeypatch)
    assert mon.drain() == 2
    assert mon.lines_parsed == 2
    assert mon.lines_unparsed == 0
    assert len(mon.events) == 2


def test_drain_counts_non_motion_lines_without_discarding_them_silently(monkeypatch):
    mon = started([(b"-event2   DEVICE_ADDED  Mouse\n" + MODERN.encode()
                    + b"\n")], monkeypatch)
    mon.drain()
    assert mon.lines_parsed == 1
    assert mon.lines_unparsed == 1
    assert mon.stats()["lines_seen"] == 2


def test_drain_stitches_a_line_split_across_reads(monkeypatch):
    """One drain reads until it would block, so a line split across two reads
    is reassembled within that single call."""
    head, tail = MODERN[:20], MODERN[20:]
    mon = started([head.encode(), (tail + "\n").encode()], monkeypatch)
    assert mon.drain() == 1
    assert mon.events[0][1].dx == 0.36


def test_a_partial_line_survives_until_the_next_drain(monkeypatch):
    """A line still in flight when the pipe runs dry is held, not lost."""
    head, tail = MODERN[:20], MODERN[20:]
    mon = started([head.encode()], monkeypatch)
    assert mon.drain() == 0
    assert mon._buffer == head.encode()
    mon.proc.stdout.chunks.append((tail + "\n").encode())
    assert mon.drain() == 1


def test_drain_holds_an_unterminated_trailing_line(monkeypatch):
    mon = started([(MODERN + "\n" + NEGATIVE).encode()], monkeypatch)
    assert mon.drain() == 1
    assert mon._buffer.endswith(NEGATIVE.encode())


def test_drain_when_not_running():
    assert monitor().drain() == 0


def test_drain_with_nothing_available(monkeypatch):
    mon = started([], monkeypatch)
    assert mon.drain() == 0


def test_drain_records_a_read_error_without_raising(monkeypatch):
    mon = started([OSError("pipe broke")], monkeypatch)
    assert mon.drain() == 0
    assert "pipe broke" in mon.last_error


def test_drain_stops_at_max_bytes(monkeypatch):
    chunk = (MODERN + "\n").encode()
    mon = started([chunk] * 50, monkeypatch)
    mon.drain(max_bytes=len(chunk) * 2)
    assert mon.lines_parsed <= 3


def test_capacity_bounds_the_history(monkeypatch):
    mon = started([(MODERN + "\n").encode() for _ in range(20)], monkeypatch,
                  capacity=5)
    for _ in range(20):
        mon.drain()
    assert len(mon.events) == 5


# -- history ----------------------------------------------------------------

def test_snapshot_since_places_events_on_the_wall_clock(monkeypatch):
    """libinput's offsets give relative spacing; the anchor ties them to our
    clock at the drain boundary."""
    lines = "\n".join([
        " event3   POINTER_MOTION   +10.000s\t  1.00/  0.00 ( +1.00/ +0.00)",
        " event3   POINTER_MOTION   +10.500s\t  2.00/  0.00 ( +2.00/ +0.00)",
        " event3   POINTER_MOTION   +11.000s\t  3.00/  0.00 ( +3.00/ +0.00)",
    ]) + "\n"
    mon = started([lines.encode()], monkeypatch)
    mon.clock._real = 1_000_000.0
    mon.drain()
    # the newest event is anchored at the drain time; earlier ones precede it
    entries = mon.snapshot_since(0)
    assert [e["us"] for e in entries] == [999_999_000_000, 999_999_500_000,
                                          1_000_000_000_000]
    assert entries[-1]["dx"] == 3.0
    assert entries[0]["ux"] == 1.0


def test_snapshot_since_filters_by_time(monkeypatch):
    lines = "\n".join([
        " event3   POINTER_MOTION   +10.000s\t  1.00/  0.00",
        " event3   POINTER_MOTION   +11.000s\t  3.00/  0.00",
    ]) + "\n"
    mon = started([lines.encode()], monkeypatch)
    mon.clock._real = 1_000_000.0
    mon.drain()
    assert len(mon.snapshot_since(999_999_500_000 / 1_000_000)) == 1


def test_snapshot_before_any_drain_is_empty():
    assert monitor().snapshot_since(0) == []


def test_snapshot_omits_unaccelerated_keys_when_absent(monkeypatch):
    mon = started([(NO_UNACCEL + "\n").encode()], monkeypatch)
    mon.drain()
    entry = mon.snapshot_since(0)[0]
    assert "ux" not in entry and "uy" not in entry


def test_stats_shape(monkeypatch):
    mon = started([(MODERN + "\n").encode()], monkeypatch)
    mon.drain()
    stats = mon.stats()
    assert stats["running"] is True
    assert stats["held_events"] == 1
    assert set(stats) == {"running", "held_events", "lines_seen",
                          "lines_parsed", "lines_unparsed", "parse_rate",
                          "restarts", "last_error"}
    assert stats["parse_rate"] == 1.0


def test_monitor_logs_start_and_stop(monkeypatch):
    class Logger:
        def __init__(self):
            self.messages = []

        def info(self, fmt, *args):
            self.messages.append(fmt % args)

    monkeypatch.setattr(li, "is_available", lambda binary: True)
    logger = Logger()
    mon = monitor(logger=logger)
    mon.start()
    mon.stop()
    assert any("Layer 2 started" in m for m in logger.messages)
    assert any("Layer 2 stopped" in m for m in logger.messages)


# -- summary ----------------------------------------------------------------

def test_summarize_accel_empty():
    assert li.summarize_accel([]) == {"events": 0}


def test_summarize_accel():
    entries = [
        {"li": 1, "us": 100, "dx": 1.0, "dy": 0.0, "ux": 1.0, "uy": 0.0},
        {"li": 1, "us": 200, "dx": -30.0, "dy": -40.0, "ux": -3.0, "uy": -4.0},
        {"li": 1, "us": 300, "dx": 2.0, "dy": 0.0, "ux": 2.0, "uy": 0.0},
    ]
    summary = li.summarize_accel(entries)
    assert summary["events"] == 3
    assert summary["peak_displacement"] == 50.0
    assert (summary["peak_dx"], summary["peak_dy"]) == (-30.0, -40.0)
    assert summary["peak_us"] == 200
    assert summary["sum_dx"] == -27.0
    assert summary["peak_unaccel_displacement"] == 5.0
    assert summary["first_us"] == 100 and summary["last_us"] == 300


def test_summarize_accel_without_unaccelerated_values():
    summary = li.summarize_accel([{"li": 1, "us": 1, "dx": 3.0, "dy": 4.0}])
    assert summary["peak_displacement"] == 5.0
    assert "peak_unaccel_displacement" not in summary


def test_drain_stops_when_the_pipe_returns_eof(monkeypatch):
    """A closed pipe (empty read) ends the drain rather than spinning."""
    mon = started([(MODERN + "\n").encode(), b""], monkeypatch)
    assert mon.drain() == 1


def test_unparsed_lines_are_kept_for_diagnosis(monkeypatch):
    """A format the parser does not understand must be reportable verbatim,
    not merely counted."""
    junk = "\n".join(f" event3   SOMETHING_ELSE +{i}.0s  x" for i in range(30))
    mon = started([(junk + "\n").encode()], monkeypatch)
    mon.drain()
    assert mon.lines_unparsed == 30
    assert len(mon.unparsed_samples) == 20        # capped
    assert mon.unparsed_samples[0].startswith(" event3   SOMETHING_ELSE")


def test_blank_lines_are_not_kept_as_samples(monkeypatch):
    mon = started([b"\n\n\n"], monkeypatch)
    mon.drain()
    assert mon.unparsed_samples == []


def test_parse_rate_is_none_before_any_output():
    assert monitor().stats()["parse_rate"] is None


# -- device-column variations ----------------------------------------------
#
# The parser must not depend on what sits to the left of POINTER_MOTION. It
# did once, and the result was 1 line parsed out of 2424 while reporting
# success.

BLANK_DEVICE = "         POINTER_MOTION   +0.007s\t  0.31/  0.00 ( +1.00/ +0.00)"
NO_DEVICE = "POINTER_MOTION   +0.007s\t  0.31/  0.00 ( +1.00/ +0.00)"
SEAT_PREFIX = (" event4   seat0 default   POINTER_MOTION   +0.007s\t"
               "  0.31/  0.00 ( +1.00/ +0.00)")


@pytest.mark.parametrize("line", [BLANK_DEVICE, NO_DEVICE, SEAT_PREFIX])
def test_parses_regardless_of_the_device_column(line):
    event = li.parse_motion_line(line)
    assert event is not None, "the device column must not be required"
    assert (event.dx, event.dy) == (0.31, 0.0)
    assert event.offset == 0.007


def test_a_stream_with_the_device_named_only_once_parses_completely():
    """The exact shape that produced 1-in-2424."""
    lines = [MODERN] + [BLANK_DEVICE] * 20
    parsed = [li.parse_motion_line(line) for line in lines]
    assert all(p is not None for p in parsed)
    assert len(parsed) == 21


def test_search_does_not_make_absolute_motion_match():
    assert li.parse_motion_line(
        " event3  POINTER_MOTION_ABSOLUTE  +1.0s\t 1.0/2.0 (0.0/0.0)") is None


# -- real output, captured from libinput 1.31.3 -----------------------------
#
# Verbatim lines from a machine where the parser failed. libinput 1.31 prints
# a monotonic event counter between the event name and the timestamp, which no
# earlier format had. Keeping the real text here means a future format change
# is caught by a test rather than by a user noticing the numbers look wrong.

REAL_1_31 = [
    " event3   POINTER_MOTION            2  +0.007s\t  0.88/  0.00 ( +1.00/ +0.00)",
    " event3   POINTER_MOTION            3  +0.016s\t  1.00/  0.00 ( +1.00/ +0.00)",
    " event3   POINTER_MOTION            4  +0.021s\t  1.00/  0.00 ( +1.00/ +0.00)",
    " event3   POINTER_MOTION            6  +0.029s\t  0.00/  1.02 ( +0.00/ +1.00)",
    " event3   POINTER_MOTION           10  +0.045s\t  1.00/  0.00 ( +1.00/ +0.00)",
    " event3   POINTER_MOTION          100  +1.045s\t -28.40/-17.25 (-29.00/-18.00)",
]

REAL_DEVICE_ADDED = (
    "-event3   DEVICE_ADDED                 Logitech G502                     "
    "seat0 default group1  cap:kp left scroll-nat scroll-button")


@pytest.mark.parametrize("line", REAL_1_31)
def test_parses_libinput_1_31_with_its_event_counter(line):
    assert li.parse_motion_line(line) is not None


def test_the_event_counter_is_not_mistaken_for_a_delta():
    """The counter sits where nothing else ever did; reading it as data would
    be worse than failing to parse."""
    event = li.parse_motion_line(REAL_1_31[0])
    assert event.offset == 0.007
    assert (event.dx, event.dy) == (0.88, 0.0)
    assert (event.ux, event.uy) == (1.0, 0.0)


def test_a_three_digit_counter_and_negative_deltas():
    event = li.parse_motion_line(REAL_1_31[-1])
    assert event.offset == 1.045
    assert (event.dx, event.dy) == (-28.40, -17.25)
    assert (event.ux, event.uy) == (-29.0, -18.0)


def test_the_real_device_added_line_is_still_ignored():
    assert li.parse_motion_line(REAL_DEVICE_ADDED) is None


def test_a_real_stream_parses_essentially_completely(monkeypatch):
    """End to end against the shape that produced 1-in-2593."""
    stream = "\n".join([REAL_DEVICE_ADDED] + REAL_1_31 * 20) + "\n"
    mon = started([stream.encode()], monkeypatch)
    mon.drain()
    assert mon.lines_parsed == 120
    assert mon.lines_unparsed == 1          # only DEVICE_ADDED
    assert mon.stats()["parse_rate"] > 0.99


def test_key_events_from_a_mouse_are_never_retained():
    """A gaming mouse reports cap:kp -- keyboard *and* pointer -- so its own
    stream can carry key events. They must be ignored, not stored."""
    line = " event3   KEYBOARD_KEY              5  +0.011s\tBTN_SIDE (275) pressed"
    assert li.parse_motion_line(line) is None
