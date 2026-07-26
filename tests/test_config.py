"""Config parsing, defaults, clamping (DOCUMENTATION.md §15)."""

from __future__ import annotations

import pytest

from mouse_trap import config as cm


def test_absent_file_yields_defaults(tmp_path):
    cfg = cm.load(str(tmp_path / "nope.conf"))
    assert cfg.device.path.endswith("usb-Logitech_USB_Receiver-if02-event-mouse")
    assert cfg.capture.mode == cm.MODE_LEARN
    assert cfg.capture.ring_capacity_events == 1 << 20
    assert cfg.timing.batch_window_ms == 10.0
    assert cfg.source_path is None
    assert any("not found" in w for w in cfg.warnings)


def test_empty_file_yields_defaults(tmp_path):
    path = tmp_path / "empty.conf"
    path.write_text("")
    cfg = cm.load(str(path))
    assert cfg.capture.mode == cm.MODE_LEARN
    assert cfg.source_path == str(path)
    assert cfg.warnings == ()


def test_load_unreadable_directory_is_not_fatal(tmp_path):
    cfg = cm.load(str(tmp_path))  # a directory: OSError, not FileNotFoundError
    assert cfg.capture.mode == cm.MODE_LEARN
    assert any("unreadable" in w for w in cfg.warnings)


def test_malformed_ini_falls_back(tmp_path):
    path = tmp_path / "bad.conf"
    path.write_text("this is not ini\n[[[")
    cfg = cm.load(str(path))
    assert cfg.capture.mode == cm.MODE_LEARN
    assert any("malformed" in w for w in cfg.warnings)


def test_parse_string_raises_config_error_directly():
    with pytest.raises(cm.ConfigError):
        cm.parse_string("no section header")


def test_every_documented_value_is_overridable(tmp_path):
    cfg = cm.parse_string("""
[device]
path = /dev/input/event99
reconnect_backoff_min_ms = 250
reconnect_backoff_max_ms = 9000

[capture]
mode = watch
ring_capacity_events = 8192
pre_capture_seconds = 30
post_capture_seconds = 1.5
debounce_seconds = 5
max_captures_per_hour = 7
max_capture_bytes = 2097152
output_dir = /tmp/mt

[threshold]
enabled = true
single_report_delta = 900
window_ms = 25
window_displacement = 3000

[timing]
batch_window_ms = 4
batch_window_min_ms = 2
batch_window_max_ms = 15
kernel_buffer_events = 64
adaptive = false

[games]
enabled = false
scan_interval_seconds = 30
match_exe_suffix = .bin
exclude_comm = a.exe, b.exe
match_path_contains = /games/
match_regex = ^wow

[control]
socket_path = /tmp/ctl
socket_group = wheel

[logging]
histogram_flush_seconds = 60
level = debug
""")
    assert cfg.device.path == "/dev/input/event99"
    assert cfg.device.reconnect_backoff_min_ms == 250
    assert cfg.device.reconnect_backoff_max_ms == 9000
    assert cfg.capture.mode == "watch" and not cfg.learn_mode
    assert cfg.capture.ring_capacity_events == 8192
    assert cfg.capture.pre_capture_seconds == 30
    assert cfg.capture.post_capture_seconds == 1.5
    assert cfg.capture.debounce_seconds == 5
    assert cfg.capture.max_captures_per_hour == 7
    assert cfg.capture.max_capture_bytes == 2097152
    assert cfg.captures_dir == "/tmp/mt/captures"
    assert cfg.histogram_path == "/tmp/mt/histogram.json"
    assert cfg.threshold.enabled and cfg.threshold.single_report_delta == 900
    assert cfg.threshold.window_ms == 25 and cfg.threshold.window_displacement == 3000
    assert cfg.timing.batch_window_ms == 4.0
    assert cfg.timing.kernel_buffer_events == 64
    assert cfg.timing.adaptive is False
    assert cfg.games.enabled is False
    assert cfg.games.scan_interval_seconds == 30
    assert cfg.games.match_exe_suffix == ".bin"
    assert cfg.games.exclude_comm == ("a.exe", "b.exe")
    assert cfg.games.match_path_contains == ("/games/",)
    assert cfg.games.match_regex == ("^wow",)
    assert cfg.control.socket_path == "/tmp/ctl"
    assert cfg.control.socket_group == "wheel"
    assert cfg.logging.histogram_flush_seconds == 60
    assert cfg.logging.level == "debug"
    assert cfg.warnings == ()


def test_output_dir_trailing_slash_is_normalised():
    cfg = cm.parse_string("[capture]\noutput_dir = /var/log/mt/\n")
    assert cfg.captures_dir == "/var/log/mt/captures"


@pytest.mark.parametrize("text,warn_fragment", [
    ("[capture]\nring_capacity_events = notanumber\n", "not an integer"),
    ("[capture]\npre_capture_seconds = abc\n", "not a number"),
    ("[timing]\nadaptive = maybe\n", "not a boolean"),
    ("[capture]\nmode = paranoid\n", "unknown"),
    ("[logging]\nlevel = shout\n", "unknown"),
    ("[device]\npath =\n", "empty"),
    ("[nonsense]\nx = 1\n", "unknown section"),
    ("[capture]\nnot_a_key = 1\n", "unknown key"),
    ("[games]\nmatch_regex = [unclosed\n", "invalid"),
])
def test_bad_values_warn_and_fall_back(text, warn_fragment):
    cfg = cm.parse_string(text)
    assert any(warn_fragment in w for w in cfg.warnings), cfg.warnings


def test_out_of_range_values_are_clamped():
    cfg = cm.parse_string("""
[capture]
ring_capacity_events = 16
pre_capture_seconds = -5
max_captures_per_hour = 0
[timing]
kernel_buffer_events = 2
[games]
scan_interval_seconds = 0.1
""")
    assert cfg.capture.ring_capacity_events == 4096
    assert cfg.capture.pre_capture_seconds == 0.0
    assert cfg.capture.max_captures_per_hour == 1
    assert cfg.timing.kernel_buffer_events == 8
    assert cfg.games.scan_interval_seconds == 1.0
    assert len([w for w in cfg.warnings if "clamped" in w]) >= 4


def test_ring_capacity_rounded_up_to_power_of_two():
    cfg = cm.parse_string("[capture]\nring_capacity_events = 5000\n")
    assert cfg.capture.ring_capacity_events == 8192
    assert any("rounded up" in w for w in cfg.warnings)


def test_backoff_max_below_min_is_raised():
    cfg = cm.parse_string(
        "[device]\nreconnect_backoff_min_ms = 800\nreconnect_backoff_max_ms = 100\n")
    assert cfg.device.reconnect_backoff_max_ms == 800
    assert any("raised to min" in w for w in cfg.warnings)


def test_batch_window_max_below_min_is_raised_and_window_clamped():
    cfg = cm.parse_string("""
[timing]
batch_window_min_ms = 8
batch_window_max_ms = 3
batch_window_ms = 20
""")
    assert cfg.timing.batch_window_min_ms == 8.0
    assert cfg.timing.batch_window_max_ms == 8.0
    assert cfg.timing.batch_window_ms == 8.0


@pytest.mark.parametrize("value,expected", [
    ("yes", True), ("true", True), ("1", True), ("ON", True),
    ("no", False), ("false", False), ("0", False), ("Off", False),
])
def test_boolean_forms(value, expected):
    cfg = cm.parse_string(f"[games]\nenabled = {value}\n")
    assert cfg.games.enabled is expected


def test_hex_integers_are_accepted():
    cfg = cm.parse_string("[timing]\nkernel_buffer_events = 0x80\n")
    assert cfg.timing.kernel_buffer_events == 128


def test_inline_comments_are_stripped():
    cfg = cm.parse_string("[capture]\nmode = watch  ; a comment\n")
    assert cfg.capture.mode == "watch"


def test_multiline_list_values():
    cfg = cm.parse_string("""
[games]
exclude_comm = one.exe,
               two.exe,
               three.exe
""")
    assert cfg.games.exclude_comm == ("one.exe", "two.exe", "three.exe")


def test_empty_list_value_yields_empty_tuple():
    cfg = cm.parse_string("[games]\nmatch_regex =\n")
    assert cfg.games.match_regex == ()


@pytest.mark.parametrize("value,expected", [
    (0, 1), (1, 1), (2, 2), (3, 4), (5, 8), (1024, 1024), (1025, 2048),
])
def test_round_up_pow2(value, expected):
    assert cm.round_up_pow2(value) == expected


def test_defaults_dataclass_is_frozen():
    cfg = cm.Config()
    with pytest.raises(Exception):
        cfg.device = None


def test_over_long_socket_path_is_warned_about():
    cfg = cm.parse_string("[control]\nsocket_path = /run/" + "x" * 200 + "\n")
    assert any("107-byte limit" in w for w in cfg.warnings)


def test_default_socket_group_resolves_a_real_group():
    """P7's default is resolved at runtime, so no username is baked into the
    shipped defaults."""
    import os
    group = cm.default_socket_group(os.getuid())
    assert isinstance(group, str) and group


def test_default_socket_group_of_a_nonexistent_user_is_empty():
    assert cm.default_socket_group(4_000_000_000) == ""


def test_shipped_config_carries_no_username():
    """The packaged config must ship a placeholder, not a real account name."""
    import pathlib
    text = (pathlib.Path(__file__).parent.parent
            / "packaging" / "mouse_trap.conf").read_text()
    assert "@DESKTOP_GROUP@" in text
