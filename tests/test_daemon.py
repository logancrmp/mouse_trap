"""Daemon state machine: drain path, gating, captures, coverage (DOCUMENTATION.md §4)."""

from __future__ import annotations

import json
import os

import pytest
from conftest import (BASE_SEC, motion, motion_stream, rel, syn_dropped,
                      syn_report)

from mouse_trap import daemon as dm
from mouse_trap import evdev as ev
from mouse_trap.clock import FakeClock
from mouse_trap.games import RULE_EXE_SUFFIX, FakeProcessScanner, Match, ScanResult
from mouse_trap.histogram import Histogram


class Harness:
    """A daemon wired entirely to fakes."""

    def __init__(self, config, chunks=None, present=True, scans=None):
        self.clock = FakeClock()
        self.source = ev.FakeEventSource(chunks or [], present=present)
        self.scanner = FakeProcessScanner(scans)
        self.ready: dict[int, bool] = {}
        self.daemon = dm.Daemon(
            config,
            clock=self.clock,
            source_factory=lambda path: self.source,
            scanner=self.scanner,
            poller_factory=lambda: dm.FakePoller(self.ready),
            context_provider=lambda: {"fake": True},
        )

    def open_device(self):
        self.daemon._try_open_device(self.clock.monotonic())
        self.ready[self.source.fileno()] = True
        return self.daemon

    def feed(self, *chunks):
        self.source.chunks.extend(chunks)
        self.ready[self.source.fileno()] = True


def game_scan(name="Wow.exe"):
    return ScanResult(matches=[Match(1234, name, None, RULE_EXE_SUFFIX)])


@pytest.fixture
def harness(cfg):
    return Harness(cfg)


# -- construction -----------------------------------------------------------

def test_daemon_starts_active_with_a_preallocated_ring(harness, cfg):
    daemon = harness.daemon
    assert daemon.state == dm.STATE_ACTIVE
    assert daemon.ring.capacity == cfg.capture.ring_capacity_events
    assert daemon.ring.nbytes == cfg.capture.ring_capacity_events * 24
    assert daemon.evaluator.active is False   # learn mode: thresholds inert


def test_learn_mode_keeps_thresholds_inert_even_when_enabled(tmp_path):
    from mouse_trap import config as cm
    cfg = cm.parse_string(f"""
[capture]
mode = learn
output_dir = {tmp_path}
[threshold]
enabled = true
single_report_delta = 10
""")
    assert Harness(cfg).daemon.evaluator.active is False


def test_watch_mode_activates_thresholds(watch_cfg):
    assert Harness(watch_cfg).daemon.evaluator.active is True


# -- drain path -------------------------------------------------------------

def test_drain_records_reports_ring_and_histogram(harness):
    harness.open_device()
    harness.feed(motion_stream([(1, 2), (3, 4)]))
    assert harness.daemon.drain_once() == 6
    assert len(harness.daemon.ring) == 6
    assert harness.daemon.histogram.reports == 2
    assert harness.daemon.events_seen == 6
    assert harness.daemon.drains == 1


def test_drain_with_nothing_available(harness):
    harness.open_device()
    assert harness.daemon.drain_once() == 0
    assert harness.daemon.drains == 0


def test_drain_carries_an_unterminated_report_between_drains(harness):
    harness.open_device()
    harness.feed(rel(ev.REL_X, 40, 0) + rel(ev.REL_Y, 50, 0))
    harness.daemon.drain_once()
    assert harness.daemon.histogram.reports == 0
    assert (harness.daemon._carry_dx, harness.daemon._carry_dy) == (40, 50)
    harness.feed(syn_report(0))
    harness.daemon.drain_once()
    assert harness.daemon.histogram.reports == 1
    assert harness.daemon.histogram.max_abs_dx == 40


def test_wake_to_drain_latency_is_measured_from_the_poll_wakeup(harness):
    """The figure that detects a scheduling stall: how long the kernel sat
    holding events we had not yet collected."""
    harness.open_device()
    woke = harness.clock.monotonic()
    harness.clock.advance(0.012)          # batch window + any scheduling delay
    harness.feed(motion(1, 1, 0))
    harness.daemon.drain_once(woke)
    assert harness.daemon.histogram.max_wake_to_drain_us == pytest.approx(
        12000, abs=2)


def test_an_idle_mouse_does_not_inflate_the_stall_histogram(harness):
    """Time between drains is not the metric: leaving the mouse alone for a
    minute must not be recorded as a minute of latency."""
    harness.open_device()
    harness.feed(motion(1, 1, 0))
    harness.daemon.drain_once(harness.clock.monotonic())
    harness.clock.advance(60.0)           # hand off the mouse
    woke = harness.clock.monotonic()
    harness.clock.advance(0.010)
    harness.feed(motion(1, 1, 1000))
    harness.daemon.drain_once(woke)
    assert harness.daemon.histogram.max_wake_to_drain_us == pytest.approx(
        10000, abs=2)


def test_drain_without_a_wake_stamp_records_no_latency(harness):
    harness.open_device()
    harness.feed(motion(1, 1, 0))
    harness.daemon.drain_once()
    assert harness.daemon.histogram.drains == 1
    assert sum(harness.daemon.histogram.wake_to_drain_us) == 0


def test_step_measures_wake_to_drain_across_the_batch_window(harness):
    """End to end: the window the daemon deliberately waits is counted as
    latency, because it is time the kernel spent holding our events."""
    harness.open_device()
    harness.feed(motion_stream([(1, 1)] * 2))
    harness.daemon.window.window_ms = 8.0
    harness.daemon.step()
    assert harness.daemon.histogram.max_wake_to_drain_us == pytest.approx(
        8000, abs=100)


def test_drain_updates_the_adaptive_window(cfg):
    harness = Harness(cfg)
    harness.open_device()
    big = motion_stream([(1, 1)] * 60)      # 180 events > 60% of 128
    harness.feed(big)
    harness.daemon.drain_once()
    assert harness.daemon.window.window_ms == 5.0
    assert harness.daemon.window.max_events_per_drain == 180


def test_syn_dropped_is_counted_and_resynced(harness):
    harness.open_device()
    harness.feed(motion(1, 1, 0) + syn_dropped(100)
                 + rel(ev.REL_X, 9999, 110) + syn_report(120)
                 + motion(2, 2, 130))
    kept = harness.daemon.drain_once()
    assert harness.daemon.syn_dropped == 1
    assert harness.daemon.histogram.syn_dropped == 1
    assert len(harness.daemon.syn_dropped_times) == 1
    assert kept == 6                      # the two good reports survive
    assert harness.daemon.histogram.max_abs_dx == 2   # garbage never counted


def test_syn_dropped_spanning_two_drains(harness):
    harness.open_device()
    harness.feed(motion(1, 1, 0) + syn_dropped(100) + rel(ev.REL_X, 9999, 110))
    harness.daemon.drain_once()
    assert harness.daemon._resync_pending is True
    harness.feed(rel(ev.REL_Y, 8888, 120) + syn_report(130) + motion(3, 3, 140))
    harness.daemon.drain_once()
    assert harness.daemon._resync_pending is False
    assert harness.daemon.histogram.max_abs_dx == 3
    assert harness.daemon.histogram.max_abs_dy == 3


def test_drain_where_everything_is_dropped_yields_no_events(harness):
    harness.open_device()
    harness.feed(syn_dropped(0) + rel(ev.REL_X, 5, 1))
    assert harness.daemon.drain_once() == 0
    assert len(harness.daemon.ring) == 0


def test_device_gone_mid_drain_is_survived(harness):
    harness.open_device()
    harness.feed(motion(1, 1, 0))
    harness.source.chunks.append(ev.DeviceGone("unplugged"))
    harness.daemon.drain_once()
    assert harness.daemon.disconnects == 1
    assert harness.daemon.source.is_open is False


# -- device lifecycle -------------------------------------------------------

def test_absent_device_at_startup_is_not_fatal(cfg):
    harness = Harness(cfg, present=False)
    harness.daemon.step()
    assert harness.daemon.source.is_open is False
    assert harness.daemon.state == dm.STATE_ACTIVE
    assert harness.daemon.absent_seconds >= 0


def test_reconnect_backoff_grows_then_caps(cfg):
    harness = Harness(cfg, present=False)
    daemon, clock = harness.daemon, harness.clock
    delays = []
    for _ in range(12):
        clock.advance(60)
        daemon._try_open_device(clock.monotonic())
        delays.append(daemon.reconnect_backoff_ms)
    assert delays[0] == 1000        # 500 doubled on the first failure
    assert delays[-1] == cfg.device.reconnect_backoff_max_ms
    assert delays == sorted(delays)


def test_reconnect_is_not_attempted_before_the_backoff_expires(cfg):
    harness = Harness(cfg, present=False)
    daemon, clock = harness.daemon, harness.clock
    daemon._try_open_device(clock.monotonic())
    attempts = harness.source.open_calls
    daemon._try_open_device(clock.monotonic())      # too soon
    assert harness.source.open_calls == attempts


def test_reconnect_after_the_device_returns(cfg):
    harness = Harness(cfg, present=False)
    daemon, clock = harness.daemon, harness.clock
    daemon._try_open_device(clock.monotonic())
    harness.source.present = True
    clock.advance(10)
    assert daemon._try_open_device(clock.monotonic()) is True
    assert daemon.connects == 1
    assert daemon.reconnect_backoff_ms == cfg.device.reconnect_backoff_min_ms


def test_already_open_device_short_circuits(harness):
    harness.open_device()
    calls = harness.source.open_calls
    assert harness.daemon._try_open_device(harness.clock.monotonic()) is True
    assert harness.source.open_calls == calls


# -- game gating ------------------------------------------------------------

def test_game_detection_pauses_and_closes_the_fd(cfg):
    harness = Harness(cfg, scans=[game_scan()])
    harness.open_device()
    harness.daemon._scan_processes(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_PAUSED
    assert harness.daemon.source.is_open is False
    assert harness.daemon.game_names == ["Wow.exe"]


def test_game_exit_resumes(cfg):
    harness = Harness(cfg, scans=[game_scan(), ScanResult()])
    harness.open_device()
    harness.daemon._scan_processes(harness.clock.monotonic())
    harness.clock.advance(10)
    harness.daemon._scan_processes(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_ACTIVE
    assert harness.daemon.game_names == []


def test_scan_is_edge_triggered(cfg):
    harness = Harness(cfg, scans=[game_scan(), game_scan()])
    harness.open_device()
    daemon = harness.daemon
    daemon._scan_processes(harness.clock.monotonic())
    closes = harness.source.close_calls
    harness.clock.advance(10)
    daemon._scan_processes(harness.clock.monotonic())
    assert harness.source.close_calls == closes   # no repeated close


def test_disabled_game_detection_never_pauses(tmp_path):
    from mouse_trap import config as cm
    cfg = cm.parse_string(f"[capture]\noutput_dir = {tmp_path}\n"
                          f"[games]\nenabled = false\n")
    harness = Harness(cfg, scans=[game_scan()])
    harness.open_device()
    harness.daemon._scan_processes(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_ACTIVE


def test_paused_daemon_does_not_reopen_the_device(cfg):
    harness = Harness(cfg, scans=[game_scan()])
    harness.open_device()
    harness.daemon._scan_processes(harness.clock.monotonic())
    harness.daemon.step()
    assert harness.daemon.source.is_open is False


def test_step_in_paused_state_only_polls_control(cfg):
    harness = Harness(cfg, scans=[game_scan()])
    harness.open_device()
    harness.daemon._scan_processes(harness.clock.monotonic())
    harness.clock.advance(10)
    harness.daemon.step()
    assert harness.scanner.calls >= 2      # scanning continues while paused


# -- manual override --------------------------------------------------------

def test_manual_pause_and_resume(harness):
    harness.open_device()
    ok, detail = harness.daemon.pause(None)
    assert ok and harness.daemon.state == dm.STATE_PAUSED
    assert harness.daemon.source.is_open is False
    ok, detail = harness.daemon.resume()
    assert ok and detail == "resumed"
    assert harness.daemon.state == dm.STATE_ACTIVE


def test_manual_pause_expires(harness):
    harness.open_device()
    harness.daemon.pause(30)
    harness.clock.advance(29)
    harness.daemon._expire_manual_pause(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_PAUSED
    harness.clock.advance(2)
    harness.daemon._expire_manual_pause(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_ACTIVE
    assert harness.daemon.manual_pause_until is None


def test_indefinite_manual_pause_never_expires(harness):
    harness.daemon.pause(None)
    harness.clock.advance(100000)
    harness.daemon._expire_manual_pause(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_PAUSED


def test_manual_pause_survives_a_scan_that_finds_no_game(cfg):
    harness = Harness(cfg, scans=[ScanResult()])
    harness.open_device()
    harness.daemon.pause(None)
    harness.clock.advance(10)
    harness.daemon._scan_processes(harness.clock.monotonic())
    assert harness.daemon.state == dm.STATE_PAUSED


# -- captures ---------------------------------------------------------------

def test_manual_trigger_writes_a_capture_with_the_preceding_events(harness, cfg):
    harness.open_device()
    harness.feed(motion_stream([(2, 3)] * 5))
    harness.daemon.drain_once()
    ok, capture_id = harness.daemon.trigger("cursor jumped")
    assert ok and capture_id.endswith("-manual")
    harness.clock.advance(cfg.capture.post_capture_seconds + 0.1)
    assert harness.daemon._finish_capture_if_due(harness.clock.monotonic()) == capture_id

    path = os.path.join(cfg.captures_dir, capture_id + ".jsonl")
    with open(path) as handle:
        header = json.loads(handle.readline())
        events = [json.loads(line) for line in handle]
    assert header["trigger_kind"] == "manual"
    assert header["note"] == "cursor jumped"
    assert header["trigger"] is None          # manual: no threshold tripped
    assert header["state"] == "active"
    assert header["context"] == {"fake": True}
    assert header["self_stats"]["drains"] == 1
    assert len(events) == 15


def test_capture_is_not_written_before_the_post_window_elapses(harness):
    harness.open_device()
    harness.daemon.trigger("")
    assert harness.daemon._finish_capture_if_due(harness.clock.monotonic()) is None
    assert harness.daemon._pending_capture is not None


def test_capture_includes_post_trigger_events(harness, cfg):
    harness.open_device()
    harness.daemon.trigger("")
    harness.feed(motion_stream([(1, 1)] * 3))
    harness.daemon.drain_once()
    harness.clock.advance(cfg.capture.post_capture_seconds + 0.1)
    capture_id = harness.daemon._finish_capture_if_due(harness.clock.monotonic())
    with open(os.path.join(cfg.captures_dir, capture_id + ".jsonl")) as handle:
        handle.readline()
        assert len([line for line in handle]) == 9


def test_second_trigger_while_one_is_pending_is_refused(harness):
    harness.daemon.trigger("first")
    ok, detail = harness.daemon.trigger("second")
    assert ok and detail == "capture already in progress"


def test_trigger_is_debounced(harness, cfg):
    harness.open_device()
    harness.daemon.trigger("")
    harness.clock.advance(cfg.capture.post_capture_seconds + 0.1)
    harness.daemon._finish_capture_if_due(harness.clock.monotonic())
    ok, detail = harness.daemon.trigger("")
    assert ok and detail == "debounced"
    assert harness.daemon.captures.rejected_debounce == 1


def test_trigger_respects_the_hourly_rate_limit(harness, cfg):
    harness.open_device()
    for _ in range(cfg.capture.max_captures_per_hour):
        harness.clock.advance(30)
        harness.daemon.trigger("")
        harness.clock.advance(cfg.capture.post_capture_seconds + 0.1)
        harness.daemon._finish_capture_if_due(harness.clock.monotonic())
    harness.clock.advance(30)
    ok, detail = harness.daemon.trigger("")
    assert ok and detail == "rate_limited"
    assert harness.daemon.captures.rejected_rate_limit == 1


def test_auto_trigger_fires_on_a_huge_delta(watch_cfg):
    harness = Harness(watch_cfg)
    harness.open_device()
    harness.feed(motion_stream([(1, 1), (-9000, -9000), (1, 1)]))
    harness.daemon.drain_once()
    assert harness.daemon._pending_capture is not None
    assert harness.daemon._pending_capture["kind"] == "auto"
    harness.daemon._finish_capture_if_due(harness.clock.monotonic())

    path = os.path.join(watch_cfg.captures_dir,
                        os.listdir(watch_cfg.captures_dir)[0])
    with open(path) as handle:
        header = json.loads(handle.readline())
    assert header["trigger"]["kind"] == "single_report"
    assert header["trigger"]["dx"] == -9000
    assert header["batch"]["max_abs_dx"] == 9000
    assert header["batch"]["reports"] == 3


def test_auto_trigger_records_the_preceding_gap(watch_cfg):
    """A dropout shows as a long gap immediately before the spike (DOCUMENTATION.md §10)."""
    harness = Harness(watch_cfg)
    harness.open_device()
    harness.feed(motion(1, 1, 0) + motion(-9000, -9000, 40_000))
    harness.daemon.drain_once()
    assert harness.daemon._pending_capture["trigger"]["details"]["gap_us"] == 40_000


def test_capture_write_failure_is_logged_not_fatal(harness, cfg, monkeypatch):
    harness.open_device()
    harness.daemon.trigger("")
    monkeypatch.setattr(harness.daemon.captures, "write", lambda **kw: None)
    harness.clock.advance(cfg.capture.post_capture_seconds + 0.1)
    assert harness.daemon._finish_capture_if_due(harness.clock.monotonic()) is None


def test_captures_use_the_configured_pre_window(harness, cfg):
    harness.open_device()
    # events an hour older than the trigger must not be included
    old = motion_stream([(1, 1)] * 2, sec=BASE_SEC - 3600)
    harness.feed(old + motion_stream([(2, 2)] * 2, sec=BASE_SEC))
    harness.daemon.drain_once()
    harness.clock._real = BASE_SEC + 0.001
    harness.daemon.trigger("")
    harness.clock.advance(cfg.capture.post_capture_seconds + 0.1)
    capture_id = harness.daemon._finish_capture_if_due(harness.clock.monotonic())
    with open(os.path.join(cfg.captures_dir, capture_id + ".jsonl")) as handle:
        handle.readline()
        events = [json.loads(line) for line in handle]
    assert len(events) == 6      # only the recent reports


# -- coverage accounting -------------------------------------------------

def test_coverage_accounts_for_every_second(cfg):
    harness = Harness(cfg, present=False, scans=[ScanResult(), game_scan(),
                                                 ScanResult()])
    daemon, clock = harness.daemon, harness.clock

    clock.advance(10)                    # device absent
    daemon._account()
    harness.source.present = True
    clock.advance(0)
    daemon._try_open_device(clock.monotonic())

    clock.advance(20)                    # active
    daemon._account()
    daemon._scan_processes(clock.monotonic())     # no game yet
    daemon._scan_processes(clock.monotonic())     # game -> paused
    clock.advance(30)                    # paused
    daemon._account()

    assert daemon.absent_seconds == pytest.approx(10, abs=0.01)
    assert daemon.active_seconds == pytest.approx(20, abs=0.01)
    assert daemon.paused_seconds == pytest.approx(30, abs=0.01)
    assert daemon.coverage == pytest.approx(20 / 60, abs=0.001)


def test_coverage_of_a_fresh_daemon_is_zero(harness):
    assert harness.daemon.coverage == 0.0


def test_status_reports_honest_coverage(harness):
    harness.open_device()
    harness.clock.advance(5)
    status = harness.daemon.status()
    assert status["coverage"] == 1.0
    assert status["active_seconds"] == 5.0
    assert status["state"] == "active"
    assert status["device_open"] is True
    assert status["ring_capacity"] == harness.daemon.ring.capacity
    assert set(status) >= {"state", "mode", "device", "uptime_seconds",
                           "coverage", "games", "reports", "threshold",
                           "captures", "self"}
    assert status["self"]["kernel_buffer_events"] == 128


def test_status_shows_a_pending_capture(harness):
    harness.daemon.trigger("x")
    assert harness.daemon.status()["capture_pending"] is not None


# -- the loop --------------------------------------------------------------

def test_step_drains_when_evdev_is_ready(harness):
    harness.open_device()
    harness.feed(motion_stream([(1, 1)] * 2))
    harness.daemon.step()
    assert harness.daemon.histogram.reports == 2
    assert harness.clock.sleeps      # the batch window was honoured


def test_step_does_not_drain_when_nothing_is_ready(harness):
    harness.open_device()
    harness.ready[harness.source.fileno()] = False
    harness.daemon.step()
    assert harness.daemon.drains == 0


def test_step_runs_the_scan_when_due(harness, cfg):
    harness.open_device()
    harness.daemon.step()
    calls = harness.scanner.calls
    harness.clock.advance(cfg.games.scan_interval_seconds + 1)
    harness.daemon.step()
    assert harness.scanner.calls == calls + 1


def test_step_flushes_the_histogram_when_due(harness, cfg):
    harness.open_device()
    harness.clock.advance(cfg.logging.histogram_flush_seconds + 1)
    harness.daemon.step()
    assert os.path.exists(cfg.histogram_path)


def test_timeout_is_the_nearest_deadline(harness):
    harness.open_device()
    daemon, clock = harness.daemon, harness.clock
    daemon.next_scan_mono = clock.monotonic() + 3
    daemon.next_flush_mono = clock.monotonic() + 100
    assert daemon._timeout_ms(clock.monotonic()) == pytest.approx(3000)
    daemon.trigger("x")
    assert daemon._timeout_ms(clock.monotonic()) <= 2000


def test_timeout_includes_the_reconnect_deadline(cfg):
    harness = Harness(cfg, present=False)
    daemon, clock = harness.daemon, harness.clock
    daemon._try_open_device(clock.monotonic())
    daemon.next_scan_mono = clock.monotonic() + 100
    daemon.next_flush_mono = clock.monotonic() + 100
    assert daemon._timeout_ms(clock.monotonic()) == pytest.approx(1000)


def test_timeout_includes_a_timed_manual_pause(harness):
    harness.open_device()
    daemon, clock = harness.daemon, harness.clock
    daemon.next_scan_mono = clock.monotonic() + 100
    daemon.next_flush_mono = clock.monotonic() + 100
    daemon.pause(4)
    assert daemon._timeout_ms(clock.monotonic()) == pytest.approx(4000)


def test_timeout_is_never_negative(harness):
    harness.open_device()
    harness.daemon.next_scan_mono = harness.clock.monotonic() - 50
    assert harness.daemon._timeout_ms(harness.clock.monotonic()) == 0.0


def test_run_executes_a_bounded_number_of_steps(harness, cfg):
    harness.open_device()
    harness.feed(motion_stream([(1, 1)]))
    harness.daemon.run(max_steps=3, install_signals=False)
    assert harness.daemon.running is False
    assert os.path.exists(cfg.histogram_path)     # flushed on shutdown


def test_run_stops_when_running_is_cleared(harness):
    daemon = harness.daemon
    original = daemon.step

    def stopping_step():
        original()
        daemon.running = False
    daemon.step = stopping_step
    daemon.run(install_signals=False)
    assert daemon.running is False


def test_shutdown_is_idempotent(harness):
    harness.open_device()
    harness.daemon.shutdown()
    harness.daemon.shutdown()
    assert harness.daemon.source.is_open is False


# -- persistence and reload -------------------------------------------------

def test_histogram_is_loaded_and_continued_across_restarts(cfg):
    first = Harness(cfg)
    first.open_device()
    first.feed(motion_stream([(1, 1)] * 4))
    first.daemon.drain_once()
    first.daemon.flush_histogram()

    second = Harness(cfg)
    second.daemon.load_histogram()
    assert second.daemon.histogram.reports == 4


def test_flush_failure_is_not_fatal(harness, monkeypatch):
    monkeypatch.setattr(Histogram, "save",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    assert harness.daemon.flush_histogram() is False


def test_reload_picks_up_new_thresholds(harness, cfg, tmp_path):
    path = cfg.source_path
    with open(path, "w") as handle:
        handle.write(f"""
[capture]
mode = watch
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
[threshold]
enabled = true
single_report_delta = 250
window_displacement = 900
[timing]
batch_window_ms = 3
""")
    ok, detail = harness.daemon.reload()
    assert ok
    assert harness.daemon.evaluator.active is True
    assert harness.daemon.evaluator.single_report_delta == 250
    assert harness.daemon.window.window_ms == 3.0
    assert "mode learn -> watch" in detail
    assert harness.daemon.reloads == 1


def test_reload_reports_a_ring_capacity_change_as_needing_a_restart(harness, cfg,
                                                                    tmp_path):
    with open(cfg.source_path, "w") as handle:
        handle.write(f"[capture]\noutput_dir = {tmp_path}\n"
                     f"ring_capacity_events = 65536\n")
    ok, detail = harness.daemon.reload()
    assert ok and "restart" in detail
    assert harness.daemon.ring.capacity == 4096


def test_reload_of_a_missing_file_falls_back_to_defaults(harness, cfg):
    os.path.exists(cfg.source_path) and os.unlink(cfg.source_path)
    ok, detail = harness.daemon.reload()
    assert ok and "not found" in detail


def test_reload_rebuilds_the_process_scanner(cfg, tmp_path):
    from mouse_trap.games import ProcessScanner
    harness = Harness(cfg)
    harness.daemon.scanner = ProcessScanner(cfg.games, proc_root=str(tmp_path))
    with open(cfg.source_path, "w") as handle:
        handle.write(f"[capture]\noutput_dir = {tmp_path}\n"
                     f"[games]\nmatch_exe_suffix = .bin\n")
    harness.daemon.reload()
    assert harness.daemon.scanner.config.match_exe_suffix == ".bin"
    assert harness.daemon.scanner.proc_root == str(tmp_path)


# -- start-up wiring --------------------------------------------------------

def test_start_logs_warnings_and_locks_memory(harness, monkeypatch):
    monkeypatch.setattr(ev, "try_mlockall", lambda *a, **k: (True, "mlockall ok"))
    harness.daemon.start()
    assert harness.daemon.mlock_ok is True


def test_lock_memory_failure_is_a_warning(harness, monkeypatch):
    monkeypatch.setattr(ev, "try_mlockall", lambda *a, **k: (False, "denied"))
    ok, message = harness.daemon.lock_memory()
    assert ok is False and message == "denied"


def test_start_brings_up_the_control_server(cfg, tmp_path):
    from mouse_trap.control import ControlServer
    harness = Harness(cfg)
    server = ControlServer(str(tmp_path / "control"), harness.daemon, group=None)
    harness.daemon.control = server
    harness.daemon.start()
    try:
        assert server.sock is not None
        harness.daemon.step()          # registers and polls the control fd
    finally:
        harness.daemon.shutdown()
    assert server.sock is None


def test_control_requests_reach_the_daemon(cfg, tmp_path):
    from mouse_trap.control import ControlClient, ControlServer
    import threading
    harness = Harness(cfg)
    server = ControlServer(str(tmp_path / "control"), harness.daemon, group=None)
    server.start()
    harness.daemon.control = server
    try:
        replies = []
        thread = threading.Thread(
            target=lambda: replies.append(ControlClient(server.path).request("PING")))
        thread.start()
        while not replies:
            server.service()
        thread.join(timeout=2)
        assert replies == ["PONG"]
    finally:
        server.close()


def test_build_daemon_wires_a_control_server(cfg):
    daemon = dm.build_daemon(cfg)
    assert daemon.control is not None
    assert daemon.control.path == cfg.control.socket_path


def test_ensure_directories(cfg):
    assert dm.ensure_directories(cfg) == []
    assert os.path.isdir(cfg.captures_dir)


def test_ensure_directories_reports_problems(cfg, monkeypatch):
    monkeypatch.setattr(dm.os, "makedirs",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("nope")))
    problems = dm.ensure_directories(cfg)
    assert len(problems) == 2


def test_select_poller_round_trip(tmp_path):
    import select
    read_fd, write_fd = os.pipe()
    try:
        poller = dm.SelectPoller()
        poller.register(read_fd, select.POLLIN)
        assert poller.poll(0) == []
        os.write(write_fd, b"x")
        assert poller.poll(0)[0][0] == read_fd
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_default_context_provider_shape(cfg, monkeypatch):
    harness = Harness(cfg)
    monkeypatch.setattr(dm, "read_kernel_log", lambda limit: ["kernel line"])
    monkeypatch.setattr(dm, "read_usb_state", lambda: {"speed": "12"})
    context = harness.daemon._default_context()
    assert context["kernel_log"] == ["kernel line"]
    assert context["usb"] == {"speed": "12"}
    assert context["device_path"] == cfg.device.path
    assert context["mode"] == "learn"


# -- control servicing inside the loop --------------------------------------

class SpyControl:
    """A control server stand-in that only records that it was serviced."""

    def __init__(self, fd=1001):
        self.sock = object()
        self._fd = fd
        self.services = 0
        self.closed = False

    def fileno(self):
        return self._fd

    def service(self, max_connections=8):
        self.services += 1
        return 0

    def close(self):
        self.closed = True


def test_step_services_control_when_only_control_is_ready(harness):
    control = SpyControl()
    harness.daemon.control = control
    harness.ready[control.fileno()] = True
    harness.daemon.step()
    assert control.services == 1


def test_step_services_control_again_around_the_batch_window(harness):
    """The batch window must not delay a control request by 10 ms (DOCUMENTATION.md §9)."""
    control = SpyControl()
    harness.daemon.control = control
    harness.open_device()
    harness.feed(motion(1, 1, 0))
    harness.ready[control.fileno()] = True
    harness.daemon.step()
    assert control.services == 2      # before the window, and again after it
    assert harness.daemon.histogram.reports == 1


def test_shutdown_closes_the_control_server(harness):
    control = SpyControl()
    harness.daemon.control = control
    harness.daemon.shutdown()
    assert control.closed is True


def test_zero_batch_window_skips_the_sleep(harness):
    harness.open_device()
    harness.daemon.window.window_ms = 0.0
    harness.feed(motion(1, 1, 0))
    harness.daemon.step()
    assert harness.clock.sleeps == []
    assert harness.daemon.histogram.reports == 1


def test_set_state_to_the_current_state_is_a_no_op(harness):
    harness.open_device()
    closes = harness.source.close_calls
    harness.daemon._set_state(dm.STATE_ACTIVE, "already active")
    assert harness.source.close_calls == closes


def test_watch_mode_below_threshold_does_not_arm_a_capture(watch_cfg):
    harness = Harness(watch_cfg)
    harness.open_device()
    harness.feed(motion_stream([(3, 4)] * 5))
    harness.daemon.drain_once()
    assert harness.daemon._pending_capture is None


# -- Layer 2 integration ----------------------------------------------------

class FakeLayer2:
    """Stands in for the libinput subprocess monitor."""

    def __init__(self, fd=2002, entries=None, fail=False):
        self._fd = fd
        self.entries = entries or []
        self.fail = fail
        self.running = False
        self.drains = 0
        self.stops = 0

    def start(self):
        if self.fail:
            from mouse_trap.libinput import LibinputUnavailable
            raise LibinputUnavailable("libinput not found")
        self.running = True

    def stop(self):
        self.stops += 1
        self.running = False

    def fileno(self):
        return self._fd if self.running else None

    def drain(self):
        self.drains += 1
        return len(self.entries)

    def snapshot_since(self, realtime):
        return list(self.entries)

    def stats(self):
        return {"running": self.running, "held_events": len(self.entries)}


def layer2_cfg(tmp_path, **extra):
    from mouse_trap import config as cm
    body = f"""
[capture]
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
post_capture_seconds = 0.0
[libinput]
enabled = true
[control]
socket_path = {tmp_path / 'control.sock'}
socket_group =
[device]
path = {tmp_path / 'fake-event-mouse'}
"""
    return cm.parse_string(body, source_path=str(tmp_path / "conf"))


def test_layer2_is_absent_when_disabled(harness):
    assert harness.daemon.layer2 is None
    assert harness.daemon.status()["self"]["layer2"]["enabled"] is False


def test_layer2_is_constructed_when_enabled(tmp_path):
    harness = Harness(layer2_cfg(tmp_path))
    assert harness.daemon.layer2 is not None
    assert harness.daemon.layer2.device_path == str(tmp_path / "fake-event-mouse")


def test_layer2_starts_with_the_device_and_stops_with_it(tmp_path):
    harness = Harness(layer2_cfg(tmp_path))
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    harness.open_device()
    assert fake.running is True
    harness.daemon._close_device()
    assert fake.running is False
    assert fake.stops >= 1


def test_layer2_is_dropped_when_libinput_is_unavailable(tmp_path):
    """Layer 2 failing must not take Layer 1 with it."""
    harness = Harness(layer2_cfg(tmp_path))
    harness.daemon.layer2 = FakeLayer2(fail=True)
    harness.open_device()
    assert harness.daemon.layer2 is None
    assert harness.daemon.source.is_open is True     # Layer 1 unaffected


def test_step_drains_layer2_when_its_pipe_is_ready(tmp_path):
    harness = Harness(layer2_cfg(tmp_path))
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    harness.open_device()
    harness.ready[fake.fileno()] = True
    harness.daemon.step()
    assert fake.drains == 1


def test_step_does_not_drain_layer2_when_idle(tmp_path):
    harness = Harness(layer2_cfg(tmp_path))
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    harness.open_device()
    harness.ready[fake.fileno()] = False
    harness.daemon.step()
    assert fake.drains == 0


def test_captures_include_layer2_events_and_a_summary(tmp_path):
    cfg = layer2_cfg(tmp_path)
    harness = Harness(cfg)
    entries = [{"li": 1, "us": 10, "dx": 1.0, "dy": 0.0},
               {"li": 1, "us": 20, "dx": -40.0, "dy": -30.0}]
    harness.daemon.layer2 = FakeLayer2(entries=entries)
    harness.open_device()
    harness.feed(motion_stream([(2, 2)] * 3))
    harness.daemon.drain_once()
    ok, capture_id = harness.daemon.trigger("with layer 2")
    assert ok
    harness.daemon._finish_capture_if_due(harness.clock.monotonic())

    with open(os.path.join(cfg.captures_dir, capture_id + ".jsonl")) as handle:
        header = json.loads(handle.readline())
        lines = [json.loads(line) for line in handle]
    assert header["layer2"]["events"] == 2
    assert header["layer2"]["peak_displacement"] == 50.0
    assert [line for line in lines if line.get("li")] == entries


def test_status_reports_layer2(tmp_path):
    harness = Harness(layer2_cfg(tmp_path))
    harness.daemon.layer2 = FakeLayer2(entries=[{"li": 1}])
    harness.open_device()
    stats = harness.daemon.status()["self"]["layer2"]
    assert stats["running"] is True
    assert stats["held_events"] == 1


def test_shutdown_stops_layer2(tmp_path):
    harness = Harness(layer2_cfg(tmp_path))
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    harness.open_device()
    harness.daemon.shutdown()
    assert fake.running is False


def test_step_skips_layer2_polling_when_its_pipe_is_gone(tmp_path):
    """A monitor that has stopped exposes no fd; the loop must cope."""
    harness = Harness(layer2_cfg(tmp_path))
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    harness.open_device()
    fake.running = False                 # subprocess died between iterations
    harness.daemon.step()
    assert fake.drains == 0


# -- enabling Layer 2 at runtime --------------------------------------------
#
# Shipping an enable path that quietly did nothing is the failure these cover:
# the config said enabled = true, reload reported success, and Layer 2 stayed
# off with no way to tell from `status`.

def write_conf(cfg, tmp_path, libinput_enabled):
    with open(cfg.source_path, "w") as handle:
        handle.write(f"""
[capture]
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
[libinput]
enabled = {'true' if libinput_enabled else 'false'}
[device]
path = {tmp_path / 'fake-event-mouse'}
""")


def test_reload_starts_layer2_when_it_is_newly_enabled(cfg, tmp_path, monkeypatch):
    from mouse_trap import libinput as li
    harness = Harness(cfg)
    harness.open_device()
    assert harness.daemon.layer2 is None

    monkeypatch.setattr(li, "is_available", lambda binary: True)
    started = {}

    class Spy(li.LibinputMonitor):
        def start(self):
            started["yes"] = True
            self.proc = object()

        @property
        def running(self):
            return bool(started)

    monkeypatch.setattr(dm, "LibinputMonitor", Spy)   # daemon binds it by name
    write_conf(cfg, tmp_path, True)
    ok, detail = harness.daemon.reload()
    assert ok
    assert "layer 2 enabled" in detail
    assert harness.daemon.layer2 is not None
    assert started == {"yes": True}


def test_reload_stops_layer2_when_it_is_disabled(tmp_path):
    cfg = layer2_cfg(tmp_path)
    harness = Harness(cfg)
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    fake.running = True
    write_conf(cfg, tmp_path, False)
    ok, detail = harness.daemon.reload()
    assert ok and "layer 2 disabled" in detail
    assert harness.daemon.layer2 is None
    assert fake.stops == 1


def test_reload_leaves_an_unchanged_layer2_alone(tmp_path):
    """An unrelated reload must not interrupt a running subprocess."""
    cfg = layer2_cfg(tmp_path)
    harness = Harness(cfg)
    fake = FakeLayer2()
    harness.daemon.layer2 = fake
    fake.running = True
    with open(cfg.source_path, "w") as handle:
        handle.write(f"""
[capture]
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
[libinput]
enabled = true
[device]
path = {tmp_path / 'fake-event-mouse'}
""")
    ok, detail = harness.daemon.reload()
    assert ok
    assert "layer 2" not in detail
    assert harness.daemon.layer2 is fake
    assert fake.stops == 0


def test_reload_defers_the_start_until_the_device_opens(cfg, tmp_path, monkeypatch):
    from mouse_trap import libinput as li
    harness = Harness(cfg, present=False)
    monkeypatch.setattr(li, "is_available", lambda binary: True)
    write_conf(cfg, tmp_path, True)
    ok, detail = harness.daemon.reload()
    assert ok and "starts with the device" in detail
    assert harness.daemon.layer2 is not None


def test_reload_reports_libinput_being_unavailable(cfg, tmp_path, monkeypatch):
    from mouse_trap import libinput as li
    harness = Harness(cfg)
    harness.open_device()
    monkeypatch.setattr(li, "is_available", lambda binary: False)
    write_conf(cfg, tmp_path, True)
    ok, detail = harness.daemon.reload()
    assert ok and "libinput is unavailable" in detail
    assert harness.daemon.layer2 is None
