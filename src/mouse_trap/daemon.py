"""The daemon: two states, one thread, one poll loop (DOCUMENTATION.md §4).

ACTIVE   evdev fd open; blocking poll on [evdev, control]; a deliberate
         ~10 ms batch window after wake; drain; ring; histogram/threshold.
PAUSED   evdev fd **closed** (D10 -- an open-but-idle evdev fd still costs the
         kernel a spinlock and a copy on every input event, and the paused
         state exists precisely to keep us out of the gaming hot path);
         poll on [control] with the scan interval as the timeout.

Everything time-, device-, process- and socket-shaped is injected
(DOCUMENTATION.md §15), so the whole state machine runs under test with no
hardware, no root and no real sleeping.
"""

from __future__ import annotations

import logging
import os
import select
import signal
from array import array

from . import evdev as ev
from .capture import (TRIGGER_AUTO, TRIGGER_MANUAL, CaptureWriter,
                      read_kernel_log, read_usb_state)
from .clock import Clock
from .config import Config
from .control import ControlServer, ControlTarget
from .games import ProcessScanner, ScanResult
from .histogram import Histogram
from .libinput import (LibinputMonitor, LibinputUnavailable,
                       summarize_accel)
from .ring import RingBuffer
from .threshold import ThresholdEvaluator, summarize_deltas

STATE_ACTIVE = "active"
STATE_PAUSED = "paused"

LOG = logging.getLogger("mouse_trap")


class SelectPoller:
    """Thin wrapper over ``select.poll`` so tests can substitute a fake."""

    def __init__(self):
        self._poll = select.poll()

    def register(self, fd: int, mask: int) -> None:
        self._poll.register(fd, mask)

    def poll(self, timeout_ms: float):
        return self._poll.poll(timeout_ms)


class FakePoller:
    """Returns scripted readiness sets; records the timeouts it was asked for."""

    def __init__(self, ready_by_fd=None):
        self.registered: list[tuple[int, int]] = []
        self.ready = dict(ready_by_fd or {})
        self.timeouts: list[float] = []

    def register(self, fd: int, mask: int) -> None:
        self.registered.append((fd, mask))

    def poll(self, timeout_ms: float):
        self.timeouts.append(timeout_ms)
        return [(fd, select.POLLIN) for fd, _ in self.registered
                if self.ready.get(fd)]


class Daemon(ControlTarget):
    """The state machine.  Drive it with :meth:`step` in tests, :meth:`run`
    in production."""

    def __init__(self, config: Config, clock: Clock | None = None,
                 source_factory=None, scanner=None, control_server=None,
                 capture_writer=None, poller_factory=None, logger=None,
                 context_provider=None, histogram=None):
        self.config = config
        self.clock = clock or Clock()
        self.log = logger or LOG
        self.poller_factory = poller_factory or SelectPoller
        self.source_factory = source_factory or ev.DeviceEventSource
        self.source = self.source_factory(config.device.path)
        self.scanner = scanner if scanner is not None else ProcessScanner(config.games)
        self.control = control_server
        self.context_provider = context_provider or self._default_context

        self.ring = RingBuffer(config.capture.ring_capacity_events)
        self.histogram = histogram if histogram is not None else Histogram()
        self.captures = capture_writer or CaptureWriter(
            config, self.clock, context_provider=self.context_provider)
        self.window = ev.AdaptiveWindow(
            config.timing.batch_window_ms, config.timing.batch_window_min_ms,
            config.timing.batch_window_max_ms, config.timing.kernel_buffer_events,
            config.timing.adaptive)
        self.evaluator = self._build_evaluator(config)
        self.layer2 = self._build_layer2(config)

        now = self.clock.monotonic()
        self.state = STATE_ACTIVE
        self.started_mono = now
        self.started_realtime = self.clock.realtime()
        self._account_mark = now
        self.active_seconds = 0.0
        self.paused_seconds = 0.0
        self.absent_seconds = 0.0

        self.next_scan_mono = now
        self.next_flush_mono = now + config.logging.histogram_flush_seconds
        self.next_reconnect_mono = now
        self.reconnect_backoff_ms = float(config.device.reconnect_backoff_min_ms)

        self.manual_pause_until: float | None = None   # inf = indefinite
        self.last_scan: ScanResult = ScanResult()
        self.game_names: list[str] = []

        self.drains = 0
        self.events_seen = 0
        self.syn_dropped = 0
        self.syn_dropped_times: list[float] = []
        self.disconnects = 0
        self.connects = 0
        self._resync_pending = False
        self._carry_dx = 0
        self._carry_dy = 0
        self._last_report_micros: int | None = None
        self._pending_capture: dict | None = None
        self.running = False
        self.stop_reason = ""
        self.reloads = 0

        self.mlock_ok, self.mlock_message = (False, "not attempted")

    # -- construction helpers ----------------------------------------------

    def _build_evaluator(self, config: Config) -> ThresholdEvaluator:
        """Thresholds are inert in learn mode -- no captures until calibrated
        (D8).  Manual triggers still work, because the user pressing Pause is
        always worth recording."""
        enabled = config.threshold.enabled and not config.learn_mode
        return ThresholdEvaluator(
            enabled, config.threshold.single_report_delta,
            config.threshold.window_ms, config.threshold.window_displacement)

    def _build_layer2(self, config: Config):
        """Layer 2 is optional and independently failable: if libinput is
        missing or refuses to start, Layer 1 carries on regardless."""
        if not config.libinput.enabled:
            return None
        return LibinputMonitor(
            config.device.path, self.clock,
            capacity=config.libinput.capacity_events,
            binary=config.libinput.binary, logger=self.log)

    def _start_layer2(self) -> None:
        if self.layer2 is None or self.layer2.running:
            return
        try:
            self.layer2.start()
        except LibinputUnavailable as exc:
            self.log.warning("mouse_trap: Layer 2 unavailable: %s", exc)
            self.layer2 = None

    def _stop_layer2(self) -> None:
        if self.layer2 is not None:
            self.layer2.stop()

    def _reload_layer2(self, old_config, new: Config) -> str | None:
        """Apply a [libinput] change live.

        Enabling Layer 2 and reloading has to actually start it, otherwise the
        documented way to turn it on silently does nothing.  An unchanged
        section is left strictly alone so a reload never interrupts a running
        subprocess for no reason.
        """
        if old_config == new.libinput:
            return None
        was_running = self.layer2 is not None and self.layer2.running
        self._stop_layer2()
        self.layer2 = self._build_layer2(new)
        if self.layer2 is None:
            return "layer 2 disabled" if was_running else None
        if self.state == STATE_ACTIVE and self.source.is_open:
            self._start_layer2()
            if self.layer2 is None:
                return "layer 2 enabled but libinput is unavailable"
            return "layer 2 enabled"
        return "layer 2 enabled, starts with the device"

    def lock_memory(self) -> tuple[bool, str]:
        """mlockall (DOCUMENTATION.md §4).  Failure is a warning, never fatal."""
        self.mlock_ok, self.mlock_message = ev.try_mlockall()
        if not self.mlock_ok:
            self.log.warning("mouse_trap: %s", self.mlock_message)
        return self.mlock_ok, self.mlock_message

    # -- coverage accounting ---------------------------------------------

    def _category(self) -> str:
        if self.state == STATE_PAUSED:
            return "paused"
        return "active" if self.source.is_open else "absent"

    def _account(self, now: float | None = None) -> None:
        """Attribute elapsed time to exactly one bucket.  Called before every
        state change so coverage % is honest to the transition."""
        now = self.clock.monotonic() if now is None else now
        elapsed = now - self._account_mark
        if elapsed < 0:  # pragma: no cover - monotonic never goes backwards
            elapsed = 0.0
        category = self._category()
        if category == "paused":
            self.paused_seconds += elapsed
        elif category == "active":
            self.active_seconds += elapsed
        else:
            self.absent_seconds += elapsed
        self._account_mark = now

    @property
    def coverage(self) -> float:
        total = self.active_seconds + self.paused_seconds + self.absent_seconds
        if total <= 0:
            return 0.0
        return self.active_seconds / total

    # -- device lifecycle ------------------------------------------------

    def _try_open_device(self, now: float) -> bool:
        if self.source.is_open:
            return True
        if now < self.next_reconnect_mono:
            return False
        try:
            self.source.open()
        except ev.DeviceGone as exc:
            self.reconnect_backoff_ms = min(
                self.reconnect_backoff_ms * 2,
                float(self.config.device.reconnect_backoff_max_ms))
            self.next_reconnect_mono = now + self.reconnect_backoff_ms / 1000.0
            self.log.debug("mouse_trap: device unavailable (%s), retry in %.1fs",
                           exc, self.reconnect_backoff_ms / 1000.0)
            return False
        self._account(now)
        self._start_layer2()
        self.connects += 1
        self.reconnect_backoff_ms = float(self.config.device.reconnect_backoff_min_ms)
        self.log.info("mouse_trap: device connected: %s", self.config.device.path)
        return True

    def _handle_device_gone(self, exc: Exception) -> None:
        """Close, log, back off, never exit (DOCUMENTATION.md §4).

        Connect/disconnect events
        are themselves data under the RF hypothesis."""
        now = self.clock.monotonic()
        self._account(now)
        self.source.close()
        self.disconnects += 1
        self.reconnect_backoff_ms = float(self.config.device.reconnect_backoff_min_ms)
        self.next_reconnect_mono = now + self.reconnect_backoff_ms / 1000.0
        self._resync_pending = False
        self._carry_dx = self._carry_dy = 0
        self.log.warning("mouse_trap: device disconnected: %s", exc)

    def _close_device(self) -> None:
        self._stop_layer2()
        if self.source.is_open:
            self._account()
            self.source.close()

    # -- drain path ---------------------------------------------------------

    def _batch_wait(self, now: float) -> None:
        """The deliberate batch window (D3).

        Sleep rather than poll-with-timeout, then service control afterwards:
        measured sleep overshoot is 0.06 ms, so the window is precise enough
        to budget exactly against the 42.7 ms kernel buffer.
        """
        window_s = self.window.window_ms / 1000.0
        if window_s > 0:
            self.clock.sleep(window_s)

    def drain_once(self, woke_mono: float | None = None) -> int:
        """Read everything available and fold it into ring/histogram/threshold.

        ``woke_mono`` is the monotonic time at which poll() reported the device
        readable.  The delay from that moment to the end of this drain is the
        figure that detects scheduling stalls, because it measures how long the
        kernel sat holding events we had not yet collected.  Time between
        drains is *not* that figure -- an idle mouse produces arbitrarily long
        gaps that say nothing about whether we were starved.

        Returns the number of events kept.  Raises nothing: a device that
        disappeared mid-read is handled here and reported as 0 events.
        """
        try:
            raw = ev.drain(self.source)
        except ev.DeviceGone as exc:
            self._handle_device_gone(exc)
            return 0
        if not raw:
            return 0

        now = self.clock.monotonic()
        arr = array("i")
        arr.frombytes(raw)
        n_events = len(arr) // ev.INTS_PER_EVENT

        self.drains += 1
        self.events_seen += n_events
        wake_to_drain_us = (None if woke_mono is None
                            else max(0, int((now - woke_mono) * 1_000_000)))
        self.histogram.add_drain(n_events, wake_to_drain_us)
        self.window.update(n_events)

        summary = ev.summarize(arr)
        if summary.has_syn_dropped or self._resync_pending:
            result = ev.resync(arr, self._resync_pending)
            self._resync_pending = result.pending
            if result.syn_dropped_count:
                self.syn_dropped += result.syn_dropped_count
                self.histogram.note_syn_dropped(result.syn_dropped_count)
                self.syn_dropped_times.append(self.clock.realtime())
                self.log.warning(
                    "mouse_trap: SYN_DROPPED x%d (%d events lost) -- kernel "
                    "buffer overrun, coverage gap recorded",
                    result.syn_dropped_count, result.dropped_events)
            arr = result.kept
            self._carry_dx = self._carry_dy = 0
            self._last_report_micros = None
            if not arr:
                return 0
            raw = arr.tobytes()

        self.ring.append(raw)

        reports, self._carry_dx, self._carry_dy = ev.extract_reports(
            arr, self._carry_dx, self._carry_dy)
        if reports:
            self._last_report_micros = self.histogram.add_reports(
                reports, self._last_report_micros)
            if self.evaluator.active:
                trigger = self.evaluator.observe_all(reports)
                if trigger is not None:
                    self._arm_capture(TRIGGER_AUTO, trigger=trigger,
                                      reports=reports)
        return len(arr) // ev.INTS_PER_EVENT

    # -- captures --------------------------------------------------------

    def _arm_capture(self, kind: str, trigger=None, reports=None,
                     note: str | None = None) -> tuple[bool, str]:
        """Start a capture: it completes after post_capture_seconds so we see
        whether the cursor recovered or kept misbehaving."""
        if self._pending_capture is not None:
            return False, "capture already in progress"
        decision = self.captures.check()
        if not decision.allowed:
            if decision.reason == "debounced":
                self.captures.rejected_debounce += 1
            else:
                self.captures.rejected_rate_limit += 1
            return False, decision.reason
        realtime = self.clock.realtime()
        capture_id = self.captures.capture_id(realtime, kind)
        self._pending_capture = {
            "kind": kind,
            "id": capture_id,
            "note": note,
            "realtime": realtime,
            "monotonic": self.clock.monotonic(),
            "deadline": self.clock.monotonic() + self.config.capture.post_capture_seconds,
            "trigger": trigger.to_dict() if trigger is not None else None,
            "batch": summarize_deltas(reports or []),
        }
        self.log.info("mouse_trap: capture armed %s (%s)", capture_id, kind)
        return True, capture_id

    def _finish_capture_if_due(self, now: float) -> str | None:
        pending = self._pending_capture
        if pending is None or now < pending["deadline"]:
            return None
        self._pending_capture = None
        cutoff = pending["realtime"] - self.config.capture.pre_capture_seconds
        raw = self.ring.snapshot_since(cutoff)
        accel = self.layer2.snapshot_since(cutoff) if self.layer2 else []
        header_extra = {
            "trigger": pending["trigger"],
            "batch": pending["batch"],
            "pre_capture_seconds": self.config.capture.pre_capture_seconds,
            "post_capture_seconds": self.config.capture.post_capture_seconds,
            "state": self.state,
            "games": [m.to_dict() for m in self.last_scan.matches],
            "self_stats": self.self_stats(),
            "layer2": summarize_accel(accel),
        }
        written = self.captures.write(
            kind=pending["kind"], raw_events=raw, header_extra=header_extra,
            note=pending["note"], capture_id=pending["id"],
            extra_lines=accel)
        if written is None:
            self.log.warning("mouse_trap: capture %s was not written", pending["id"])
        else:
            self.log.info("mouse_trap: capture written %s (%d events)",
                          written, len(raw) // ev.EVENT_SIZE)
        return written

    def _default_context(self) -> dict:
        """System context for a capture.  Every piece is independently
        best-effort -- a missing receiver must not lose the capture."""
        return {
            "kernel_log": read_kernel_log(200),
            "usb": read_usb_state(),
            "device_path": self.config.device.path,
            "device_open": self.source.is_open,
            "mode": self.config.capture.mode,
        }

    # -- game gating -----------------------------------------------------

    def _scan_processes(self, now: float) -> ScanResult:
        result = self.scanner.scan()
        self.last_scan = result
        self.next_scan_mono = now + self.config.games.scan_interval_seconds
        if not self.config.games.enabled:
            return result
        if self.manual_pause_until is not None:
            return result                      # manual override wins
        detected = result.game_detected
        if detected and self.state == STATE_ACTIVE:
            self.game_names = result.names
            self._set_state(STATE_PAUSED, f"game detected: {', '.join(result.names)}")
        elif not detected and self.state == STATE_PAUSED:
            self.game_names = []
            self._set_state(STATE_ACTIVE, "no game processes remain")
        return result

    def _set_state(self, state: str, reason: str) -> None:
        if state == self.state:
            return
        self._account()
        self.state = state
        if state == STATE_PAUSED:
            self._close_device()
            self._resync_pending = False
            self._carry_dx = self._carry_dy = 0
            self._last_report_micros = None
            self.log.info("mouse_trap: PAUSED (%s)", reason)
        else:
            self.next_reconnect_mono = self.clock.monotonic()
            self.log.info("mouse_trap: ACTIVE (%s)", reason)

    def _expire_manual_pause(self, now: float) -> None:
        until = self.manual_pause_until
        if until is None or until == float("inf"):
            return
        if now >= until:
            self.manual_pause_until = None
            self._set_state(STATE_ACTIVE, "manual pause expired")

    # -- the loop -----------------------------------------------------------

    def _timeout_ms(self, now: float) -> float:
        """Poll timeout: whatever comes first among the scan, the histogram
        flush, a pending capture deadline and a reconnect attempt."""
        deadlines = [self.next_scan_mono, self.next_flush_mono]
        if self._pending_capture is not None:
            deadlines.append(self._pending_capture["deadline"])
        if self.state == STATE_ACTIVE and not self.source.is_open:
            deadlines.append(self.next_reconnect_mono)
        if self.manual_pause_until not in (None, float("inf")):
            deadlines.append(self.manual_pause_until)
        timeout = min(deadlines) - now
        return max(0.0, timeout) * 1000.0

    def step(self) -> None:
        """One iteration of the loop.  Tests call this directly."""
        now = self.clock.monotonic()
        self._expire_manual_pause(now)
        if self.state == STATE_ACTIVE:
            self._try_open_device(now)

        poller = self.poller_factory()
        evdev_fd = -1
        control_fd = -1
        if self.state == STATE_ACTIVE and self.source.is_open:
            try:
                evdev_fd = self.source.fileno()
                poller.register(evdev_fd, select.POLLIN)
            except ev.DeviceGone as exc:  # pragma: no cover - racy close
                self._handle_device_gone(exc)
                evdev_fd = -1
        if self.control is not None and self.control.sock is not None:
            control_fd = self.control.fileno()
            poller.register(control_fd, select.POLLIN)
        layer2_fd = -1
        if self.layer2 is not None:
            fd = self.layer2.fileno()
            if fd is not None:
                layer2_fd = fd
                poller.register(layer2_fd, select.POLLIN)

        timeout_ms = self._timeout_ms(now)
        try:
            ready = poller.poll(timeout_ms)
        except InterruptedError:  # pragma: no cover - EINTR under signals
            ready = []
        ready_fds = {fd for fd, _ in ready}

        if control_fd >= 0 and control_fd in ready_fds:
            self.control.service()
        if evdev_fd >= 0 and evdev_fd in ready_fds:
            # the kernel had events waiting as of this instant; everything
            # after it -- the batch window, control servicing, the read itself
            # -- is delay we are accountable for
            woke_mono = self.clock.monotonic()
            self._batch_wait(now)
            if control_fd >= 0:
                self.control.service()
            self.drain_once(woke_mono)
        if layer2_fd >= 0 and layer2_fd in ready_fds:
            self.layer2.drain()

        self._housekeeping()

    def _housekeeping(self) -> None:
        now = self.clock.monotonic()
        self._account(now)
        if now >= self.next_scan_mono:
            self._scan_processes(now)
        self._finish_capture_if_due(now)
        if now >= self.next_flush_mono:
            self.flush_histogram()
            self.next_flush_mono = now + self.config.logging.histogram_flush_seconds

    def flush_histogram(self) -> bool:
        try:
            self.histogram.save(self.config.histogram_path, now=self.clock.realtime())
            return True
        except OSError as exc:
            self.log.warning("mouse_trap: histogram flush failed: %s", exc)
            return False

    def load_histogram(self) -> None:
        """Continue the previous run's statistics across restarts."""
        existing = Histogram.load(self.config.histogram_path)
        self.histogram.merge(existing)

    def start(self) -> None:
        self.load_histogram()
        self.lock_memory()
        if self.control is not None and self.control.sock is None:
            self.control.start()
        for warning in self.config.warnings:
            self.log.warning("mouse_trap: config: %s", warning)
        self.log.info(
            "mouse_trap: starting mode=%s device=%s ring=%d events (%.1f MB)",
            self.config.capture.mode, self.config.device.path,
            self.ring.capacity, self.ring.nbytes / 1e6)

    def run(self, max_steps: int | None = None, install_signals: bool = True) -> None:
        """Foreground run loop (systemd Type=simple)."""
        self.running = True
        if install_signals:  # pragma: no cover - process-global side effect
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, self._on_signal)
        self.start()
        steps = 0
        try:
            while self.running:
                self.step()
                steps += 1
                if max_steps is not None and steps >= max_steps:
                    break
        finally:
            self.shutdown()

    def _on_signal(self, signum, _frame) -> None:  # pragma: no cover - signals
        self.running = False
        self.stop_reason = f"signal {signum}"

    def shutdown(self) -> None:
        self.running = False
        self._account()
        self.flush_histogram()
        self._close_device()
        self._stop_layer2()
        if self.control is not None:
            self.control.close()
        self.log.info("mouse_trap: stopped (%s); coverage %.2f%%",
                      self.stop_reason or "clean", self.coverage * 100)

    # -- introspection ------------------------------------------------------

    def self_stats(self) -> dict:
        return {
            "uptime_seconds": self.clock.monotonic() - self.started_mono,
            "drains": self.drains,
            "events_seen": self.events_seen,
            "syn_dropped": self.syn_dropped,
            "syn_dropped_times": self.syn_dropped_times[-20:],
            "max_events_per_drain": self.window.max_events_per_drain,
            "kernel_buffer_events": self.window.capacity,
            "fill_high_water": round(self.window.fill_high_water, 4),
            "batch_window_ms": round(self.window.window_ms, 3),
            "wake_to_drain_p50_us": self.histogram.percentile("wake_to_drain_us", 50),
            "wake_to_drain_p99_us": self.histogram.percentile("wake_to_drain_us", 99),
            "wake_to_drain_p999_us": self.histogram.percentile("wake_to_drain_us", 99.9),
            "max_wake_to_drain_us": self.histogram.max_wake_to_drain_us,
            "connects": self.connects,
            "disconnects": self.disconnects,
            "reloads": self.reloads,
            "mlock": self.mlock_message,
            "layer2": self.layer2.stats() if self.layer2 else {"running": False,
                                                              "enabled": False},
        }

    # -- ControlTarget ---------------------------------------------------

    def trigger(self, note: str) -> tuple[bool, str]:
        """Always answers OK: "OK <capture-id>" when armed, "OK debounced" (or
        "OK rate_limited") when gated.  The Pause key must never look broken
        for a reason the user cannot act on."""
        _, detail = self._arm_capture(TRIGGER_MANUAL, note=note or None)
        return True, detail

    def status(self) -> dict:
        self._account()
        return {
            "state": self.state,
            "mode": self.config.capture.mode,
            "device": self.config.device.path,
            "device_open": self.source.is_open,
            "uptime_seconds": round(self.clock.monotonic() - self.started_mono, 3),
            "started_realtime": self.started_realtime,
            "coverage": round(self.coverage, 6),
            "active_seconds": round(self.active_seconds, 3),
            "paused_seconds": round(self.paused_seconds, 3),
            "absent_seconds": round(self.absent_seconds, 3),
            "games": self.game_names,
            "manual_pause": self.manual_pause_until is not None,
            "reports": self.histogram.reports,
            "ring_events": len(self.ring),
            "ring_capacity": self.ring.capacity,
            "threshold": {
                "active": self.evaluator.active,
                "single_report_delta": self.evaluator.single_report_delta,
                "window_ms": self.evaluator.window_us // 1000,
                "window_displacement": self.evaluator.window_displacement,
            },
            "captures": self.captures.stats(),
            "capture_pending": self._pending_capture["id"] if self._pending_capture else None,
            "self": self.self_stats(),
        }

    def pause(self, seconds: float | None) -> tuple[bool, str]:
        now = self.clock.monotonic()
        self.manual_pause_until = now + seconds if seconds else float("inf")
        self._set_state(STATE_PAUSED, "manual pause")
        return True, f"paused for {seconds}s" if seconds else "paused"

    def resume(self) -> tuple[bool, str]:
        self.manual_pause_until = None
        self._set_state(STATE_ACTIVE, "manual resume")
        return True, "resumed"

    def reload(self) -> tuple[bool, str]:
        """Re-read config without restart.  Ring capacity is the one value
        that cannot change live -- it is reported rather than silently
        ignored."""
        from . import config as config_module
        path = self.config.source_path or config_module.DEFAULT_CONFIG_PATH
        new = config_module.load(path)
        notes = []
        if new.capture.ring_capacity_events != self.config.capture.ring_capacity_events:
            notes.append("ring_capacity_events change needs a restart")
        old_mode = self.config.capture.mode
        old_libinput = self.config.libinput
        self.config = new
        self.evaluator = self._build_evaluator(new)
        self.window = ev.AdaptiveWindow(
            new.timing.batch_window_ms, new.timing.batch_window_min_ms,
            new.timing.batch_window_max_ms, new.timing.kernel_buffer_events,
            new.timing.adaptive)
        self.captures.config = new
        self.captures.dir = new.captures_dir
        if isinstance(self.scanner, ProcessScanner):
            self.scanner = ProcessScanner(new.games, self.scanner.proc_root)
        if new.capture.mode != old_mode:
            notes.append(f"mode {old_mode} -> {new.capture.mode}")
        layer2_note = self._reload_layer2(old_libinput, new)
        if layer2_note:
            notes.append(layer2_note)
        self.reloads += 1
        for warning in new.warnings:
            self.log.warning("mouse_trap: config: %s", warning)
            notes.append(warning)
        self.log.info("mouse_trap: config reloaded from %s", path)
        return True, "; ".join(notes) if notes else "reloaded"


def build_daemon(config: Config, clock: Clock | None = None) -> Daemon:
    """Wire a production daemon: real clock, real device, real socket."""
    clock = clock or Clock()
    daemon = Daemon(config, clock=clock)
    daemon.control = ControlServer(
        config.control.socket_path, daemon,
        group=config.control.socket_group, logger=daemon.log)
    return daemon


def ensure_directories(config: Config) -> list[str]:
    """Create the output directories if we can.  Missing privilege is
    reported, not fatal -- install.sh is the privileged step."""
    problems = []
    for path in (config.capture.output_dir, config.captures_dir):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            problems.append(f"{path}: {exc}")
    return problems
