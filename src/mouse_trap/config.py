"""Configuration parsing, defaults and clamping (DOCUMENTATION.md §8).

Contract: the daemon must run correctly with ``/etc/mouse_trap.conf`` entirely
absent.  Every value has a default here; a malformed value is reported as a
warning and the default is used; out-of-range values are clamped rather than
rejected.  Nothing in this module raises on bad input except
``ConfigError`` for an unreadable/unparseable file, which the caller may
choose to treat as "use defaults".
"""

from __future__ import annotations

import configparser
import grp
import pwd
import re
from dataclasses import dataclass, field, replace

DEFAULT_CONFIG_PATH = "/etc/mouse_trap.conf"

MODE_LEARN = "learn"
MODE_WATCH = "watch"

#: Hard bounds applied after parsing.  (lo, hi) -- None means unbounded.
_RING_MIN = 4096
_RING_MAX = 1 << 24  # 16.7M events = 402 MB; a sane upper guard


class ConfigError(Exception):
    """Raised only when the file exists but cannot be parsed at all."""


@dataclass(frozen=True)
class DeviceConfig:
    path: str = "/dev/input/by-id/usb-Logitech_USB_Receiver-if02-event-mouse"
    reconnect_backoff_min_ms: int = 500
    reconnect_backoff_max_ms: int = 5000


@dataclass(frozen=True)
class CaptureConfig:
    mode: str = MODE_LEARN
    ring_capacity_events: int = 1 << 20
    pre_capture_seconds: float = 60.0
    post_capture_seconds: float = 2.0
    debounce_seconds: float = 2.0
    max_captures_per_hour: int = 20
    max_capture_bytes: int = 536_870_912
    output_dir: str = "/var/log/mouse_trap"


@dataclass(frozen=True)
class ThresholdConfig:
    enabled: bool = False
    single_report_delta: int = 0
    window_ms: int = 20
    window_displacement: int = 0


@dataclass(frozen=True)
class TimingConfig:
    batch_window_ms: float = 10.0
    batch_window_min_ms: float = 1.0
    batch_window_max_ms: float = 20.0
    kernel_buffer_events: int = 128  # PLACEHOLDER P1
    adaptive: bool = True


@dataclass(frozen=True)
class GamesConfig:
    enabled: bool = True
    scan_interval_seconds: float = 10.0
    match_exe_suffix: str = ".exe"
    exclude_comm: tuple[str, ...] = (
        "explorer.exe",
        "services.exe",
        "winedevice.exe",
        "plugplay.exe",
        "rpcss.exe",
        "svchost.exe",
        "tabtip.exe",
        "wineserver",
        "wineboot.exe",
        "rundll32.exe",
        "conhost.exe",
        "start.exe",
        "winemenubuilder.exe",
    )
    match_path_contains: tuple[str, ...] = ("steamapps/common/", "/lutris/")
    match_regex: tuple[str, ...] = ()


#: uid of the desktop user whose group should own the control socket.  The
#: daemon runs as root, so it cannot infer this from its own credentials.
DESKTOP_UID = 1000


def default_socket_group(uid: int = DESKTOP_UID) -> str:
    """Primary group of the desktop user (P7).

    Resolved at runtime rather than hardcoded, so the shipped defaults carry
    no machine-specific name.  ``install.sh`` writes the real group into
    /etc/mouse_trap.conf; this is the fallback when that file is absent.
    """
    try:
        return grp.getgrgid(pwd.getpwuid(uid).pw_gid).gr_name
    except (KeyError, OSError):
        return ""


@dataclass(frozen=True)
class LibinputConfig:
    """Layer 2 (DOCUMENTATION.md §6).

    Off by default: it opens a second client on the same evdev node and parses
    a line of text per motion event, which costs meaningfully more than
    Layer 1's ~0.05% of a core.  Turn it on when a capture comes back SOFTWARE
    and the acceleration path needs ruling in or out.
    """
    enabled: bool = False
    binary: str = "libinput"
    capacity_events: int = 60_000


@dataclass(frozen=True)
class ControlConfig:
    socket_path: str = "/run/mouse_trap/control"
    #: empty means "do not chown" -- the socket stays root-owned and only root
    #: can trigger, which install.sh checks for and refuses (P7)
    socket_group: str = field(default_factory=default_socket_group)


@dataclass(frozen=True)
class LoggingConfig:
    histogram_flush_seconds: float = 300.0
    level: str = "info"


@dataclass(frozen=True)
class Config:
    device: DeviceConfig = field(default_factory=DeviceConfig)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    threshold: ThresholdConfig = field(default_factory=ThresholdConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)
    games: GamesConfig = field(default_factory=GamesConfig)
    libinput: LibinputConfig = field(default_factory=LibinputConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    warnings: tuple[str, ...] = ()
    source_path: str | None = None

    @property
    def captures_dir(self) -> str:
        return self.capture.output_dir.rstrip("/") + "/captures"

    @property
    def histogram_path(self) -> str:
        return self.capture.output_dir.rstrip("/") + "/histogram.json"

    @property
    def learn_mode(self) -> bool:
        return self.capture.mode == MODE_LEARN


# --------------------------------------------------------------------------
# scalar coercion helpers -- each records a warning and falls back on failure
# --------------------------------------------------------------------------

def _clamp(value, lo, hi):
    if lo is not None and value < lo:
        return lo
    if hi is not None and value > hi:
        return hi
    return value


class _Reader:
    def __init__(self, parser: configparser.ConfigParser, warnings: list[str]):
        self._parser = parser
        self._warnings = warnings

    def _raw(self, section: str, key: str) -> str | None:
        if not self._parser.has_option(section, key):
            return None
        return self._parser.get(section, key)

    def warn(self, msg: str) -> None:
        self._warnings.append(msg)

    def str_(self, section: str, key: str, default: str) -> str:
        raw = self._raw(section, key)
        if raw is None:
            return default
        value = raw.strip()
        if not value:
            self.warn(f"[{section}] {key}: empty, using default {default!r}")
            return default
        return value

    def int_(self, section, key, default, lo=None, hi=None) -> int:
        raw = self._raw(section, key)
        if raw is None:
            return default
        try:
            value = int(raw.strip(), 0)
        except ValueError:
            self.warn(f"[{section}] {key}: {raw.strip()!r} is not an integer, using {default}")
            return default
        clamped = _clamp(value, lo, hi)
        if clamped != value:
            self.warn(f"[{section}] {key}: {value} out of range, clamped to {clamped}")
        return clamped

    def float_(self, section, key, default, lo=None, hi=None) -> float:
        raw = self._raw(section, key)
        if raw is None:
            return default
        try:
            value = float(raw.strip())
        except ValueError:
            self.warn(f"[{section}] {key}: {raw.strip()!r} is not a number, using {default}")
            return default
        clamped = float(_clamp(value, lo, hi))
        if clamped != value:
            self.warn(f"[{section}] {key}: {value} out of range, clamped to {clamped}")
        return clamped

    def bool_(self, section, key, default: bool) -> bool:
        raw = self._raw(section, key)
        if raw is None:
            return default
        text = raw.strip().lower()
        if text in ("1", "yes", "true", "on"):
            return True
        if text in ("0", "no", "false", "off"):
            return False
        self.warn(f"[{section}] {key}: {raw.strip()!r} is not a boolean, using {default}")
        return default

    def list_(self, section, key, default: tuple[str, ...]) -> tuple[str, ...]:
        raw = self._raw(section, key)
        if raw is None:
            return default
        items = tuple(p.strip() for p in raw.replace("\n", ",").split(",") if p.strip())
        return items


def _known_keys() -> dict[str, set[str]]:
    return {
        "device": {"path", "reconnect_backoff_min_ms", "reconnect_backoff_max_ms"},
        "capture": {
            "mode", "ring_capacity_events", "pre_capture_seconds",
            "post_capture_seconds", "debounce_seconds", "max_captures_per_hour",
            "max_capture_bytes", "output_dir",
        },
        "threshold": {"enabled", "single_report_delta", "window_ms", "window_displacement"},
        "timing": {
            "batch_window_ms", "batch_window_min_ms", "batch_window_max_ms",
            "kernel_buffer_events", "adaptive",
        },
        "games": {
            "enabled", "scan_interval_seconds", "match_exe_suffix",
            "exclude_comm", "match_path_contains", "match_regex",
        },
        "libinput": {"enabled", "binary", "capacity_events"},
        "control": {"socket_path", "socket_group"},
        "logging": {"histogram_flush_seconds", "level"},
    }


def round_up_pow2(n: int) -> int:
    """Smallest power of two >= n (>= 1).  The ring masks its index."""
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def parse_string(text: str, source_path: str | None = None) -> Config:
    """Parse INI text into a Config.  Never raises for value-level problems."""
    parser = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise ConfigError(str(exc)) from exc

    warnings: list[str] = []
    r = _Reader(parser, warnings)

    known = _known_keys()
    for section in parser.sections():
        if section not in known:
            warnings.append(f"unknown section [{section}] ignored")
            continue
        for key in parser.options(section):
            if key not in known[section]:
                warnings.append(f"unknown key [{section}] {key} ignored")

    device = DeviceConfig(
        path=r.str_("device", "path", DeviceConfig.path),
        reconnect_backoff_min_ms=r.int_(
            "device", "reconnect_backoff_min_ms",
            DeviceConfig.reconnect_backoff_min_ms, lo=1, hi=60_000),
        reconnect_backoff_max_ms=r.int_(
            "device", "reconnect_backoff_max_ms",
            DeviceConfig.reconnect_backoff_max_ms, lo=1, hi=600_000),
    )
    if device.reconnect_backoff_max_ms < device.reconnect_backoff_min_ms:
        warnings.append("[device] reconnect_backoff_max_ms < min, raised to min")
        device = replace(device, reconnect_backoff_max_ms=device.reconnect_backoff_min_ms)

    mode = r.str_("capture", "mode", CaptureConfig.mode).lower()
    if mode not in (MODE_LEARN, MODE_WATCH):
        warnings.append(f"[capture] mode: {mode!r} unknown, using {MODE_LEARN}")
        mode = MODE_LEARN

    ring = r.int_("capture", "ring_capacity_events",
                  CaptureConfig.ring_capacity_events, lo=_RING_MIN, hi=_RING_MAX)
    ring_pow2 = round_up_pow2(ring)
    if ring_pow2 != ring:
        warnings.append(f"[capture] ring_capacity_events: {ring} rounded up to {ring_pow2}")

    capture = CaptureConfig(
        mode=mode,
        ring_capacity_events=ring_pow2,
        pre_capture_seconds=r.float_("capture", "pre_capture_seconds",
                                     CaptureConfig.pre_capture_seconds, lo=0.0, hi=86400.0),
        post_capture_seconds=r.float_("capture", "post_capture_seconds",
                                      CaptureConfig.post_capture_seconds, lo=0.0, hi=60.0),
        debounce_seconds=r.float_("capture", "debounce_seconds",
                                  CaptureConfig.debounce_seconds, lo=0.0, hi=3600.0),
        max_captures_per_hour=r.int_("capture", "max_captures_per_hour",
                                     CaptureConfig.max_captures_per_hour, lo=1, hi=10_000),
        max_capture_bytes=r.int_("capture", "max_capture_bytes",
                                 CaptureConfig.max_capture_bytes, lo=1 << 20),
        output_dir=r.str_("capture", "output_dir", CaptureConfig.output_dir),
    )

    threshold = ThresholdConfig(
        enabled=r.bool_("threshold", "enabled", ThresholdConfig.enabled),
        single_report_delta=r.int_("threshold", "single_report_delta",
                                   ThresholdConfig.single_report_delta, lo=0),
        window_ms=r.int_("threshold", "window_ms", ThresholdConfig.window_ms, lo=1, hi=10_000),
        window_displacement=r.int_("threshold", "window_displacement",
                                   ThresholdConfig.window_displacement, lo=0),
    )

    win_min = r.float_("timing", "batch_window_min_ms",
                       TimingConfig.batch_window_min_ms, lo=0.1, hi=1000.0)
    win_max = r.float_("timing", "batch_window_max_ms",
                       TimingConfig.batch_window_max_ms, lo=0.1, hi=1000.0)
    if win_max < win_min:
        warnings.append("[timing] batch_window_max_ms < min, raised to min")
        win_max = win_min
    timing = TimingConfig(
        batch_window_ms=r.float_("timing", "batch_window_ms",
                                 TimingConfig.batch_window_ms, lo=win_min, hi=win_max),
        batch_window_min_ms=win_min,
        batch_window_max_ms=win_max,
        kernel_buffer_events=r.int_("timing", "kernel_buffer_events",
                                    TimingConfig.kernel_buffer_events, lo=8, hi=1 << 20),
        adaptive=r.bool_("timing", "adaptive", TimingConfig.adaptive),
    )

    regexes = r.list_("games", "match_regex", GamesConfig.match_regex)
    valid_regexes = []
    for pattern in regexes:
        try:
            re.compile(pattern)
        except re.error as exc:
            warnings.append(f"[games] match_regex: {pattern!r} invalid ({exc}), ignored")
            continue
        valid_regexes.append(pattern)

    games = GamesConfig(
        enabled=r.bool_("games", "enabled", GamesConfig.enabled),
        scan_interval_seconds=r.float_("games", "scan_interval_seconds",
                                       GamesConfig.scan_interval_seconds, lo=1.0, hi=3600.0),
        match_exe_suffix=r.str_("games", "match_exe_suffix", GamesConfig.match_exe_suffix),
        exclude_comm=r.list_("games", "exclude_comm", GamesConfig.exclude_comm),
        match_path_contains=r.list_("games", "match_path_contains",
                                    GamesConfig.match_path_contains),
        match_regex=tuple(valid_regexes),
    )

    libinput_cfg = LibinputConfig(
        enabled=r.bool_("libinput", "enabled", LibinputConfig.enabled),
        binary=r.str_("libinput", "binary", LibinputConfig.binary),
        capacity_events=r.int_("libinput", "capacity_events",
                               LibinputConfig.capacity_events,
                               lo=1000, hi=5_000_000),
    )

    control = ControlConfig(
        socket_path=r.str_("control", "socket_path", ControlConfig.socket_path),
        socket_group=r.str_("control", "socket_group", default_socket_group()),
    )
    # sun_path in struct sockaddr_un is 108 bytes on Linux; a longer path fails
    # at bind() with an error that reads like a bug rather than a typo.
    if len(control.socket_path.encode()) > 107:
        warnings.append(
            f"[control] socket_path is {len(control.socket_path.encode())} bytes, "
            f"over the kernel's 107-byte limit; the daemon will refuse to start")

    level = r.str_("logging", "level", LoggingConfig.level).lower()
    if level not in ("debug", "info", "warning", "error"):
        warnings.append(f"[logging] level: {level!r} unknown, using info")
        level = "info"
    logging_cfg = LoggingConfig(
        histogram_flush_seconds=r.float_("logging", "histogram_flush_seconds",
                                         LoggingConfig.histogram_flush_seconds,
                                         lo=1.0, hi=86400.0),
        level=level,
    )

    return Config(
        device=device, capture=capture, threshold=threshold, timing=timing,
        games=games, libinput=libinput_cfg, control=control,
        logging=logging_cfg,
        warnings=tuple(warnings), source_path=source_path,
    )


def load(path: str = DEFAULT_CONFIG_PATH) -> Config:
    """Load config from ``path``.  An absent or unreadable file yields the
    documented defaults plus a warning -- never a failure to start."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except FileNotFoundError:
        return Config(warnings=(f"config {path} not found, using defaults",),
                      source_path=None)
    except OSError as exc:
        return Config(warnings=(f"config {path} unreadable ({exc}), using defaults",),
                      source_path=None)
    try:
        return parse_string(text, source_path=path)
    except ConfigError as exc:
        return Config(warnings=(f"config {path} malformed ({exc}), using defaults",),
                      source_path=None)
