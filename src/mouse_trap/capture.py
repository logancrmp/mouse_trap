"""Capture serialization, debounce, rate limiting and rotation (DOCUMENTATION.md §10).

A capture is one JSON Lines file: line 1 is the header (context, trigger,
daemon self-stats), every subsequent line is one decoded evdev event.  That
shape streams, greps and tails well, and a truncated file is still readable up
to its last complete line.

A mistuned threshold must never fill the disk, hence three independent guards:
per-capture debounce, an hourly cap, and a total-bytes cap with oldest-first
eviction.
"""

from __future__ import annotations

import json
import os
import time
from array import array
from collections import deque
from dataclasses import dataclass

from .evdev import INTS_PER_EVENT, event_micros, unpack_type_code

TRIGGER_AUTO = "auto"
TRIGGER_MANUAL = "manual"

REJECT_DEBOUNCE = "debounced"
REJECT_RATE_LIMIT = "rate_limited"


@dataclass
class CaptureDecision:
    allowed: bool
    reason: str = ""


class CaptureWriter:
    """Owns the captures directory: naming, limits, rotation.

    All time comes from the injected clock and all context gathering is
    injected, so the whole class is testable in a tmpdir with no privilege.
    """

    def __init__(self, config, clock, context_provider=None):
        self.config = config
        self.clock = clock
        self.dir = config.captures_dir
        self.context_provider = context_provider or (lambda: {})
        self._last_capture_mono: float | None = None
        self._recent: deque[float] = deque()   # monotonic stamps, last hour
        self.written = 0
        self.rejected_debounce = 0
        self.rejected_rate_limit = 0
        self.rotated = 0
        self.errors = 0

    # -- gating -------------------------------------------------------------

    def check(self) -> CaptureDecision:
        """Debounce then hourly rate limit (DOCUMENTATION.md §10)."""
        now = self.clock.monotonic()
        debounce = self.config.capture.debounce_seconds
        if self._last_capture_mono is not None and \
                now - self._last_capture_mono < debounce:
            return CaptureDecision(False, REJECT_DEBOUNCE)
        self._prune(now)
        if len(self._recent) >= self.config.capture.max_captures_per_hour:
            return CaptureDecision(False, REJECT_RATE_LIMIT)
        return CaptureDecision(True)

    def _prune(self, now: float) -> None:
        while self._recent and now - self._recent[0] >= 3600.0:
            self._recent.popleft()

    def _record(self, now: float) -> None:
        self._last_capture_mono = now
        self._recent.append(now)

    # -- writing ------------------------------------------------------------

    def capture_id(self, realtime: float, kind: str) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(realtime))
        millis = int((realtime - int(realtime)) * 1000)
        return f"{stamp}.{millis:03d}-{kind}"

    def write(self, *, kind: str, raw_events: bytes, header_extra: dict,
              note: str | None = None, capture_id: str | None = None,
              extra_lines=None) -> str | None:
        """Write one capture.  Returns its id, or None if gated or failed.

        Gating is re-checked here so callers cannot bypass it by accident.
        """
        decision = self.check()
        if not decision.allowed:
            if decision.reason == REJECT_DEBOUNCE:
                self.rejected_debounce += 1
            else:
                self.rejected_rate_limit += 1
            return None

        realtime = self.clock.realtime()
        monotonic = self.clock.monotonic()
        if capture_id is None:
            capture_id = self.capture_id(realtime, kind)
        path = os.path.join(self.dir, capture_id + ".jsonl")

        header = {
            "capture_id": capture_id,
            "trigger_kind": kind,
            "realtime": realtime,
            "monotonic": monotonic,
            "event_count": len(raw_events) // 24,
            "note": note,
        }
        header.update(header_extra)
        try:
            context = self.context_provider()
        except Exception as exc:  # noqa: BLE001 - context must never break a capture
            context = {"context_error": repr(exc)}
        header["context"] = context

        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(header, default=str))
                handle.write("\n")
                for line in iter_event_lines(raw_events):
                    handle.write(line)
                    handle.write("\n")
                # Layer 2 entries follow the evdev stream, tagged so a reader
                # can tell them apart; anything without a "t" key is ignored
                # by the Layer 1 analysis
                for entry in (extra_lines or []):
                    handle.write(json.dumps(entry, separators=(",", ":")))
                    handle.write("\n")
        except OSError:
            self.errors += 1
            return None

        self._record(monotonic)
        self.written += 1
        self.enforce_size_cap()
        return capture_id

    # -- rotation -----------------------------------------------------------

    def list_captures(self) -> list[tuple[str, int, float]]:
        """(path, size, mtime) oldest first."""
        try:
            names = os.listdir(self.dir)
        except OSError:
            return []
        entries = []
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(self.dir, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            entries.append((path, stat.st_size, stat.st_mtime))
        entries.sort(key=lambda item: (item[2], item[0]))
        return entries

    def enforce_size_cap(self) -> int:
        """Evict oldest captures until the directory fits.  Returns count."""
        limit = self.config.capture.max_capture_bytes
        entries = self.list_captures()
        total = sum(size for _, size, _ in entries)
        removed = 0
        for path, size, _ in entries:
            if total <= limit:
                break
            try:
                os.unlink(path)
            except OSError:
                continue
            total -= size
            removed += 1
            self.rotated += 1
        return removed

    def stats(self) -> dict:
        return {
            "written": self.written,
            "rejected_debounce": self.rejected_debounce,
            "rejected_rate_limit": self.rejected_rate_limit,
            "rotated": self.rotated,
            "errors": self.errors,
        }


class CaptureReadError(Exception):
    """A capture file could not be read or is not a capture."""


def read_capture(path: str) -> tuple[dict, list[dict]]:
    """Read one capture back: ``(header, events)``.

    A truncated file is still usable -- JSON Lines means every complete line
    stands alone, so a capture cut short by a full disk or a kill -9 is read up
    to its last intact event rather than discarded.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            first = handle.readline()
            if not first.strip():
                raise CaptureReadError(f"{path}: empty file")
            try:
                header = json.loads(first)
            except ValueError as exc:
                raise CaptureReadError(f"{path}: bad header ({exc})") from exc
            if not isinstance(header, dict):
                raise CaptureReadError(f"{path}: header is not an object")
            events = []
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    break            # truncated tail: keep what parsed
    except OSError as exc:
        raise CaptureReadError(f"{path}: {exc}") from exc
    return header, events


def scan_capture_dir(directory: str) -> list[dict]:
    """Summarise every capture in a directory, newest first.

    Reads only the header line of each file, so listing stays cheap even with
    a directory full of 25 MB captures.
    """
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    out = []
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        path = os.path.join(directory, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        entry = {"path": path, "name": name, "size": stat.st_size,
                 "mtime": stat.st_mtime, "readable": True}
        try:
            header, _ = _read_header_only(path)
        except CaptureReadError as exc:
            entry.update(readable=False, error=str(exc))
        else:
            entry.update(
                capture_id=header.get("capture_id", name),
                trigger_kind=header.get("trigger_kind"),
                realtime=header.get("realtime"),
                event_count=header.get("event_count"),
                note=header.get("note"),
            )
        out.append(entry)
    out.sort(key=lambda item: item.get("realtime") or item["mtime"], reverse=True)
    return out


def _read_header_only(path: str) -> tuple[dict, list]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            first = handle.readline()
    except OSError as exc:
        raise CaptureReadError(f"{path}: {exc}") from exc
    try:
        header = json.loads(first)
    except ValueError as exc:
        raise CaptureReadError(f"{path}: bad header ({exc})") from exc
    if not isinstance(header, dict):
        raise CaptureReadError(f"{path}: header is not an object")
    return header, []


def latest_capture(directory: str) -> str | None:
    entries = scan_capture_dir(directory)
    return entries[0]["path"] if entries else None


def iter_event_lines(raw_events: bytes):
    """Yield one compact JSON object per event.

    Decoding happens here and nowhere else in the pipeline -- steady state
    stores raw bytes verbatim (DOCUMENTATION.md §4).
    """
    arr = array("i")
    whole = len(raw_events) - (len(raw_events) % 24)
    if whole:
        arr.frombytes(bytes(raw_events[:whole]))
    for index in range(len(arr) // INTS_PER_EVENT):
        base = index * INTS_PER_EVENT
        type_, code = unpack_type_code(arr[base + 4])
        yield json.dumps({
            "us": event_micros(arr, index),
            "t": type_,
            "c": code,
            "v": arr[base + 5],
        }, separators=(",", ":"))


# --------------------------------------------------------------------------
# system context -- each piece is best-effort and independently failable
# --------------------------------------------------------------------------

def read_kernel_log(limit: int = 200, runner=None) -> list[str]:
    """Last ``limit`` kernel log lines.  Never raises."""
    import subprocess
    runner = runner or subprocess.run
    try:
        proc = runner(["journalctl", "-k", "-n", str(limit), "--no-pager"],
                      capture_output=True, text=True, timeout=5)
    except Exception as exc:  # noqa: BLE001
        return [f"<journalctl unavailable: {exc}>"]
    if getattr(proc, "returncode", 1) != 0:
        return [f"<journalctl failed: rc={getattr(proc, 'returncode', '?')}>"]
    return (proc.stdout or "").splitlines()[-limit:]


def read_usb_state(usb_path: str = "/sys/bus/usb/devices/5-2.1.2",
                   opener=open) -> dict:
    """USB link state for the receiver.  Missing files are reported,
    not raised -- the receiver may be unplugged at capture time."""
    out: dict = {"path": usb_path}
    for key in ("power/control", "power/runtime_status", "speed"):
        try:
            with opener(os.path.join(usb_path, key), "r") as handle:
                out[key.replace("/", "_")] = handle.read().strip()
        except OSError as exc:
            out[key.replace("/", "_")] = f"<unavailable: {exc.strerror or exc}>"
    return out
