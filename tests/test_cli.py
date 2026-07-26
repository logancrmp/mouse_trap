"""CLI dispatch (DOCUMENTATION.md §7).  No subprocesses: every command is a function."""

from __future__ import annotations

import io
import json
import os
import threading

import pytest
from conftest import motion, motion_stream, syn_dropped  # noqa: F401

from mouse_trap import __main__ as cli
from mouse_trap import control
from mouse_trap import evdev as ev
from mouse_trap.histogram import Histogram


class Streams:
    def __init__(self):
        self.out = io.StringIO()
        self.err = io.StringIO()

    @property
    def stdout(self):
        return self.out.getvalue()

    @property
    def stderr(self):
        return self.err.getvalue()


@pytest.fixture
def streams():
    return Streams()


@pytest.fixture
def conf_file(tmp_path):
    """A config file on disk, so ``main`` exercises the real load path."""
    path = tmp_path / "mouse_trap.conf"
    path.write_text(f"""
[capture]
output_dir = {tmp_path / 'out'}
[control]
socket_path = {tmp_path / 'control'}
socket_group =
""")
    return str(path)


def run(argv, streams, conf_file=None):
    if conf_file:
        argv = ["--config", conf_file] + argv
    return cli.main(argv, out=streams.out, err=streams.err)


# -- parser -----------------------------------------------------------------

def test_no_command_prints_help(streams):
    assert cli.main([], out=streams.out, err=streams.err) == 2
    assert "usage: mouse_trap" in streams.stdout


def test_version(streams):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0


def test_unknown_command_is_rejected():
    with pytest.raises(SystemExit):
        cli.main(["nonsense"])


# -- scan -------------------------------------------------------------------

def test_scan_text_output(streams, conf_file, tmp_path):
    proc = tmp_path / "proc"
    for pid, comm in ((1, "Wow.exe"), (2, "explorer.exe"), (3, "bash")):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "comm").write_text(comm + "\n")
    assert run(["scan", "--proc", str(proc)], streams, conf_file) == 0
    assert "game detected: True" in streams.stdout
    assert "Wow.exe" in streams.stdout
    assert "explorer.exe" in streams.stdout
    assert "P2" in streams.stdout


def test_scan_json_output(streams, conf_file, tmp_path):
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    (proc / "1" / "comm").write_text("Wow.exe\n")
    assert run(["scan", "--proc", str(proc), "--json"], streams, conf_file) == 0
    payload = json.loads(streams.stdout)
    assert payload["game_detected"] is True
    assert payload["elapsed_ms"] >= 0


def test_scan_with_no_matches(streams, conf_file, tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    assert run(["scan", "--proc", str(proc)], streams, conf_file) == 0
    assert "game detected: False" in streams.stdout


# -- report -----------------------------------------------------------------

def test_report_without_a_histogram(streams, conf_file):
    assert run(["report"], streams, conf_file) == 2
    assert "no histogram" in streams.stderr


def test_report_text(streams, conf_file, tmp_path):
    hist = Histogram()
    for _ in range(200):
        hist.add_report(4, 5, gap_us=1000)
    path = tmp_path / "histogram.json"
    hist.save(str(path), now=1_700_000_000.0)
    assert run(["report", "--path", str(path)], streams, conf_file) == 0
    assert "learn-mode report" in streams.stdout
    assert "recommended thresholds" in streams.stdout


def test_report_json(streams, conf_file, tmp_path):
    hist = Histogram()
    hist.add_report(4, 5)
    path = tmp_path / "histogram.json"
    hist.save(str(path))
    assert run(["report", "--path", str(path), "--json", "--safety", "3"],
               streams, conf_file) == 0
    payload = json.loads(streams.stdout)
    assert payload["safety_factor"] == 3.0


def test_report_reads_the_configured_path(streams, conf_file, tmp_path):
    hist = Histogram()
    hist.add_report(1, 1)
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    hist.save(str(out_dir / "histogram.json"))
    assert run(["report"], streams, conf_file) == 0


# -- control-socket commands -----------------------------------------------

class FakeTarget(control.ControlTarget):
    def trigger(self, note):
        return True, f"capture-1{(' ' + note) if note else ''}"

    def status(self):
        return {
            "state": "active", "mode": "learn", "device": "/dev/input/x",
            "device_open": True, "uptime_seconds": 7200.0, "coverage": 0.95,
            "active_seconds": 100.0, "paused_seconds": 5.0,
            "absent_seconds": 0.0, "games": ["Wow.exe"], "reports": 12,
            "ring_events": 30, "ring_capacity": 1024,
            "threshold": {"active": False, "single_report_delta": 0,
                          "window_ms": 20, "window_displacement": 0},
            "captures": {"written": 1, "rejected_debounce": 0,
                         "rejected_rate_limit": 0, "rotated": 0},
            "self": {"drains": 5, "max_events_per_drain": 9,
                     "kernel_buffer_events": 128, "batch_window_ms": 10.0,
                     "syn_dropped": 0, "wake_to_drain_p50_us": 100,
                     "wake_to_drain_p99_us": 900, "max_wake_to_drain_us": 1200,
                     "connects": 1, "disconnects": 0},
        }

    def pause(self, seconds):
        return True, "paused" if seconds is None else f"paused for {seconds}s"

    def resume(self):
        return True, "resumed"

    def reload(self):
        return True, "reloaded"


@pytest.fixture
def live_socket(tmp_path):
    """A control server answering in a background thread."""
    import time
    server = control.ControlServer(str(tmp_path / "control"), FakeTarget(),
                                   group=None)
    server.start()
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            server.service()
            time.sleep(0.001)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    yield server
    stop.set()
    thread.join(timeout=2)
    server.close()


@pytest.fixture
def live_conf(tmp_path, live_socket):
    path = tmp_path / "live.conf"
    path.write_text(f"""
[capture]
output_dir = {tmp_path / 'out'}
[control]
socket_path = {live_socket.path}
socket_group =
""")
    return str(path)


def test_trigger(streams, live_conf):
    assert run(["trigger"], streams, live_conf) == 0
    assert streams.stdout.strip() == "OK capture-1"


def test_trigger_with_a_note(streams, live_conf):
    assert run(["trigger", "jumped", "top", "left"], streams, live_conf) == 0
    assert "jumped top left" in streams.stdout


def test_status_pretty_prints(streams, live_conf):
    assert run(["status"], streams, live_conf) == 0
    text = streams.stdout
    assert "state        : active" in text
    assert "coverage     : 95.00%" in text
    assert "uptime       : 2.00 h" in text
    assert "games        : Wow.exe" in text
    assert "threshold    : inert" in text
    assert "SYN_DROPPED  : 0" in text


def test_pause_and_resume(streams, live_conf):
    assert run(["pause", "30"], streams, live_conf) == 0
    assert "paused for 30.0s" in streams.stdout
    assert run(["resume"], streams, live_conf) == 0
    assert "resumed" in streams.stdout


def test_pause_without_seconds(streams, live_conf):
    assert run(["pause"], streams, live_conf) == 0
    assert streams.stdout.strip() == "OK paused"


def test_commands_against_a_missing_socket(streams, conf_file):
    assert run(["trigger"], streams, conf_file) == 2
    assert "not found" in streams.stderr


def test_permission_denied_is_reported(streams, conf_file, monkeypatch):
    monkeypatch.setattr(control.ControlClient, "request",
                        lambda self, line: (_ for _ in ()).throw(PermissionError()))
    assert run(["status"], streams, conf_file) == 2
    assert "P7" in streams.stderr


def test_other_socket_errors_are_reported(streams, conf_file, monkeypatch):
    monkeypatch.setattr(control.ControlClient, "request",
                        lambda self, line: (_ for _ in ()).throw(OSError("reset")))
    assert run(["trigger"], streams, conf_file) == 2
    assert "control socket error" in streams.stderr


def test_status_with_a_non_json_reply(streams, conf_file, monkeypatch):
    monkeypatch.setattr(control.ControlClient, "request",
                        lambda self, line: "{not json")
    assert run(["status"], streams, conf_file) == 1


def test_status_with_an_error_reply(streams, conf_file, monkeypatch):
    monkeypatch.setattr(control.ControlClient, "request",
                        lambda self, line: "ERR nope")
    assert run(["status"], streams, conf_file) == 1


def test_trigger_error_reply_is_a_nonzero_exit(streams, conf_file, monkeypatch):
    monkeypatch.setattr(control.ControlClient, "request",
                        lambda self, line: "ERR broken")
    assert run(["trigger"], streams, conf_file) == 1


# -- calibrate --------------------------------------------------------------
#
# The naive method -- count events before the first SYN_DROPPED -- cannot work,
# because the kernel discards the backlog on overrun and SYN_DROPPED always
# lands first.  These tests pin the bracketing method that replaced it.

def make_args(**kwargs):
    params = dict(max_stall=0.05, rounds=1, yes=True)
    params.update(kwargs)
    return type("Args", (), params)()


class ProbeSource(ev.FakeEventSource):
    """Feeds each probe a scripted (events, dropped) result.

    Armed by the fake sleeper, so it models the real sequence exactly: the
    buffer is empty before the stall, fills during it, and yields everything
    to the first read afterwards.  The last scripted result repeats, so a
    schedule longer than the script keeps behaving the same way.
    """

    def __init__(self, results):
        super().__init__([])
        self.results = list(results)
        self._armed = None
        self.probes = 0

    def arm(self, _seconds=None):
        self.probes += 1
        if len(self.results) > 1:
            self._armed = self.results.pop(0)
        else:
            self._armed = self.results[0] if self.results else (0, False)

    def read(self, size):
        if not self._is_open:
            raise ev.DeviceGone("closed")
        if self._armed is None:
            return b""
        events, dropped = self._armed
        self._armed = None
        if dropped:
            reports = max(0, (events - 1)) // 3
            return syn_dropped(0) + motion_stream([(1, 1)] * reports)
        return motion_stream([(1, 1)] * (events // 3))


def probe_source(results):
    return ProbeSource(results)


def run_calibrate(cfg, streams, results, **kwargs):
    source = probe_source(results)
    return cli.cmd_calibrate(make_args(**kwargs), cfg, out=streams.out,
                             err=streams.err, source=source,
                             sleeper=source.arm)


def load_cfg(conf_file):
    from mouse_trap import config as cm
    return cm.load(conf_file)


def test_calibrate_brackets_the_buffer_size(streams, conf_file):
    """120 events clean, then an overrun: the capacity is 128."""
    cfg = load_cfg(conf_file)
    results = [(30, False), (60, False), (120, False), (9, True), (9, True)]
    code = run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    text = streams.stdout
    assert code == 0
    assert "held 120 events without overrunning" in text
    assert "capacity is 128 events" in text
    assert "Config is already correct" in text
    assert "batch_window_ms" not in text


def test_calibrate_recommends_halving_the_window_for_a_small_buffer(streams,
                                                                    conf_file):
    """The P1 consequence: a 64-event buffer means a 5 ms batch window."""
    cfg = load_cfg(conf_file)
    results = [(30, False), (60, False), (9, True), (9, True), (9, True)]
    code = run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    text = streams.stdout
    assert code == 0
    assert "capacity is 64 events" in text
    assert "kernel_buffer_events = 64" in text
    assert "batch_window_ms = 5.0" in text
    assert "halve the batch window" in text
    assert "mouse_trap reload" in text


def test_calibrate_reports_the_observed_rate(streams, conf_file):
    """A clean probe also measures the report rate, resolving P5."""
    cfg = load_cfg(conf_file)
    results = [(30, False), (60, False), (9, True), (9, True), (9, True)]
    run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    assert "Observed report rate:" in streams.stdout
    assert "P5" in streams.stdout


def test_calibrate_prints_every_trial(streams, conf_file):
    cfg = load_cfg(conf_file)
    results = [(30, False), (60, False), (9, True), (9, True), (9, True)]
    run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    assert "stall" in streams.stdout and "overran" in streams.stdout
    assert streams.stdout.count("ms ") >= 3


def test_calibrate_without_any_overrun_refuses_to_guess(streams, conf_file):
    cfg = load_cfg(conf_file)
    results = [(30, False)] * 5
    code = run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    assert code == 1
    assert "holds at least 30 events" in streams.stdout
    assert "Swipe harder" in streams.stdout
    assert "kernel_buffer_events =" not in streams.stdout


def test_calibrate_when_every_probe_overran(streams, conf_file):
    cfg = load_cfg(conf_file)
    results = [(9, True)] * 5
    code = run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    assert code == 1
    assert "no lower bracket" in streams.stdout
    assert "smaller --max-stall" in streams.stdout


def test_calibrate_when_the_mouse_never_moved(streams, conf_file):
    cfg = load_cfg(conf_file)
    code = run_calibrate(cfg, streams, [(0, False)] * 5, max_stall=0.05, rounds=1)
    assert code == 1
    assert "No events arrived at all" in streams.stdout


def test_calibrate_waits_for_the_user_when_not_forced(streams, conf_file):
    cfg = load_cfg(conf_file)
    prompted = []
    source = probe_source([(30, False)])
    cli.cmd_calibrate(make_args(yes=False), cfg, out=streams.out,
                      err=streams.err, source=source,
                      sleeper=source.arm, reader=lambda: prompted.append(1))
    assert prompted == [1]
    assert "press Enter" in streams.stdout
    assert "CONTINUOUSLY" in streams.stdout


def test_calibrate_without_a_device(streams, conf_file):
    cfg = load_cfg(conf_file)
    code = cli.cmd_calibrate(make_args(), cfg, out=streams.out, err=streams.err,
                             source=ev.FakeEventSource(present=False),
                             sleeper=lambda s: None)
    assert code == 2
    assert "cannot open" in streams.stderr


def test_calibrate_survives_the_device_vanishing_mid_probe(streams, conf_file):
    cfg = load_cfg(conf_file)
    source = ev.FakeEventSource([b"", ev.DeviceGone("unplugged")])
    code = cli.cmd_calibrate(make_args(), cfg, out=streams.out, err=streams.err,
                             source=source, sleeper=lambda s: None)
    assert code == 2
    assert "device disappeared" in streams.stderr


# -- daemon -----------------------------------------------------------------

def test_daemon_command_runs_and_reports_directory_problems(streams, conf_file,
                                                            monkeypatch):
    started = []
    monkeypatch.setattr(cli, "_configure_logging", lambda level: None)

    class FakeDaemon:
        def run(self):
            started.append(True)

    from mouse_trap import daemon as dm
    monkeypatch.setattr(dm, "build_daemon", lambda cfg: FakeDaemon())
    monkeypatch.setattr(dm, "ensure_directories", lambda cfg: ["/var/log: denied"])
    assert run(["daemon"], streams, conf_file) == 0
    assert started == [True]
    assert "denied" in streams.stderr


def test_daemon_command_reports_permission_errors(streams, conf_file, monkeypatch):
    monkeypatch.setattr(cli, "_configure_logging", lambda level: None)

    class FakeDaemon:
        def run(self):
            raise PermissionError("/dev/input/event3")

    from mouse_trap import daemon as dm
    monkeypatch.setattr(dm, "build_daemon", lambda cfg: FakeDaemon())
    monkeypatch.setattr(dm, "ensure_directories", lambda cfg: [])
    assert run(["daemon"], streams, conf_file) == 1
    assert "run as root" in streams.stderr


def test_configure_logging_accepts_any_level():
    cli._configure_logging("debug")
    cli._configure_logging("not-a-level")


def test_format_status_tolerates_a_sparse_payload():
    text = cli.format_status({})
    assert "state        : None" in text
    assert "coverage     : 0.00%" in text


def test_pause_and_resume_against_a_missing_socket(streams, conf_file):
    assert run(["pause", "5"], streams, conf_file) == 2
    assert run(["resume"], streams, conf_file) == 2
    assert streams.stdout == ""
    assert streams.stderr.count("not found") == 2


def test_daemon_command_reports_a_control_socket_failure(streams, conf_file,
                                                         monkeypatch):
    monkeypatch.setattr(cli, "_configure_logging", lambda level: None)

    class FakeDaemon:
        def run(self):
            raise control.ControlSocketError("path too long")

    from mouse_trap import daemon as dm
    monkeypatch.setattr(dm, "build_daemon", lambda cfg: FakeDaemon())
    monkeypatch.setattr(dm, "ensure_directories", lambda cfg: [])
    assert run(["daemon"], streams, conf_file) == 1
    assert "path too long" in streams.stderr


def test_status_labels_percentiles_as_upper_bounds(streams, live_conf):
    run(["status"], streams, live_conf)
    assert "pNN = upper bound" in streams.stdout


# -- check / show / list / reload -------------------------------------------

CAPTURE_HEADER = {
    "capture_id": "20260725-120000.000-manual",
    "trigger_kind": "manual",
    "realtime": 1_700_000_060.0,
    "note": "cursor jumped to top-left",
    "event_count": 9,
    "self_stats": {"syn_dropped": 0, "drains": 4},
    "context": {"device_open": True, "device_path": "/dev/input/event3",
                "usb": {"speed": "12"}, "kernel_log": ["k1", "k2"],
                "mode": "learn"},
    "games": [],
}


def capture_events(deltas, trigger_us=1_700_000_060_000_000, step_us=1000):
    us = trigger_us - len(deltas) * step_us
    out = []
    for dx, dy in deltas:
        out.extend([{"us": us, "t": 2, "c": 0, "v": dx},
                    {"us": us, "t": 2, "c": 1, "v": dy},
                    {"us": us, "t": 0, "c": 0, "v": 0}])
        us += step_us
    return out


def make_capture(tmp_path, deltas, name="20260725-120000.000-manual.jsonl",
                 header_over=None, subdir="out/captures"):
    directory = tmp_path / subdir
    directory.mkdir(parents=True, exist_ok=True)
    header = dict(CAPTURE_HEADER)
    header.update(header_over or {})
    path = directory / name
    with open(path, "w") as handle:
        handle.write(json.dumps(header) + "\n")
        for item in capture_events(deltas):
            handle.write(json.dumps(item) + "\n")
    return str(path)


JUMP = [(4, 3)] * 200 + [(-28000, -17000)]
QUIET = [(5, 5)] * 100


def test_check_reports_hardware_and_writes_a_digest(streams, conf_file, tmp_path):
    make_capture(tmp_path, JUMP)
    digest = tmp_path / "digest.json"
    assert run(["check", "--digest", str(digest)], streams, conf_file) == 0
    text = streams.stdout
    assert "HARDWARE / RF" in text
    assert "cursor jumped to top-left" in text
    assert "Move the Lightspeed receiver" in text
    assert str(digest) in text

    payload = json.loads(digest.read_text())
    assert payload["verdict"] == "hardware"
    assert "DID THE KERNEL" in payload["briefing"]
    assert payload["evidence"]["peak_dx"] == -28000
    assert payload["source_capture_file"].endswith(".jsonl")


def test_check_reports_software_when_no_delta_arrived(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET)
    assert run(["check", "--digest", "-"], streams, conf_file) == 0
    assert "SOFTWARE (pointer warped above the kernel)" in streams.stdout
    assert "what had focus" in streams.stdout


def test_check_skips_the_digest_when_asked(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET)
    run(["check", "--digest", "-"], streams, conf_file)
    assert "LLM digest" not in streams.stdout


def test_check_defaults_the_digest_into_a_temp_file(streams, conf_file, tmp_path):
    make_capture(tmp_path, JUMP)
    assert run(["check"], streams, conf_file) == 0
    assert "mouse_trap-digest-20260725-120000.000-manual.json" in streams.stdout


def test_check_uses_the_newest_capture(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET, name="old.jsonl",
                 header_over={"capture_id": "old", "realtime": 100.0})
    make_capture(tmp_path, JUMP, name="new.jsonl",
                 header_over={"capture_id": "new", "realtime": 2_000_000_000.0})
    run(["check", "--digest", "-"], streams, conf_file)
    assert "Capture    new" in streams.stdout


def test_check_accepts_an_explicit_capture(streams, conf_file, tmp_path):
    make_capture(tmp_path, JUMP, name="new.jsonl",
                 header_over={"realtime": 2_000_000_000.0})
    path = make_capture(tmp_path, QUIET, name="chosen.jsonl",
                        header_over={"capture_id": "chosen"})
    run(["check", path, "--digest", "-"], streams, conf_file)
    assert "Capture    chosen" in streams.stdout


def test_check_warns_when_the_newest_capture_is_stale(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET, header_over={"realtime": 1000.0})
    run(["check", "--digest", "-"], streams, conf_file)
    assert "did not reach the daemon" in streams.stdout


def test_check_respects_stale_after(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET, header_over={"realtime": 1000.0})
    run(["check", "--digest", "-", "--stale-after", "1e12"], streams, conf_file)
    assert "did not reach the daemon" not in streams.stdout


def test_check_honours_a_custom_floor_and_ratio(streams, conf_file, tmp_path):
    make_capture(tmp_path, [(5, 5)] * 100 + [(60, 60)])
    run(["check", "--digest", "-", "--jump-floor", "50",
         "--outlier-ratio", "2"], streams, conf_file)
    assert "HARDWARE / RF" in streams.stdout


def test_check_without_any_captures(streams, conf_file):
    assert run(["check"], streams, conf_file) == 2
    assert "no captures" in streams.stderr
    assert "Press Pause/Break" in streams.stderr


def test_check_of_an_unreadable_capture(streams, conf_file, tmp_path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n")
    assert run(["check", str(bad)], streams, conf_file) == 2
    assert "bad header" in streams.stderr


def test_check_survives_an_unwritable_digest_path(streams, conf_file, tmp_path):
    make_capture(tmp_path, JUMP)
    assert run(["check", "--digest", "/nonexistent/dir/d.json"],
               streams, conf_file) == 0
    assert "could not write the digest" in streams.stderr
    assert "HARDWARE / RF" in streams.stdout      # the analysis still prints


def test_show_renders_the_full_analysis(streams, conf_file, tmp_path):
    make_capture(tmp_path, JUMP)
    assert run(["show"], streams, conf_file) == 0
    text = streams.stdout
    assert "VERDICT" in text
    assert "largest 10 reports" in text
    assert "peak / p99" in text


def test_show_json(streams, conf_file, tmp_path):
    make_capture(tmp_path, JUMP)
    assert run(["show", "--json"], streams, conf_file) == 0
    payload = json.loads(streams.stdout)
    assert payload["verdict"] == "hardware"
    assert "reports" not in payload      # bulk data stays in the capture file


def test_show_accepts_an_explicit_path_and_top(streams, conf_file, tmp_path):
    path = make_capture(tmp_path, JUMP)
    assert run(["show", path, "--top", "2"], streams, conf_file) == 0
    assert "largest 2 reports" in streams.stdout


def test_show_honours_a_custom_floor(streams, conf_file, tmp_path):
    make_capture(tmp_path, [(5, 5)] * 100 + [(60, 60)])
    run(["show", "--jump-floor", "50", "--outlier-ratio", "2"], streams, conf_file)
    assert "hardware" in streams.stdout.lower()


def test_show_without_any_captures(streams, conf_file):
    assert run(["show"], streams, conf_file) == 2
    assert "no captures" in streams.stderr


def test_show_of_an_unreadable_capture(streams, conf_file, tmp_path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text("")
    assert run(["show", str(bad)], streams, conf_file) == 2
    assert "empty file" in streams.stderr


def test_list_with_no_captures(streams, conf_file):
    assert run(["list"], streams, conf_file) == 0
    assert "no captures yet" in streams.stdout


def test_list_shows_captures_newest_first(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET, name="old.jsonl",
                 header_over={"capture_id": "old", "realtime": 100.0,
                              "note": "older one"})
    make_capture(tmp_path, JUMP, name="new.jsonl",
                 header_over={"capture_id": "new", "realtime": 2_000_000_000.0,
                              "note": "newer one"})
    assert run(["list"], streams, conf_file) == 0
    text = streams.stdout
    assert text.index("newer one") < text.index("older one")


def test_list_json(streams, conf_file, tmp_path):
    make_capture(tmp_path, QUIET)
    assert run(["list", "--json"], streams, conf_file) == 0
    payload = json.loads(streams.stdout)
    assert payload[0]["capture_id"] == "20260725-120000.000-manual"


def test_reload(streams, live_conf):
    assert run(["reload"], streams, live_conf) == 0
    assert streams.stdout.strip() == "OK reloaded"


def test_reload_without_a_daemon(streams, conf_file):
    assert run(["reload"], streams, conf_file) == 2
    assert "not found" in streams.stderr


def test_reload_reports_a_config_error(streams, conf_file, monkeypatch):
    monkeypatch.setattr(control.ControlClient, "request",
                        lambda self, line: "ERR bad config")
    assert run(["reload"], streams, conf_file) == 1
    assert "ERR bad config" in streams.stdout


def test_check_of_a_capture_without_a_trigger_time(streams, conf_file, tmp_path):
    """No realtime in the header means no age to report -- and no staleness
    warning, rather than a bogus one."""
    make_capture(tmp_path, QUIET, header_over={"realtime": None})
    assert run(["check", "--digest", "-"], streams, conf_file) == 0
    assert "did not reach the daemon" not in streams.stdout
    assert "ago)" not in streams.stdout


def test_calibrate_with_a_larger_buffer_than_configured(streams, conf_file):
    """A bigger buffer than assumed is good news: set it, but leave the batch
    window alone -- there is more margin, not less."""
    cfg = load_cfg(conf_file)
    results = [(30, False), (200, False), (9, True), (9, True), (9, True)]
    code = run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    assert code == 0
    assert "kernel_buffer_events = 256" in streams.stdout
    assert "batch_window_ms" not in streams.stdout
    assert "halve the batch window" not in streams.stdout
    assert "mouse_trap reload" in streams.stdout


def test_calibrate_marks_the_trial_that_produced_the_answer(streams, conf_file):
    """The table should show its own reasoning: which clean read set the
    lower bracket."""
    cfg = load_cfg(conf_file)
    results = [(30, False), (120, False), (9, True), (9, True), (9, True)]
    run_calibrate(cfg, streams, results, max_stall=0.05, rounds=1)
    lines = [ln for ln in streams.stdout.splitlines() if "largest clean read" in ln]
    assert len(lines) == 1                 # marked exactly once
    assert "120" in lines[0]


def test_calibrate_marks_nothing_when_there_is_no_clean_read(streams, conf_file):
    cfg = load_cfg(conf_file)
    run_calibrate(cfg, streams, [(9, True)] * 5, max_stall=0.05, rounds=1)
    assert "largest clean read" not in streams.stdout


# -- layer2 verification command --------------------------------------------

class FakeMonitor:
    def __init__(self, events=(), lines_seen=None, fail=False,
                 unparsed_samples=()):
        from mouse_trap.libinput import AccelEvent  # noqa: F401
        self._events = list(events)
        self.events = list(events)
        self.unparsed_samples = list(unparsed_samples)
        self.lines_seen = (len(events) if lines_seen is None else lines_seen)
        self.started = False
        self.stopped = False
        self.fail = fail
        self.drains = 0

    def start(self):
        if self.fail:
            from mouse_trap.libinput import LibinputUnavailable
            raise LibinputUnavailable("libinput not found")
        self.started = True

    def drain(self):
        self.drains += 1
        return 0

    def stop(self):
        self.stopped = True

    def stats(self):
        return {"lines_seen": self.lines_seen,
                "lines_parsed": len(self._events),
                "lines_unparsed": self.lines_seen - len(self._events),
                "parse_rate": (len(self._events) / self.lines_seen
                               if self.lines_seen else None)}


def accel_events(specs):
    from mouse_trap.libinput import AccelEvent
    return [(0.0, AccelEvent(offset=o, dx=dx, dy=dy, ux=ux, uy=uy))
            for (o, dx, dy, ux, uy) in specs]


def layer2_args(**kwargs):
    params = dict(seconds=0.3, raw=False)
    params.update(kwargs)
    return type("Args", (), params)()


def test_layer2_reports_a_working_parser(streams, conf_file):
    from mouse_trap import config as cm
    cfg = cm.load(conf_file)
    monitor = FakeMonitor(accel_events([(1.0, 0.36, 0.0, 1.0, 0.0),
                                        (1.001, -28.4, -17.2, -29.0, -18.0)]))
    code = cli.cmd_layer2(layer2_args(), cfg, out=streams.out, err=streams.err,
                          monitor=monitor, sleeper=lambda s: None)
    assert code == 0
    assert "Layer 2 works on this machine (2 motion events parsed)" in streams.stdout
    assert "enabled = true" in streams.stdout
    assert monitor.started and monitor.stopped
    assert monitor.drains > 0


def test_layer2_warns_when_unaccelerated_values_are_missing(streams, conf_file):
    from mouse_trap import config as cm
    cfg = cm.load(conf_file)
    monitor = FakeMonitor(accel_events([(1.0, 1.0, 2.0, None, None)]))
    cli.cmd_layer2(layer2_args(), cfg, out=streams.out, err=streams.err,
                   monitor=monitor, sleeper=lambda s: None)
    assert "does not report unaccelerated values" in streams.stdout


def test_layer2_when_the_mouse_never_moved(streams, conf_file):
    from mouse_trap import config as cm
    cfg = cm.load(conf_file)
    code = cli.cmd_layer2(layer2_args(), cm.load(conf_file), out=streams.out,
                          err=streams.err, monitor=FakeMonitor([], lines_seen=0),
                          sleeper=lambda s: None)
    assert code == 1
    assert "No output at all" in streams.stderr


def test_layer2_when_output_exists_but_nothing_parses(streams, conf_file):
    """The failure that matters: a libinput whose format we do not understand."""
    from mouse_trap import config as cm
    code = cli.cmd_layer2(layer2_args(), cm.load(conf_file), out=streams.out,
                          err=streams.err, monitor=FakeMonitor([], lines_seen=40),
                          sleeper=lambda s: None)
    assert code == 1
    assert "None of 40 lines parsed as pointer motion" in streams.stderr


def test_layer2_when_the_monitor_will_not_start(streams, conf_file):
    from mouse_trap import config as cm
    code = cli.cmd_layer2(layer2_args(), cm.load(conf_file), out=streams.out,
                          err=streams.err, monitor=FakeMonitor(fail=True),
                          sleeper=lambda s: None)
    assert code == 2
    assert "libinput not found" in streams.stderr


def test_layer2_without_libinput_installed(streams, tmp_path, monkeypatch):
    from mouse_trap import config as cm
    path = tmp_path / "c.conf"
    path.write_text("[libinput]\nbinary = definitely-not-real\n")
    code = cli.cmd_layer2(layer2_args(), cm.load(str(path)), out=streams.out,
                          err=streams.err, sleeper=lambda s: None)
    assert code == 2
    assert "not found" in streams.stderr
    assert "libinput-utils" in streams.stderr


def test_layer2_builds_a_real_monitor_when_none_is_injected(streams, tmp_path,
                                                            monkeypatch):
    """The production path: libinput present, monitor constructed from config."""
    from mouse_trap import config as cm
    from mouse_trap import libinput as li

    built = {}

    class RecordingMonitor(FakeMonitor):
        def __init__(self, device_path, clock, binary="libinput"):
            super().__init__(accel_events([(1.0, 1.0, 2.0, 1.0, 2.0)]))
            built["device"] = device_path
            built["binary"] = binary

    monkeypatch.setattr(li, "is_available", lambda binary: True)
    monkeypatch.setattr(li, "LibinputMonitor", RecordingMonitor)
    path = tmp_path / "c.conf"
    path.write_text("[device]\npath = /dev/input/by-id/test-mouse\n")
    code = cli.cmd_layer2(layer2_args(), cm.load(str(path)), out=streams.out,
                          err=streams.err, sleeper=lambda s: None)
    assert code == 0
    assert built["device"] == "/dev/input/by-id/test-mouse"
    assert built["binary"] == "libinput"


def test_layer2_fails_on_a_poor_parse_rate_and_shows_the_lines(streams, conf_file):
    """The real-world failure: thousands of motion lines, one parsed. That is
    a parser that does not match this libinput build, and it must say so
    rather than declaring success."""
    from mouse_trap import config as cm
    monitor = FakeMonitor(
        accel_events([(0.0, 0.30, 0.0, 1.0, 0.0)]),
        lines_seen=2424,
        unparsed_samples=[" event3   POINTER_MOTION   +0.007s\t  0.30/  0.00"])
    code = cli.cmd_layer2(layer2_args(), cm.load(conf_file), out=streams.out,
                          err=streams.err, monitor=monitor,
                          sleeper=lambda s: None)
    assert code == 1
    assert "Only 1 of 2424 lines parsed" in streams.stderr
    assert "nearly all of them should have" in streams.stderr
    assert "POINTER_MOTION" in streams.stdout      # the sample is shown
    assert "Layer 2 works on this machine" not in streams.stdout


def test_layer2_raw_shows_unparsed_lines_even_when_healthy(streams, conf_file):
    from mouse_trap import config as cm
    monitor = FakeMonitor(accel_events([(1.0, 1.0, 2.0, 1.0, 2.0)]),
                          lines_seen=1,
                          unparsed_samples=["-event2  DEVICE_ADDED  Mouse"])
    cli.cmd_layer2(layer2_args(raw=True), cm.load(conf_file), out=streams.out,
                   err=streams.err, monitor=monitor, sleeper=lambda s: None)
    assert "DEVICE_ADDED" in streams.stdout


@pytest.mark.parametrize("stats,expected", [
    (None, "unknown"),
    ({"running": False, "enabled": False}, "disabled"),
    ({"running": False}, "enabled but not running"),
    ({"running": True, "held_events": 1200, "parse_rate": 0.999},
     "running (1200 events held, 99.9% of lines parsed)"),
    ({"running": True, "held_events": 5}, "running (5 events held)"),
])
def test_format_layer2(stats, expected):
    assert expected in cli.format_layer2(stats)


def test_status_always_states_the_layer2_situation(streams, live_conf):
    """Its absence from the status output is what hid a broken enable path."""
    run(["status"], streams, live_conf)
    assert "layer 2      :" in streams.stdout


def test_report_says_so_when_the_histogram_is_unreadable(streams, conf_file,
                                                         tmp_path, monkeypatch):
    """An unreadable histogram loads as empty, which would render as 'no data
    collected' -- the opposite of the truth."""
    hist_path = tmp_path / "unreadable.json"
    Histogram().save(str(hist_path))
    monkeypatch.setattr(cli.os, "access", lambda path, mode: False)
    assert run(["report", "--path", str(hist_path)], streams, conf_file) == 2
    assert "permission denied" in streams.stderr
    assert "chmod 0644" in streams.stderr
    assert "learn-mode report" not in streams.stdout
