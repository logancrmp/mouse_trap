"""Control socket: server, protocol and client (DOCUMENTATION.md §9, D11).

The daemon runs as root; the Pause-key client runs as the desktop user.  The
socket is the whole of that privilege boundary, so it is deliberately tiny:
line-oriented text, one command per connection, server replies and closes.

Hostile or broken input must never take the daemon down -- every request is
size-capped and every connection has a short timeout, so a stuck client cannot
stall the poll loop.
"""

from __future__ import annotations

import errno
import grp
import json
import os
import socket

MAX_REQUEST = 4096
SOCKET_TIMEOUT = 0.25
BACKLOG = 8

#: sun_path in struct sockaddr_un is 108 bytes on Linux, including the NUL.
MAX_SOCKET_PATH = 107


class ControlSocketError(Exception):
    """The control socket could not be created.  Fatal for the daemon, but
    reported as a sentence rather than a traceback."""

COMMANDS = ("TRIGGER", "STATUS", "PAUSE", "RESUME", "RELOAD", "PING")


def parse_command(line: str) -> tuple[str, str]:
    """Split a request into (VERB, argument).  Verb is upper-cased; the
    argument keeps its original case and internal spacing."""
    text = line.strip()
    if not text:
        return "", ""
    parts = text.split(None, 1)
    verb = parts[0].upper()
    arg = parts[1].strip() if len(parts) > 1 else ""
    return verb, arg


class ControlTarget:
    """What the dispatcher is allowed to ask the daemon to do."""

    def trigger(self, note: str) -> tuple[bool, str]:  # pragma: no cover - interface
        raise NotImplementedError

    def status(self) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def pause(self, seconds: float | None) -> tuple[bool, str]:  # pragma: no cover
        raise NotImplementedError

    def resume(self) -> tuple[bool, str]:  # pragma: no cover - interface
        raise NotImplementedError

    def reload(self) -> tuple[bool, str]:  # pragma: no cover - interface
        raise NotImplementedError


def dispatch(target: ControlTarget, line: str) -> str:
    """Pure protocol layer: request text in, reply text out.

    Never raises -- an exception inside the target becomes ``ERR``, because a
    control request must not be able to kill the daemon.
    """
    if len(line) > MAX_REQUEST:
        return "ERR request too large"
    verb, arg = parse_command(line)
    if not verb:
        return "ERR empty command"
    try:
        if verb == "PING":
            return "PONG"
        if verb == "TRIGGER":
            ok, detail = target.trigger(arg)
            return f"OK {detail}" if ok else f"ERR {detail}"
        if verb == "STATUS":
            return json.dumps(target.status(), default=str)
        if verb == "PAUSE":
            seconds = None
            if arg:
                try:
                    seconds = float(arg.split()[0])
                except ValueError:
                    return "ERR pause argument must be a number of seconds"
                if seconds <= 0:
                    return "ERR pause seconds must be positive"
            ok, detail = target.pause(seconds)
            return "OK" + (f" {detail}" if detail else "") if ok else f"ERR {detail}"
        if verb == "RESUME":
            ok, detail = target.resume()
            return "OK" + (f" {detail}" if detail else "") if ok else f"ERR {detail}"
        if verb == "RELOAD":
            ok, detail = target.reload()
            return "OK" + (f" {detail}" if detail else "") if ok else f"ERR {detail}"
    except Exception as exc:  # noqa: BLE001 - protocol must be crash-proof
        return f"ERR internal error: {exc!r}"
    return "ERR unknown command"


class ControlServer:
    """UNIX SOCK_STREAM listener, serviced from the daemon's poll loop."""

    def __init__(self, path: str, target: ControlTarget,
                 group: str | None = None, mode: int = 0o660,
                 logger=None):
        self.path = path
        self.target = target
        self.group = group
        self.mode = mode
        self.logger = logger
        self.sock: socket.socket | None = None
        self.served = 0
        self.errors = 0

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if len(self.path.encode()) > MAX_SOCKET_PATH:
            raise ControlSocketError(
                f"control socket path is {len(self.path.encode())} bytes; the "
                f"kernel limit is {MAX_SOCKET_PATH}. Shorten [control] "
                f"socket_path (the default /run/mouse_trap/control is fine).")
        directory = os.path.dirname(self.path)
        try:
            if directory:
                os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            raise ControlSocketError(
                f"cannot create {directory} for the control socket: {exc}") from exc
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        except OSError as exc:  # pragma: no cover - unusual FS state
            self._log(f"could not remove stale socket {self.path}: {exc}")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(self.path)
            sock.listen(BACKLOG)
        except OSError as exc:
            sock.close()
            raise ControlSocketError(
                f"cannot bind the control socket at {self.path}: {exc}") from exc
        sock.setblocking(False)
        self.sock = sock
        self._apply_permissions()

    def _apply_permissions(self) -> None:
        """0660 + the desktop user's group, so the Pause key can reach it.

        A wrong group makes the Pause key silently do nothing (P7), so both
        failures are logged loudly rather than swallowed.
        """
        try:
            os.chmod(self.path, self.mode)
        except OSError as exc:
            self._log(f"chmod {self.path} failed: {exc}")
        if not self.group:
            return
        try:
            gid = grp.getgrnam(self.group).gr_gid
        except KeyError:
            self._log(f"control socket group {self.group!r} does not exist "
                      f"(P7) -- the trigger key will not work")
            return
        try:
            os.chown(self.path, -1, gid)
        except OSError as exc:
            self._log(f"chown {self.path} to group {self.group} failed: {exc} "
                      f"-- the trigger key may not work")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def fileno(self) -> int:
        if self.sock is None:
            raise RuntimeError("control server not started")
        return self.sock.fileno()

    # -- servicing ----------------------------------------------------------

    def service(self, max_connections: int = 8) -> int:
        """Accept and answer up to ``max_connections`` pending clients."""
        if self.sock is None:
            return 0
        handled = 0
        while handled < max_connections:
            try:
                conn, _ = self.sock.accept()
            except BlockingIOError:
                break                      # no pending clients
            except InterruptedError:
                break                      # EINTR: retry on the next poll
            except OSError as exc:
                if exc.errno == errno.ECONNABORTED:
                    break                  # client vanished between poll and accept
                self.errors += 1
                self._log(f"accept failed: {exc}")
                break
            handled += 1
            self.serve_connection(conn)
        return handled

    def serve_connection(self, conn: socket.socket) -> None:
        """One request, one reply, close.  Errors are contained here."""
        try:
            conn.settimeout(SOCKET_TIMEOUT)
            reply = self._read_and_dispatch(conn)
            try:
                conn.sendall((reply + "\n").encode("utf-8", "replace"))
            except OSError:
                pass  # client hung up before reading the reply
            self.served += 1
        except Exception as exc:  # noqa: BLE001 - never propagate into the loop
            self.errors += 1
            self._log(f"control connection failed: {exc!r}")
        finally:
            try:
                conn.close()
            except OSError:  # pragma: no cover - close rarely fails
                pass

    def _read_and_dispatch(self, conn: socket.socket) -> str:
        chunks: list[bytes] = []
        size = 0
        while True:
            try:
                data = conn.recv(1024)
            except socket.timeout:
                return "ERR request timed out"
            except OSError as exc:
                return f"ERR read failed: {exc}"
            if not data:
                break                      # client disconnected mid-request
            chunks.append(data)
            size += len(data)
            if size > MAX_REQUEST:
                return "ERR request too large"
            if b"\n" in data:
                break
        raw = b"".join(chunks)
        if not raw:
            return "ERR empty command"
        line = raw.split(b"\n", 1)[0].decode("utf-8", "replace")
        return dispatch(self.target, line)

    def _log(self, message: str) -> None:
        if self.logger is not None:
            self.logger.warning("control: %s", message)


class ControlClient:
    """Client side.  Deliberately dependency-free and short-lived: this sits
    on the Pause key, so startup cost is the feature (DOCUMENTATION.md §7)."""

    def __init__(self, path: str, timeout: float = 2.0):
        self.path = path
        self.timeout = timeout

    def request(self, line: str) -> str:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.path)
            sock.sendall((line.rstrip("\n") + "\n").encode("utf-8"))
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            return b"".join(chunks).decode("utf-8", "replace").strip()
        finally:
            sock.close()
