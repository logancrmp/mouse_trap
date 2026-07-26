"""Layer 2: post-acceleration deltas from ``libinput debug-events``.

Layer 1 sees what the *kernel* received. This layer sees what the *compositor*
is about to receive -- the same motion after libinput has applied pointer
acceleration. Comparing the two catches a fault that Layer 1 is structurally
blind to: corruption introduced downstream of evdev, in acceleration or in the
driver stack.

Three properties matter here:

* **Read-only.** ``libinput debug-events`` without ``--grab`` only observes.
  Nothing in this module can affect the pointer.
* **One device.** ``--device`` restricts it to the configured mouse, so the
  keyboard is never opened -- the same guarantee Layer 1 makes.
* **Contained.** It is a managed subprocess. If it dies, is missing, or emits
  something unparseable, Layer 1 continues unaffected; Layer 2 simply reports
  itself unavailable.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections import deque
from dataclasses import dataclass

#: ` event3   POINTER_MOTION   2  +0.007s\t  0.88/  0.00 ( +1.00/ +0.00)`
#:
#: Anchored on the *data*, not the layout.  Between the event name and the
#: numbers, libinput has variously printed a device column, nothing at all,
#: and (1.31+) a monotonic event counter; each of those broke a parser that
#: assumed a fixed column order, and each break was silent.  So the pattern
#: locates only the two things that cannot move: a timestamp, which is the
#: sole ``<float>s`` token before the deltas, and the ``dx/dy`` pair that
#: follows it.  Everything in between is skipped without being described.
#:
#: ``mouse_trap layer2`` verifies this against the locally installed build,
#: and reports the lines it could not read, rather than trusting any of it.
MOTION_RE = re.compile(
    r"POINTER_MOTION(?![_A-Z])"
    r"[^/]*?"                                        # intervening columns
    r"(?P<offset>[-+]?\d+\.\d+)s\s+"
    r"(?P<dx>[-+]?[\d.]+)\s*/\s*(?P<dy>[-+]?[\d.]+)"
    r"(?:\s*\(\s*(?P<ux>[-+]?[\d.]+)\s*/\s*(?P<uy>[-+]?[\d.]+))?"
)


@dataclass(frozen=True)
class AccelEvent:
    """One post-acceleration motion event.

    ``dx``/``dy`` are what the compositor will act on. ``ux``/``uy`` are
    libinput's unaccelerated values, which should track the raw evdev deltas
    closely -- a divergence between them is itself the Layer 2 finding.
    """
    offset: float          # seconds, relative to libinput's own stream start
    dx: float
    dy: float
    ux: float | None
    uy: float | None

    @property
    def displacement(self) -> float:
        return (self.dx * self.dx + self.dy * self.dy) ** 0.5

    @property
    def unaccel_displacement(self) -> float | None:
        if self.ux is None or self.uy is None:
            return None
        return (self.ux * self.ux + self.uy * self.uy) ** 0.5


def parse_motion_line(line: str) -> AccelEvent | None:
    """Parse one ``debug-events`` line, or None if it is not pointer motion."""
    match = MOTION_RE.search(line)
    if match is None:
        return None
    try:
        dx = float(match.group("dx"))
        dy = float(match.group("dy"))
        ux = match.group("ux")
        uy = match.group("uy")
        return AccelEvent(
            offset=float(match.group("offset")),
            dx=dx, dy=dy,
            ux=float(ux) if ux is not None else None,
            uy=float(uy) if uy is not None else None,
        )
    except ValueError:  # pragma: no cover - the regex already constrains these
        return None


def build_command(device_path: str, binary: str = "libinput") -> list[str]:
    """The exact command line.  ``--device`` is what keeps this to one device."""
    return [binary, "debug-events", "--device", device_path]


def is_available(binary: str = "libinput") -> bool:
    return shutil.which(binary) is not None


class LibinputUnavailable(Exception):
    """libinput is missing or the subprocess could not be started."""


def _spawn(command: list[str]):  # pragma: no cover - thin subprocess wrapper
    return subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0, close_fds=True)


class LibinputMonitor:
    """Owns the subprocess, parses its output, keeps a bounded history.

    The history is a plain deque rather than a preallocated ring: Layer 2's
    volume is one entry per motion event and it is not on the latency-critical
    path, so the simpler structure is the right trade.
    """

    def __init__(self, device_path: str, clock, capacity: int = 60_000,
                 binary: str = "libinput", spawner=_spawn, logger=None):
        self.device_path = device_path
        self.clock = clock
        self.binary = binary
        self._spawn = spawner
        self.log = logger
        self.events: deque[tuple[float, AccelEvent]] = deque(maxlen=capacity)
        self.proc = None
        self._buffer = b""
        self.lines_seen = 0
        self.lines_parsed = 0
        self.lines_unparsed = 0
        #: a few lines the parser did not understand, kept verbatim so a
        #: format change can be diagnosed instead of guessed at
        self.unparsed_samples: list[str] = []
        self.restarts = 0
        self.last_error: str | None = None
        #: (libinput offset, our realtime) at the most recent drain, used to
        #: place events on the wall clock without trusting the subprocess's
        #: own epoch
        self._anchor: tuple[float, float] | None = None

    # -- lifecycle ----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.running:
            return
        if not is_available(self.binary):
            raise LibinputUnavailable(
                f"{self.binary} not found; Layer 2 disabled")
        try:
            self.proc = self._spawn(build_command(self.device_path, self.binary))
        except OSError as exc:
            self.proc = None
            raise LibinputUnavailable(f"could not start {self.binary}: {exc}") from exc
        try:
            os.set_blocking(self.proc.stdout.fileno(), False)
        except (OSError, AttributeError):  # pragma: no cover - fake pipes in tests
            pass
        self._buffer = b""
        self._log("Layer 2 started: %s", " ".join(
            build_command(self.device_path, self.binary)))

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        self._buffer = b""
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001 - shutdown must not raise
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self._log("Layer 2 stopped")

    def fileno(self) -> int | None:
        if not self.running:
            return None
        try:
            return self.proc.stdout.fileno()
        except (OSError, AttributeError, ValueError):  # pragma: no cover
            return None

    # -- reading ------------------------------------------------------------

    def drain(self, max_bytes: int = 1 << 20) -> int:
        """Read and parse whatever is available.  Returns events recorded.

        Never raises: a dead subprocess is recorded and reported, because
        Layer 2 failing must not take Layer 1 with it.
        """
        if not self.running:
            return 0
        chunks = []
        total = 0
        while total < max_bytes:
            try:
                data = self.proc.stdout.read(65536)
            except (BlockingIOError, InterruptedError):
                break
            except (OSError, ValueError) as exc:
                self.last_error = f"read failed: {exc}"
                return 0
            if not data:
                break
            total += len(data)
            chunks.append(data)
        if not chunks:
            return 0

        self._buffer += b"".join(chunks)
        *lines, self._buffer = self._buffer.split(b"\n")
        now = self.clock.realtime()
        recorded = 0
        last_offset = None
        for raw in lines:
            self.lines_seen += 1
            text = raw.decode("utf-8", "replace")
            event = parse_motion_line(text)
            if event is None:
                self.lines_unparsed += 1
                if len(self.unparsed_samples) < 20 and text.strip():
                    self.unparsed_samples.append(text.rstrip())
                continue
            self.lines_parsed += 1
            self.events.append((now, event))
            last_offset = event.offset
            recorded += 1
        if last_offset is not None:
            self._anchor = (last_offset, now)
        return recorded

    # -- history ------------------------------------------------------------

    def snapshot_since(self, realtime: float) -> list[dict]:
        """Events at or after ``realtime``, each placed on the wall clock.

        Within a drain, libinput's own offsets give sub-millisecond relative
        spacing; the anchor ties that stream to our clock at the drain
        boundary. That is precise enough to line up against evdev, which is
        all Layer 2 is for.
        """
        if self._anchor is None:
            return []
        anchor_offset, anchor_realtime = self._anchor
        out = []
        for drained_at, event in self.events:
            stamp = anchor_realtime - (anchor_offset - event.offset)
            if stamp < realtime:
                continue
            entry = {
                "li": 1,
                "us": int(stamp * 1_000_000),
                "dx": round(event.dx, 3),
                "dy": round(event.dy, 3),
                "drained_us": int(drained_at * 1_000_000),
            }
            if event.ux is not None:
                entry["ux"] = round(event.ux, 3)
                entry["uy"] = round(event.uy, 3)
            out.append(entry)
        return out

    def stats(self) -> dict:
        return {
            "running": self.running,
            "held_events": len(self.events),
            "lines_seen": self.lines_seen,
            "lines_parsed": self.lines_parsed,
            "lines_unparsed": self.lines_unparsed,
            "parse_rate": (self.lines_parsed / self.lines_seen
                           if self.lines_seen else None),
            "restarts": self.restarts,
            "last_error": self.last_error,
        }

    def _log(self, fmt: str, *args) -> None:
        if self.log is not None:
            self.log.info("mouse_trap: " + fmt, *args)


def summarize_accel(entries) -> dict:
    """Compact stats over Layer 2 entries, for a capture header."""
    if not entries:
        return {"events": 0}
    disps = [(e["dx"] ** 2 + e["dy"] ** 2) ** 0.5 for e in entries]
    peak = max(range(len(disps)), key=lambda i: disps[i])
    out = {
        "events": len(entries),
        "sum_dx": round(sum(e["dx"] for e in entries), 3),
        "sum_dy": round(sum(e["dy"] for e in entries), 3),
        "peak_displacement": round(disps[peak], 3),
        "peak_dx": entries[peak]["dx"],
        "peak_dy": entries[peak]["dy"],
        "peak_us": entries[peak]["us"],
        "first_us": entries[0]["us"],
        "last_us": entries[-1]["us"],
    }
    unaccel = [e for e in entries if "ux" in e]
    if unaccel:
        out["sum_ux"] = round(sum(e["ux"] for e in unaccel), 3)
        out["sum_uy"] = round(sum(e["uy"] for e in unaccel), 3)
        udisps = [(e["ux"] ** 2 + e["uy"] ** 2) ** 0.5 for e in unaccel]
        out["peak_unaccel_displacement"] = round(max(udisps), 3)
    return out
