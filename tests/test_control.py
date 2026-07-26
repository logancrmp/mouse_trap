"""Control protocol, server and client (DOCUMENTATION.md §9, §15)."""

from __future__ import annotations

import json
import os
import socket
import threading

import pytest

from mouse_trap import control


class FakeTarget(control.ControlTarget):
    def __init__(self):
        self.calls = []
        self.trigger_result = (True, "20260725-120000.000-manual")
        self.pause_result = (True, "paused")
        self.reload_result = (True, "reloaded")
        self.raises = None

    def _maybe_raise(self):
        if self.raises:
            raise self.raises

    def trigger(self, note):
        self.calls.append(("trigger", note))
        self._maybe_raise()
        return self.trigger_result

    def status(self):
        self.calls.append(("status", None))
        self._maybe_raise()
        return {"state": "active", "coverage": 0.99}

    def pause(self, seconds):
        self.calls.append(("pause", seconds))
        self._maybe_raise()
        return self.pause_result

    def resume(self):
        self.calls.append(("resume", None))
        self._maybe_raise()
        return True, "resumed"

    def reload(self):
        self.calls.append(("reload", None))
        self._maybe_raise()
        return self.reload_result


@pytest.fixture
def target():
    return FakeTarget()


# -- protocol ---------------------------------------------------------------

@pytest.mark.parametrize("line,verb,arg", [
    ("PING", "PING", ""),
    ("ping", "PING", ""),
    ("  status  ", "STATUS", ""),
    ("TRIGGER cursor jumped to top left", "TRIGGER", "cursor jumped to top left"),
    ("PAUSE 30", "PAUSE", "30"),
    ("", "", ""),
    ("   ", "", ""),
    ("\n", "", ""),
])
def test_parse_command(line, verb, arg):
    assert control.parse_command(line) == (verb, arg)


def test_ping(target):
    assert control.dispatch(target, "PING") == "PONG"


def test_trigger_returns_capture_id(target):
    assert control.dispatch(target, "TRIGGER") == \
        "OK 20260725-120000.000-manual"
    assert target.calls == [("trigger", "")]


def test_trigger_passes_the_note(target):
    control.dispatch(target, "TRIGGER jumped while typing")
    assert target.calls[0][1] == "jumped while typing"


def test_trigger_debounced(target):
    target.trigger_result = (True, "debounced")
    assert control.dispatch(target, "TRIGGER") == "OK debounced"


def test_trigger_error(target):
    target.trigger_result = (False, "no ring")
    assert control.dispatch(target, "TRIGGER") == "ERR no ring"


def test_status_is_one_json_object(target):
    reply = control.dispatch(target, "STATUS")
    assert json.loads(reply)["state"] == "active"
    assert "\n" not in reply


def test_pause_without_argument(target):
    assert control.dispatch(target, "PAUSE") == "OK paused"
    assert target.calls == [("pause", None)]


def test_pause_with_seconds(target):
    target.pause_result = (True, "paused for 30.0s")
    assert control.dispatch(target, "PAUSE 30") == "OK paused for 30.0s"
    assert target.calls == [("pause", 30.0)]


def test_pause_with_bad_argument(target):
    assert control.dispatch(target, "PAUSE soon") == \
        "ERR pause argument must be a number of seconds"
    assert target.calls == []


@pytest.mark.parametrize("value", ["0", "-5"])
def test_pause_with_non_positive_seconds(target, value):
    assert "positive" in control.dispatch(target, f"PAUSE {value}")


def test_pause_failure(target):
    target.pause_result = (False, "busy")
    assert control.dispatch(target, "PAUSE") == "ERR busy"


def test_resume(target):
    assert control.dispatch(target, "RESUME") == "OK resumed"


def test_reload(target):
    assert control.dispatch(target, "RELOAD") == "OK reloaded"


def test_reload_with_no_detail(target):
    target.reload_result = (True, "")
    assert control.dispatch(target, "RELOAD") == "OK"


def test_reload_failure(target):
    target.reload_result = (False, "bad config")
    assert control.dispatch(target, "RELOAD") == "ERR bad config"


def test_unknown_command(target):
    assert control.dispatch(target, "EXPLODE") == "ERR unknown command"


def test_empty_command(target):
    assert control.dispatch(target, "") == "ERR empty command"
    assert control.dispatch(target, "   \n") == "ERR empty command"


def test_oversize_request_is_rejected(target):
    assert control.dispatch(target, "TRIGGER " + "x" * control.MAX_REQUEST) == \
        "ERR request too large"


def test_target_exception_becomes_an_error_not_a_crash(target):
    target.raises = RuntimeError("boom")
    reply = control.dispatch(target, "STATUS")
    assert reply.startswith("ERR internal error")
    assert "boom" in reply


@pytest.mark.parametrize("junk", [
    "\x00\x01\x02", "TRIGGER\x00note", "!!!", "STATUS extra args",
])
def test_malformed_input_never_raises(target, junk):
    assert isinstance(control.dispatch(target, junk), str)


# -- server over a real socket ---------------------------------------------

@pytest.fixture
def server(tmp_path, target):
    srv = control.ControlServer(str(tmp_path / "control"), target, group=None)
    srv.start()
    yield srv
    srv.close()


def serve_in_background(server, count: int = 1, timeout: float = 5.0):
    """Run ``service()`` until ``count`` connections have been answered.

    The client and the server are in the same process, so the server must keep
    polling rather than call ``service()`` once and lose the race.
    """
    import time

    def loop():
        deadline = time.monotonic() + timeout
        handled = 0
        while handled < count and time.monotonic() < deadline:
            handled += server.service()
            if handled < count:
                time.sleep(0.001)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def request(path, payload: bytes) -> str:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2.0)
    sock.connect(path)
    sock.sendall(payload)
    chunks = []
    while True:
        data = sock.recv(4096)
        if not data:
            break
        chunks.append(data)
        if b"\n" in data:
            break
    sock.close()
    return b"".join(chunks).decode().strip()


def test_server_round_trip(server):
    serve_in_background(server)
    assert request(server.path, b"PING\n") == "PONG"


def test_server_permissions(server):
    mode = os.stat(server.path).st_mode & 0o777
    assert mode == 0o660


def test_client_round_trip(server):
    serve_in_background(server)
    client = control.ControlClient(server.path)
    assert client.request("PING") == "PONG"


def test_client_reply_without_newline(server, target):
    serve_in_background(server)
    assert control.ControlClient(server.path).request("STATUS\n").startswith("{")


def test_server_handles_several_queued_clients(server):
    replies = []
    threads = [threading.Thread(target=lambda: replies.append(
        request(server.path, b"PING\n"))) for _ in range(3)]
    for thread in threads:
        thread.start()
    handled = 0
    while handled < 3:
        handled += server.service()
    for thread in threads:
        thread.join(timeout=2)
    assert replies == ["PONG"] * 3


def test_server_request_without_newline_is_answered_on_close(server):
    def send():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(server.path)
        sock.sendall(b"PING")     # no newline
        sock.shutdown(socket.SHUT_WR)
        data = sock.recv(100)
        sock.close()
        return data
    result = []
    thread = threading.Thread(target=lambda: result.append(send()))
    thread.start()
    while not result:
        server.service()
    thread.join(timeout=2)
    assert result[0].strip() == b"PONG"


def test_server_client_disconnecting_mid_request(server):
    def send():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(server.path)
        sock.sendall(b"PIN")
        sock.close()
    thread = threading.Thread(target=send)
    thread.start()
    thread.join(timeout=2)
    while server.service() == 0:
        pass
    assert server.served == 1     # answered, no crash


def test_server_oversize_request(server):
    payload = b"TRIGGER " + b"x" * (control.MAX_REQUEST + 100) + b"\n"
    result = []
    thread = threading.Thread(target=lambda: result.append(
        request(server.path, payload)))
    thread.start()
    while not result:
        server.service()
    thread.join(timeout=2)
    assert result[0] == "ERR request too large"


def test_server_empty_request(server):
    def send():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(server.path)
        sock.shutdown(socket.SHUT_WR)
        data = sock.recv(100)
        sock.close()
        return data
    result = []
    thread = threading.Thread(target=lambda: result.append(send()))
    thread.start()
    while not result:
        server.service()
    thread.join(timeout=2)
    assert result[0].strip() == b"ERR empty command"


def test_service_on_unstarted_server_is_a_no_op(tmp_path, target):
    srv = control.ControlServer(str(tmp_path / "x"), target)
    assert srv.service() == 0
    with pytest.raises(RuntimeError):
        srv.fileno()
    srv.close()


def test_start_replaces_a_stale_socket_file(tmp_path, target):
    path = tmp_path / "control"
    path.write_text("stale")
    srv = control.ControlServer(str(path), target, group=None)
    srv.start()
    try:
        assert os.path.exists(srv.path)
    finally:
        srv.close()
    assert not os.path.exists(srv.path)


def test_start_creates_the_runtime_directory(tmp_path, target):
    srv = control.ControlServer(str(tmp_path / "run" / "control"), target, group=None)
    srv.start()
    try:
        assert os.path.isdir(str(tmp_path / "run"))
    finally:
        srv.close()


def test_missing_group_is_logged_not_fatal(tmp_path, target):
    class Logger:
        def __init__(self):
            self.messages = []

        def warning(self, fmt, *args):
            self.messages.append(fmt % args)

    logger = Logger()
    srv = control.ControlServer(str(tmp_path / "control"), target,
                                group="definitely-not-a-real-group",
                                logger=logger)
    srv.start()
    srv.close()
    assert any("P7" in message for message in logger.messages)


def test_chown_failure_is_logged_not_fatal(tmp_path, target, monkeypatch):
    class Logger:
        def __init__(self):
            self.messages = []

        def warning(self, fmt, *args):
            self.messages.append(fmt % args)

    logger = Logger()
    monkeypatch.setattr(control.os, "chown",
                        lambda *a: (_ for _ in ()).throw(PermissionError("nope")))
    monkeypatch.setattr(control.grp, "getgrnam",
                        lambda name: type("G", (), {"gr_gid": 0})())
    srv = control.ControlServer(str(tmp_path / "control"), target,
                                group="root", logger=logger)
    srv.start()
    srv.close()
    assert any("chown" in message for message in logger.messages)


def test_chmod_failure_is_logged_not_fatal(tmp_path, target, monkeypatch):
    messages = []
    monkeypatch.setattr(control.os, "chmod",
                        lambda *a: (_ for _ in ()).throw(PermissionError("nope")))
    srv = control.ControlServer(
        str(tmp_path / "control"), target, group=None,
        logger=type("L", (), {"warning": lambda self, fmt, *a: messages.append(fmt % a)})())
    srv.start()
    srv.close()
    assert any("chmod" in message for message in messages)


def test_serve_connection_contains_exceptions(server, monkeypatch):
    class BadConn:
        def settimeout(self, value):
            raise RuntimeError("no timeout for you")

        def close(self):
            pass
    server.serve_connection(BadConn())
    assert server.errors == 1


def test_serve_connection_tolerates_a_dead_client(server, monkeypatch):
    class DeadConn:
        def settimeout(self, value):
            pass

        def recv(self, size):
            return b"PING\n"

        def sendall(self, data):
            raise BrokenPipeError()

        def close(self):
            pass
    server.serve_connection(DeadConn())
    assert server.served == 1
    assert server.errors == 0


def test_read_timeout_is_reported(server):
    class SlowConn:
        def settimeout(self, value):
            pass

        def recv(self, size):
            raise socket.timeout()

        def sendall(self, data):
            self.sent = data

        def close(self):
            pass
    conn = SlowConn()
    server.serve_connection(conn)
    assert conn.sent.strip() == b"ERR request timed out"


def test_read_error_is_reported(server):
    class BrokenConn:
        def settimeout(self, value):
            pass

        def recv(self, size):
            raise OSError("ECONNRESET")

        def sendall(self, data):
            self.sent = data

        def close(self):
            pass
    conn = BrokenConn()
    server.serve_connection(conn)
    assert conn.sent.startswith(b"ERR read failed")


def test_accept_error_is_contained(server):
    class BrokenSock:
        def accept(self):
            raise OSError(13, "permission denied")

        def close(self):
            pass
    server.sock.close()
    server.sock = BrokenSock()
    assert server.service() == 0
    assert server.errors == 1


def test_client_against_a_missing_socket(tmp_path):
    client = control.ControlClient(str(tmp_path / "gone"))
    with pytest.raises(OSError):
        client.request("PING")


def test_socket_path_without_a_directory(tmp_path, target, monkeypatch):
    monkeypatch.chdir(tmp_path)
    srv = control.ControlServer("control", target, group=None)
    srv.start()
    try:
        assert (tmp_path / "control").exists()
    finally:
        srv.close()


def test_accept_interrupted_by_a_signal_is_retried_later(server):
    class InterruptedSock:
        def accept(self):
            raise InterruptedError()

        def close(self):
            pass
    server.sock.close()
    server.sock = InterruptedSock()
    assert server.service() == 0
    assert server.errors == 0


def test_accept_connection_aborted_is_not_an_error(server):
    import errno as errno_module

    class AbortedSock:
        def accept(self):
            raise OSError(errno_module.ECONNABORTED, "aborted")

        def close(self):
            pass
    server.sock.close()
    server.sock = AbortedSock()
    assert server.service() == 0
    assert server.errors == 0


def test_client_handles_a_server_that_closes_without_replying(tmp_path):
    """A reply-less close yields an empty string rather than hanging."""
    path = str(tmp_path / "silent")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)

    def accept_and_close():
        conn, _ = listener.accept()
        conn.recv(100)
        conn.close()

    thread = threading.Thread(target=accept_and_close, daemon=True)
    thread.start()
    try:
        assert control.ControlClient(path).request("PING") == ""
    finally:
        thread.join(timeout=2)
        listener.close()


def test_client_reads_a_reply_split_across_packets(tmp_path):
    path = str(tmp_path / "chunked")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)

    def serve():
        import time
        conn, _ = listener.accept()
        conn.recv(100)
        conn.sendall(b"PO")
        time.sleep(0.05)      # force two distinct recv() calls on the client
        conn.sendall(b"NG\n")
        conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert control.ControlClient(path).request("PING") == "PONG"
    finally:
        thread.join(timeout=2)
        listener.close()


def test_service_stops_at_max_connections(server):
    """The loop is bounded so one busy client cannot monopolise the daemon."""
    sockets = []
    for _ in range(2):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(server.path)
        sock.sendall(b"PING\n")
        sockets.append(sock)
    try:
        assert server.service(max_connections=1) == 1
        assert server.service(max_connections=1) == 1
        assert server.service(max_connections=1) == 0
    finally:
        for sock in sockets:
            sock.close()


def test_start_rejects_an_over_long_socket_path(tmp_path, target):
    long_path = str(tmp_path / ("x" * 200))
    srv = control.ControlServer(long_path, target, group=None)
    with pytest.raises(control.ControlSocketError) as exc:
        srv.start()
    assert "kernel limit" in str(exc.value)
    assert srv.sock is None


def test_start_reports_an_undirectable_runtime_directory(tmp_path, target,
                                                         monkeypatch):
    monkeypatch.setattr(control.os, "makedirs",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("nope")))
    srv = control.ControlServer(str(tmp_path / "run" / "control"), target,
                                group=None)
    with pytest.raises(control.ControlSocketError) as exc:
        srv.start()
    assert "cannot create" in str(exc.value)


def test_start_reports_a_bind_failure(tmp_path, target, monkeypatch):
    class UnbindableSocket:
        def bind(self, path):
            raise OSError(13, "permission denied")

        def close(self):
            self.closed = True

    unbindable = UnbindableSocket()
    monkeypatch.setattr(control.socket, "socket", lambda *a, **k: unbindable)
    srv = control.ControlServer(str(tmp_path / "control"), target, group=None)
    with pytest.raises(control.ControlSocketError) as exc:
        srv.start()
    assert "cannot bind" in str(exc.value)
    assert unbindable.closed is True      # no leaked fd on the failure path
