"""Capture serialization, gating and rotation (DOCUMENTATION.md §10, §15)."""

from __future__ import annotations

import json
import os

import pytest
from conftest import motion, motion_stream

from mouse_trap import capture as cap
from mouse_trap.clock import FakeClock


@pytest.fixture
def writer(cfg, clock):
    return cap.CaptureWriter(cfg, clock, context_provider=lambda: {"fake": True})


def read_capture(path):
    with open(path) as handle:
        lines = [json.loads(line) for line in handle if line.strip()]
    return lines[0], lines[1:]


def test_write_produces_json_lines(writer, cfg):
    raw = motion_stream([(1, 2), (-3, 4)])
    capture_id = writer.write(kind=cap.TRIGGER_MANUAL, raw_events=raw,
                              header_extra={"state": "active"}, note="jumped")
    assert capture_id and capture_id.endswith("-manual")
    path = os.path.join(cfg.captures_dir, capture_id + ".jsonl")
    header, events = read_capture(path)
    assert header["trigger_kind"] == "manual"
    assert header["note"] == "jumped"
    assert header["state"] == "active"
    assert header["event_count"] == 6
    assert header["context"] == {"fake": True}
    assert len(events) == 6
    assert events[0] == {"us": events[0]["us"], "t": 2, "c": 0, "v": 1}
    assert [e["v"] for e in events] == [1, 2, 0, -3, 4, 0]


def test_write_with_no_events(writer, cfg):
    capture_id = writer.write(kind=cap.TRIGGER_AUTO, raw_events=b"",
                              header_extra={})
    header, events = read_capture(
        os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert header["event_count"] == 0 and events == []


def test_write_ignores_a_trailing_partial_record(writer, cfg):
    capture_id = writer.write(kind=cap.TRIGGER_AUTO,
                              raw_events=motion(1, 1, 0) + b"\x00" * 9,
                              header_extra={})
    _, events = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert len(events) == 3


def test_explicit_capture_id_is_honoured(writer, cfg):
    capture_id = writer.write(kind=cap.TRIGGER_AUTO, raw_events=b"",
                              header_extra={}, capture_id="fixed-id")
    assert capture_id == "fixed-id"
    assert os.path.exists(os.path.join(cfg.captures_dir, "fixed-id.jsonl"))


def test_capture_id_encodes_time_and_kind(writer):
    assert writer.capture_id(1_700_000_000.25, "auto").endswith(".250-auto")


def test_debounce_blocks_a_second_capture(writer, clock):
    assert writer.write(kind="manual", raw_events=b"", header_extra={})
    assert writer.check().reason == cap.REJECT_DEBOUNCE
    assert writer.write(kind="manual", raw_events=b"", header_extra={}) is None
    assert writer.rejected_debounce == 1
    clock.advance(2.5)
    assert writer.write(kind="manual", raw_events=b"", header_extra={})
    assert writer.written == 2


def test_hourly_rate_limit(cfg, clock):
    writer = cap.CaptureWriter(cfg, clock)
    for _ in range(cfg.capture.max_captures_per_hour):
        clock.advance(10)
        assert writer.write(kind="auto", raw_events=b"", header_extra={})
    clock.advance(10)
    assert writer.check().reason == cap.REJECT_RATE_LIMIT
    assert writer.write(kind="auto", raw_events=b"", header_extra={}) is None
    assert writer.rejected_rate_limit == 1
    # once the hour rolls over, captures resume
    clock.advance(3600)
    assert writer.write(kind="auto", raw_events=b"", header_extra={})


def test_rate_limit_window_slides(cfg, clock):
    writer = cap.CaptureWriter(cfg, clock)
    first = None
    for _ in range(cfg.capture.max_captures_per_hour):
        clock.advance(10)
        writer.write(kind="auto", raw_events=b"", header_extra={})
        first = first if first is not None else clock.monotonic()
    # exactly one capture leaves the window: the cap is a sliding hour
    clock.advance(first + 3600.0 - clock.monotonic())
    assert writer.check().allowed is True


def test_size_cap_evicts_oldest_first(cfg, clock, tmp_path):
    small = cfg.__class__(**{**cfg.__dict__,
                             "capture": cfg.capture.__class__(
                                 **{**cfg.capture.__dict__,
                                    "max_capture_bytes": 1 << 20,
                                    "debounce_seconds": 0.0})})
    writer = cap.CaptureWriter(small, clock)
    big = motion_stream([(1, 1)] * 3000)
    ids = []
    for _ in range(6):
        clock.advance(1)
        capture_id = writer.write(kind="auto", raw_events=big, header_extra={})
        os.utime(os.path.join(small.captures_dir, capture_id + ".jsonl"),
                 (clock.monotonic(), clock.monotonic()))
        ids.append(capture_id)
    remaining = sorted(os.listdir(small.captures_dir))
    assert writer.rotated > 0
    assert ids[0] + ".jsonl" not in remaining      # oldest went first
    assert ids[-1] + ".jsonl" in remaining          # newest survived
    total = sum(os.path.getsize(os.path.join(small.captures_dir, name))
                for name in remaining)
    assert total <= small.capture.max_capture_bytes


def test_enforce_size_cap_with_no_directory(writer):
    assert writer.enforce_size_cap() == 0
    assert writer.list_captures() == []


def test_list_captures_ignores_other_files(writer, cfg):
    os.makedirs(cfg.captures_dir, exist_ok=True)
    open(os.path.join(cfg.captures_dir, "notes.txt"), "w").close()
    writer.write(kind="auto", raw_events=b"", header_extra={})
    assert len(writer.list_captures()) == 1


def test_list_captures_tolerates_a_file_vanishing(writer, cfg, monkeypatch):
    writer.write(kind="auto", raw_events=b"", header_extra={})
    monkeypatch.setattr(cap.os, "stat",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert writer.list_captures() == []


def test_enforce_size_cap_tolerates_unlink_failure(writer, cfg, clock, monkeypatch):
    for _ in range(3):
        clock.advance(5)
        writer.write(kind="auto", raw_events=motion_stream([(1, 1)] * 50),
                     header_extra={})
    monkeypatch.setattr(cap.os, "unlink",
                        lambda *a: (_ for _ in ()).throw(PermissionError()))
    writer.config = writer.config.__class__(
        **{**writer.config.__dict__,
           "capture": writer.config.capture.__class__(
               **{**writer.config.capture.__dict__, "max_capture_bytes": 1})})
    assert writer.enforce_size_cap() == 0


def test_write_failure_is_counted_not_raised(writer, monkeypatch):
    monkeypatch.setattr(cap.os, "makedirs",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    assert writer.write(kind="auto", raw_events=b"", header_extra={}) is None
    assert writer.errors == 1


def test_context_provider_failure_is_recorded_in_the_header(cfg, clock):
    def boom():
        raise RuntimeError("journalctl exploded")
    writer = cap.CaptureWriter(cfg, clock, context_provider=boom)
    capture_id = writer.write(kind="auto", raw_events=b"", header_extra={})
    header, _ = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert "journalctl exploded" in header["context"]["context_error"]


def test_header_extra_can_carry_non_serialisable_values(writer, cfg):
    class Weird:
        def __repr__(self):
            return "<weird>"
    capture_id = writer.write(kind="auto", raw_events=b"",
                              header_extra={"odd": Weird()})
    header, _ = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert header["odd"] == "<weird>"


def test_stats(writer):
    assert writer.stats() == {"written": 0, "rejected_debounce": 0,
                              "rejected_rate_limit": 0, "rotated": 0, "errors": 0}


def test_default_context_provider_is_empty(cfg, clock):
    writer = cap.CaptureWriter(cfg, clock)
    capture_id = writer.write(kind="auto", raw_events=b"", header_extra={})
    header, _ = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert header["context"] == {}


def test_iter_event_lines_is_compact():
    lines = list(cap.iter_event_lines(motion(1, 2, 3)))
    assert lines[0].startswith('{"us":')
    assert " " not in lines[0]


def test_iter_event_lines_empty():
    assert list(cap.iter_event_lines(b"")) == []


# -- system context ---------------------------------------------------------

def test_read_kernel_log_success():
    class Proc:
        returncode = 0
        stdout = "line1\nline2\nline3\n"
    lines = cap.read_kernel_log(2, runner=lambda *a, **k: Proc())
    assert lines == ["line2", "line3"]


def test_read_kernel_log_failure():
    class Proc:
        returncode = 1
        stdout = ""
    assert "failed" in cap.read_kernel_log(runner=lambda *a, **k: Proc())[0]


def test_read_kernel_log_missing_binary():
    def runner(*args, **kwargs):
        raise FileNotFoundError("journalctl")
    assert "unavailable" in cap.read_kernel_log(runner=runner)[0]


def test_read_usb_state(tmp_path):
    usb = tmp_path / "usb"
    (usb / "power").mkdir(parents=True)
    (usb / "power" / "control").write_text("on\n")
    (usb / "power" / "runtime_status").write_text("active\n")
    (usb / "speed").write_text("12\n")
    state = cap.read_usb_state(str(usb))
    assert state["power_control"] == "on"
    assert state["power_runtime_status"] == "active"
    assert state["speed"] == "12"
    assert state["path"] == str(usb)


def test_read_usb_state_missing_device(tmp_path):
    state = cap.read_usb_state(str(tmp_path / "gone"))
    assert all("unavailable" in v for k, v in state.items() if k != "path")


def test_capture_writer_uses_injected_clock_only(cfg):
    clock = FakeClock(monotonic=5.0, realtime=1_700_000_000.0)
    writer = cap.CaptureWriter(cfg, clock)
    capture_id = writer.write(kind="auto", raw_events=b"", header_extra={})
    header, _ = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert header["monotonic"] == 5.0
    assert header["realtime"] == 1_700_000_000.0


# -- reading captures back (`show`, `check`, `list`) ------------------------

def write_capture(directory, name, header_obj, event_objs, mtime=None):
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, "w") as handle:
        handle.write(json.dumps(header_obj) + "\n")
        for item in event_objs:
            handle.write(json.dumps(item) + "\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_read_capture_round_trips_a_written_capture(writer, cfg):
    capture_id = writer.write(kind="manual", raw_events=motion_stream([(1, 2)]),
                              header_extra={"state": "active"}, note="hi")
    path = os.path.join(cfg.captures_dir, capture_id + ".jsonl")
    header, events = cap.read_capture(path)
    assert header["capture_id"] == capture_id
    assert header["note"] == "hi"
    assert len(events) == 3
    assert events[0]["v"] == 1


def test_read_capture_of_a_missing_file():
    with pytest.raises(cap.CaptureReadError):
        cap.read_capture("/nonexistent/x.jsonl")


def test_read_capture_of_an_empty_file(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_text("")
    with pytest.raises(cap.CaptureReadError) as exc:
        cap.read_capture(str(path))
    assert "empty file" in str(exc.value)


def test_read_capture_with_a_bad_header(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text("{not json\n")
    with pytest.raises(cap.CaptureReadError) as exc:
        cap.read_capture(str(path))
    assert "bad header" in str(exc.value)


def test_read_capture_whose_header_is_not_an_object(tmp_path):
    path = tmp_path / "arr.jsonl"
    path.write_text("[1,2,3]\n")
    with pytest.raises(cap.CaptureReadError) as exc:
        cap.read_capture(str(path))
    assert "not an object" in str(exc.value)


def test_read_capture_keeps_what_parsed_from_a_truncated_tail(tmp_path):
    """JSON Lines means a capture cut short by a kill -9 is still readable."""
    path = tmp_path / "cut.jsonl"
    path.write_text('{"capture_id":"x"}\n{"us":1,"t":2,"c":0,"v":5}\n{"us":2,"t"\n')
    header, events = cap.read_capture(str(path))
    assert header["capture_id"] == "x"
    assert len(events) == 1


def test_read_capture_skips_blank_lines(tmp_path):
    path = tmp_path / "blanks.jsonl"
    path.write_text('{"capture_id":"x"}\n\n{"us":1,"t":2,"c":0,"v":5}\n\n')
    _, events = cap.read_capture(str(path))
    assert len(events) == 1


def test_scan_capture_dir_orders_newest_first(tmp_path):
    directory = str(tmp_path / "captures")
    write_capture(directory, "old.jsonl",
                  {"capture_id": "old", "realtime": 100.0,
                   "trigger_kind": "manual", "event_count": 3, "note": "a"}, [])
    write_capture(directory, "new.jsonl",
                  {"capture_id": "new", "realtime": 200.0,
                   "trigger_kind": "auto", "event_count": 9, "note": "b"}, [])
    entries = cap.scan_capture_dir(directory)
    assert [e["capture_id"] for e in entries] == ["new", "old"]
    assert entries[0]["trigger_kind"] == "auto"
    assert entries[0]["event_count"] == 9
    assert entries[0]["note"] == "b"


def test_scan_capture_dir_falls_back_to_mtime_without_a_realtime(tmp_path):
    directory = str(tmp_path / "captures")
    write_capture(directory, "a.jsonl", {"capture_id": "a"}, [], mtime=1000)
    write_capture(directory, "b.jsonl", {"capture_id": "b"}, [], mtime=2000)
    assert [e["capture_id"] for e in cap.scan_capture_dir(directory)] == ["b", "a"]


def test_scan_capture_dir_missing_directory():
    assert cap.scan_capture_dir("/nonexistent") == []


def test_scan_capture_dir_ignores_other_files(tmp_path):
    directory = str(tmp_path / "captures")
    write_capture(directory, "a.jsonl", {"capture_id": "a"}, [])
    open(os.path.join(directory, "notes.txt"), "w").close()
    assert len(cap.scan_capture_dir(directory)) == 1


def test_scan_capture_dir_marks_an_unreadable_capture(tmp_path):
    directory = str(tmp_path / "captures")
    os.makedirs(directory)
    with open(os.path.join(directory, "bad.jsonl"), "w") as handle:
        handle.write("{not json\n")
    entry = cap.scan_capture_dir(directory)[0]
    assert entry["readable"] is False
    assert "bad header" in entry["error"]


def test_scan_capture_dir_tolerates_a_file_vanishing(tmp_path, monkeypatch):
    directory = str(tmp_path / "captures")
    write_capture(directory, "a.jsonl", {"capture_id": "a"}, [])
    monkeypatch.setattr(cap.os, "stat",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert cap.scan_capture_dir(directory) == []


def test_read_header_only_of_an_unreadable_file(tmp_path):
    with pytest.raises(cap.CaptureReadError):
        cap._read_header_only(str(tmp_path / "gone.jsonl"))


def test_read_header_only_rejects_a_non_object_header(tmp_path):
    path = tmp_path / "arr.jsonl"
    path.write_text("42\n")
    with pytest.raises(cap.CaptureReadError) as exc:
        cap._read_header_only(str(path))
    assert "not an object" in str(exc.value)


def test_latest_capture(tmp_path):
    directory = str(tmp_path / "captures")
    assert cap.latest_capture(directory) is None
    write_capture(directory, "a.jsonl", {"capture_id": "a", "realtime": 1.0}, [])
    write_capture(directory, "b.jsonl", {"capture_id": "b", "realtime": 2.0}, [])
    assert cap.latest_capture(directory).endswith("b.jsonl")


def test_write_appends_layer2_lines_after_the_evdev_stream(writer, cfg):
    """Layer 2 entries are tagged so a Layer 1 reader ignores them."""
    accel = [{"li": 1, "us": 5, "dx": 1.5, "dy": -2.0},
             {"li": 1, "us": 6, "dx": 0.0, "dy": 0.5}]
    capture_id = writer.write(kind="manual", raw_events=motion_stream([(1, 2)]),
                              header_extra={}, extra_lines=accel)
    _, lines = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert len(lines) == 5                       # 3 evdev + 2 libinput
    assert [line.get("li") for line in lines] == [None, None, None, 1, 1]
    assert lines[3]["dx"] == 1.5


def test_write_with_no_layer2_lines_is_unchanged(writer, cfg):
    capture_id = writer.write(kind="manual", raw_events=motion_stream([(1, 2)]),
                              header_extra={}, extra_lines=None)
    _, lines = read_capture(os.path.join(cfg.captures_dir, capture_id + ".jsonl"))
    assert len(lines) == 3
