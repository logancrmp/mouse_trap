"""Integration tests (DOCUMENTATION.md §15).

These use real kernel objects: a virtual mouse via ``uinput`` and a real bound
control socket.  They are marked ``integration`` and skip themselves when the
privilege or device they need is unavailable, so their absence can never mask
a unit-test failure.

    sudo .venv/bin/python -m pytest tests/integration -m integration -v
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import struct
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from mouse_trap import config as config_module  # noqa: E402
from mouse_trap import evdev as ev  # noqa: E402
from mouse_trap.control import ControlClient, ControlServer, ControlTarget  # noqa: E402
from mouse_trap.daemon import Daemon  # noqa: E402

pytestmark = pytest.mark.integration

# uinput ioctls: _IO/_IOW('U', n) with UINPUT_IOCTL_BASE == ord('U')
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
BTN_LEFT = 0x110

UINPUT_MAX_NAME_SIZE = 80
ABS_CNT = 64

needs_root = pytest.mark.skipif(
    os.geteuid() != 0, reason="uinput requires root")
needs_uinput = pytest.mark.skipif(
    not os.path.exists("/dev/uinput"), reason="/dev/uinput is absent")


class VirtualMouse:
    """A uinput relative-pointer device, created and destroyed per test."""

    def __init__(self, name: str = "mouse_trap_test_device"):
        self.name = name
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        for code in (ev.EV_KEY, ev.EV_REL, ev.EV_SYN):
            fcntl.ioctl(self.fd, UI_SET_EVBIT, code)
        fcntl.ioctl(self.fd, UI_SET_KEYBIT, BTN_LEFT)
        for code in (ev.REL_X, ev.REL_Y):
            fcntl.ioctl(self.fd, UI_SET_RELBIT, code)
        payload = struct.pack(
            f"{UINPUT_MAX_NAME_SIZE}sHHHHi{ABS_CNT}i{ABS_CNT}i{ABS_CNT}i{ABS_CNT}i",
            name.encode(), 0x03, 0x1234, 0x5678, 1, 0,
            *([0] * ABS_CNT * 4))
        os.write(self.fd, payload)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(0.2)          # let udev create the node
        self.path = self._find_node()

    def _find_node(self) -> str:
        target = self.name.encode()
        for entry in sorted(os.listdir("/dev/input")):
            if not entry.startswith("event"):
                continue
            path = f"/dev/input/{entry}"
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                buf = ctypes.create_string_buffer(256)
                eviocgname = (2 << 30) | (256 << 16) | (ord("E") << 8) | 0x06
                fcntl.ioctl(fd, eviocgname, buf)
                if buf.value == target:
                    return path
            except OSError:
                continue
            finally:
                os.close(fd)
        raise RuntimeError("virtual mouse node not found")

    def emit(self, type_: int, code: int, value: int) -> None:
        now = time.time()
        os.write(self.fd, ev.make_event(int(now), int(now % 1 * 1e6),
                                        type_, code, value))

    def move(self, dx: int, dy: int) -> None:
        self.emit(ev.EV_REL, ev.REL_X, dx)
        self.emit(ev.EV_REL, ev.REL_Y, dy)
        self.emit(ev.EV_SYN, ev.SYN_REPORT, 0)

    def close(self) -> None:
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


@pytest.fixture
def virtual_mouse():
    mouse = VirtualMouse()
    yield mouse
    mouse.close()


def make_config(tmp_path, device_path, socket_path=None):
    return config_module.parse_string(f"""
[device]
path = {device_path}
[capture]
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
post_capture_seconds = 0.0
[control]
socket_path = {socket_path or (tmp_path / 'control')}
socket_group =
""", source_path=str(tmp_path / "conf"))


@needs_root
@needs_uinput
def test_daemon_captures_injected_events(tmp_path, virtual_mouse):
    """Inject a known sequence and assert it comes back out of a capture."""
    cfg = make_config(tmp_path, virtual_mouse.path)
    daemon = Daemon(cfg)
    daemon.source.open()

    injected = [(1, 2), (-3, 4), (9999, -9999), (5, 5)]
    for dx, dy in injected:
        virtual_mouse.move(dx, dy)
    time.sleep(0.2)

    assert daemon.drain_once() > 0
    assert daemon.histogram.reports >= len(injected)
    assert daemon.histogram.max_abs_dx >= 9999

    ok, capture_id = daemon.trigger("integration")
    assert ok
    written = daemon._finish_capture_if_due(daemon.clock.monotonic())
    assert written == capture_id

    import json
    path = os.path.join(cfg.captures_dir, capture_id + ".jsonl")
    with open(path) as handle:
        header = json.loads(handle.readline())
        events = [json.loads(line) for line in handle]
    assert header["trigger_kind"] == "manual"
    deltas = [(e["c"], e["v"]) for e in events if e["t"] == ev.EV_REL]
    assert (ev.REL_X, 9999) in deltas
    assert (ev.REL_Y, -9999) in deltas
    daemon.shutdown()


@needs_root
@needs_uinput
def test_daemon_survives_device_removal(tmp_path):
    mouse = VirtualMouse()
    cfg = make_config(tmp_path, mouse.path)
    daemon = Daemon(cfg)
    daemon.source.open()
    mouse.move(1, 1)
    time.sleep(0.1)
    daemon.drain_once()

    mouse.close()
    time.sleep(0.2)
    daemon.drain_once()          # reads against a dead node
    daemon.step()
    assert daemon.state == "active"     # never exits
    daemon.shutdown()


@needs_root
@needs_uinput
def test_auto_threshold_fires_on_a_real_jump(tmp_path, virtual_mouse):
    cfg = config_module.parse_string(f"""
[device]
path = {virtual_mouse.path}
[capture]
mode = watch
output_dir = {tmp_path / 'out'}
ring_capacity_events = 4096
post_capture_seconds = 0.0
[threshold]
enabled = true
single_report_delta = 1000
[control]
socket_path = {tmp_path / 'control'}
socket_group =
""")
    daemon = Daemon(cfg)
    daemon.source.open()
    virtual_mouse.move(2, 2)
    virtual_mouse.move(-30000, -30000)     # the jump signature
    time.sleep(0.2)
    daemon.drain_once()
    assert daemon._pending_capture is not None
    assert daemon._pending_capture["kind"] == "auto"
    daemon.shutdown()


def test_control_socket_round_trip_on_a_real_path(tmp_path):
    """No privilege needed: a real bound socket in a tmpdir."""

    class Target(ControlTarget):
        def trigger(self, note):
            return True, f"id:{note}"

        def status(self):
            return {"state": "active"}

        def pause(self, seconds):
            return True, "paused"

        def resume(self):
            return True, "resumed"

        def reload(self):
            return True, "reloaded"

    server = ControlServer(str(tmp_path / "control"), Target(), group=None)
    server.start()
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            server.service()
            time.sleep(0.001)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        client = ControlClient(server.path)
        assert client.request("PING") == "PONG"
        assert client.request("TRIGGER note") == "OK id:note"
        assert client.request("STATUS").startswith("{")
        assert client.request("BOGUS") == "ERR unknown command"
    finally:
        stop.set()
        thread.join(timeout=2)
        server.close()


def test_trigger_latency_is_low_enough_for_a_keybind(tmp_path):
    """`mouse_trap trigger` sits on the Pause key: it must feel instant even
    counting interpreter startup (DOCUMENTATION.md §7)."""
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    env = dict(os.environ, PYTHONPATH=os.path.join(root, "src"))
    conf = tmp_path / "conf"
    conf.write_text(f"[control]\nsocket_path = {tmp_path / 'nope'}\n")

    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "mouse_trap", "--config", str(conf), "trigger"],
        capture_output=True, text=True, env=env, cwd=root, timeout=30)
    elapsed = time.perf_counter() - started
    assert proc.returncode == 2          # no daemon running: reported, not hung
    assert elapsed < 1.0, f"trigger took {elapsed:.3f}s"
