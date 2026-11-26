"""USB CDC newline-delimited JSON serial transport and port locking for AEGIS-LoRa.

Gracefully handles missing ``pyserial`` at import time so unit tests and
stream/pipe transports operate with Python stdlib only. ``SerialDependencyError``
is raised only when attempting to open a real serial device without ``pyserial``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import select
import struct
import tempfile
import time
from typing import Any, Callable, Protocol

try:
    import serial  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - tested via explicit monkeypatch/fallback
    serial = None  # type: ignore[assignment]

try:
    import termios  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]

MAX_REQUEST_BYTES = 2560
MAX_REPLY_BYTES = 4096
DEFAULT_BAUDRATE = 115200


def default_state_dir() -> Path:
    """Return a stable, CWD-independent user-private runtime state directory."""
    env_dir = os.environ.get("AEGIS_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        rt_path = Path(xdg_runtime)
        if rt_path.is_dir() and os.access(rt_path, os.W_OK | os.X_OK):
            return rt_path / "aegis-lora"

    try:
        home = Path.home()
        if home.is_dir() and os.access(home, os.W_OK | os.X_OK):
            return home / ".local" / "state" / "aegis-lora"
    except RuntimeError:
        pass

    uid = os.getuid() if hasattr(os, "getuid") else "user"
    return Path(tempfile.gettempdir()) / f"aegis-lora-{uid}"


DEFAULT_LOCK_DIR = default_state_dir() / "locks"


class SerialLinkError(RuntimeError):
    """Base error for serial transport operations."""


class SerialDependencyError(SerialLinkError):
    """Raised when ``pyserial`` is required to open a real serial port."""


class PortBusyError(SerialLinkError):
    """Raised when another process or handle holds the port lock (PORT_BUSY)."""

    code = "PORT_BUSY"


class FrameTooLargeError(SerialLinkError, ValueError):
    """Raised when a JSON request exceeds 1024 B or reply exceeds 4096 B."""


class ProtocolError(SerialLinkError):
    """Raised on malformed JSON or unexpected protocol frames."""


class CommandError(SerialLinkError):
    """Raised when the board returns ``{"ok": false, ...}``."""

    def __init__(self, error: str, reply: dict[str, Any]) -> None:
        super().__init__(error)
        self.error = error
        self.reply = reply


@dataclass(frozen=True, slots=True)
class DiscoveredPort:
    """Represents a discovered USB CDC serial device."""

    path: str
    realpath: str
    by_id: str | None = None


def _natural_sort_key(text: str) -> list[int | str]:
    parts = re.split(r"(\d+)", text)
    return [int(p) if p.isdigit() else p for p in parts]


def discover_ports(
    by_id_dir: str | Path = "/dev/serial/by-id",
    dev_dir: str | Path = "/dev",
) -> list[DiscoveredPort]:
    """Discover ``/dev/serial/by-id/*`` and ``/dev/ttyACM*`` ports without duplicates."""
    discovered: list[DiscoveredPort] = []
    seen_realpaths: set[str] = set()

    by_id_path = Path(by_id_dir)
    if by_id_path.is_dir():
        for entry in sorted(by_id_path.iterdir(), key=lambda p: _natural_sort_key(p.name)):
            if entry.is_symlink() or entry.is_char_device() or entry.exists():
                real = os.path.realpath(entry)
                if real in seen_realpaths:
                    continue
                seen_realpaths.add(real)
                discovered.append(
                    DiscoveredPort(
                        path=str(entry),
                        realpath=real,
                        by_id=entry.name,
                    )
                )

    dev_path = Path(dev_dir)
    if dev_path.is_dir():
        prefixes = ("ttyACM",)
        if platform.system() == "Darwin":
            prefixes = ("ttyACM", "cu.usbmodem")
        acm_entries = sorted(
            (p for p in dev_path.iterdir() if p.name.startswith(prefixes)),
            key=lambda p: _natural_sort_key(p.name),
        )
        for entry in acm_entries:
            real = os.path.realpath(entry)
            if real in seen_realpaths:
                continue
            seen_realpaths.add(real)
            discovered.append(
                DiscoveredPort(
                    path=str(entry),
                    realpath=real,
                    by_id=None,
                )
            )

    return discovered


class PortLock:
    """Exclusive non-blocking ``flock`` lockfile per serial port in state ``locks/`` dir."""

    def __init__(self, port: str, lock_dir: str | Path = DEFAULT_LOCK_DIR) -> None:
        self.port = port
        self.lock_dir = Path(lock_dir)
        canonical = os.path.realpath(port) if os.path.exists(port) else port
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(canonical).name).strip("_") or "port"
        self.lock_path = self.lock_dir / f"{safe}_{digest}.lock"
        self._fd: int | None = None

    def acquire(self) -> PortLock:
        """Acquire exclusive lock or raise :class:`PortBusyError` on contention."""
        if self._fd is not None:
            return self
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.lock_dir, 0o700)
        except OSError:
            pass
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise PortBusyError(
                    f"PORT_BUSY: serial port {self.port!r} is already locked ({self.lock_path})"
                ) from exc
            raise
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"pid={os.getpid()} port={self.port}\n".encode("utf-8"))
        self._fd = fd
        return self

    def release(self) -> None:
        """Release the exclusive lockfile if held."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> PortLock:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


class ByteLineTransport(Protocol):
    """Abstract line-oriented transport used by :class:`SerialLink`."""

    def write_line(self, line: bytes) -> None: ...

    def read_line(self, timeout_s: float, max_bytes: int) -> bytes: ...

    def close(self) -> None: ...


class StreamTransport:
    """Line transport backed by binary streams, OS pipes, or in-memory test streams."""

    def __init__(self, rx: Any, tx: Any, *, close_streams: bool = False) -> None:
        self._rx = rx
        self._tx = tx
        self._close_streams = close_streams
        self._buf = bytearray()
        self._rx_fd = self._detect_fd(rx)

    @staticmethod
    def _detect_fd(stream: Any) -> int | None:
        if isinstance(stream, io.BytesIO):
            return None
        fileno_fn = getattr(stream, "fileno", None)
        if fileno_fn is None:
            return None
        try:
            fd = fileno_fn()
        except (AttributeError, OSError, io.UnsupportedOperation):
            return None
        return fd if isinstance(fd, int) and fd >= 0 else None

    def write_line(self, line: bytes) -> None:
        self._tx.write(line)
        flush = getattr(self._tx, "flush", None)
        if callable(flush):
            flush()

    def read_line(self, timeout_s: float, max_bytes: int) -> bytes:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            nl_idx = self._buf.find(b"\n")
            if nl_idx != -1:
                line = bytes(self._buf[: nl_idx + 1])
                del self._buf[: nl_idx + 1]
                if len(line.rstrip(b"\r\n")) > max_bytes:
                    raise FrameTooLargeError(
                        f"Reply line exceeds {max_bytes} bytes ({len(line)} B)"
                    )
                return line

            if len(self._buf) > max_bytes + 1:
                raise FrameTooLargeError(
                    f"Reply line exceeds {max_bytes} bytes without newline"
                )

            if self._rx_fd is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for serial reply")
                readable, _, _ = select.select([self._rx_fd], [], [], remaining)
                if not readable:
                    raise TimeoutError("Timed out waiting for serial reply")
                chunk = os.read(self._rx_fd, 4096)
                if not chunk:
                    raise SerialLinkError("Serial stream closed (EOF)")
                self._buf.extend(chunk)
            else:
                raw_line = self._rx.readline(max_bytes + 2)
                if not raw_line:
                    raise SerialLinkError("Serial stream closed (EOF)")
                self._buf.extend(raw_line)
                if not raw_line.endswith(b"\n") and len(self._buf) > max_bytes + 1:
                    raise FrameTooLargeError(f"Reply line exceeds {max_bytes} bytes")
                if not raw_line.endswith(b"\n"):
                    raise SerialLinkError("Incomplete line at EOF")

    def close(self) -> None:
        if not self._close_streams:
            return
        for stream in (self._tx, self._rx):
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except OSError:
                    pass


class PySerialTransport:
    """Line transport backed by ``pyserial``."""

    def __init__(self, port: str, baudrate: int = DEFAULT_BAUDRATE, timeout_s: float = 5.0) -> None:
        if serial is None:
            raise SerialDependencyError(
                "pyserial is not installed; install with `pip install 'aegis_host[serial]'`"
            )
        self._ser = serial.Serial(port=port, baudrate=baudrate, timeout=timeout_s)

    def write_line(self, line: bytes) -> None:
        self._ser.write(line)
        self._ser.flush()

    def read_line(self, timeout_s: float, max_bytes: int) -> bytes:
        self._ser.timeout = max(0.01, timeout_s)
        raw = self._ser.read_until(b"\n", size=max_bytes + 2)
        if not raw:
            raise TimeoutError("Timed out waiting for serial reply")
        if not raw.endswith(b"\n"):
            if len(raw) > max_bytes + 1:
                raise FrameTooLargeError(f"Reply line exceeds {max_bytes} bytes")
            raise TimeoutError("Timed out before newline in serial reply")
        if len(raw.rstrip(b"\r\n")) > max_bytes:
            raise FrameTooLargeError(f"Reply line exceeds {max_bytes} bytes")
        return raw

    def close(self) -> None:
        self._ser.close()


class PosixSerialTransport:
    """Zero-dependency POSIX ``termios`` serial line transport (fallback when pyserial is absent)."""

    def __init__(self, port: str, baudrate: int = DEFAULT_BAUDRATE) -> None:
        if termios is None:
            raise SerialDependencyError("termios is unavailable on this platform")
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        self._fd: int | None = fd
        self._buf = bytearray()
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~(
                termios.IGNBRK
                | termios.BRKINT
                | termios.PARMRK
                | termios.ISTRIP
                | termios.INLCR
                | termios.IGNCR
                | termios.ICRNL
                | termios.IXON
                | termios.IXOFF
                | termios.IXANY
            )
            attrs[1] &= ~termios.OPOST
            attrs[2] &= ~(termios.CSIZE | termios.PARENB)
            attrs[2] |= termios.CS8 | termios.CLOCAL | termios.CREAD
            attrs[3] &= ~(
                termios.ECHO
                | termios.ECHONL
                | termios.ICANON
                | termios.ISIG
                | termios.IEXTEN
            )
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            baud_const = getattr(termios, f"B{baudrate}", None)
            if baud_const is not None:
                attrs[4] = baud_const
                attrs[5] = baud_const
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)

            # Assert DTR and RTS so Embassy USB CDC wait_connection() activates immediately.
            tiocmbis = getattr(termios, "TIOCMBIS", None)
            dtr = getattr(termios, "TIOCM_DTR", 0)
            rts = getattr(termios, "TIOCM_RTS", 0)
            if tiocmbis is not None and (dtr or rts):
                try:
                    fcntl.ioctl(fd, tiocmbis, struct.pack("I", dtr | rts))
                except OSError:
                    # PTYs and some virtual serial devices do not implement modem control bits.
                    pass
        except Exception:
            self.close()
            raise

    def write_line(self, line: bytes) -> None:
        if self._fd is None:
            raise SerialLinkError("PosixSerialTransport is closed")
        view = memoryview(line)
        sent = 0
        deadline = time.monotonic() + 5.0
        while sent < len(view):
            try:
                written = os.write(self._fd, view[sent:])
            except InterruptedError:
                continue
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out writing serial line")
                select.select([], [self._fd], [], remaining)
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out writing serial line")
                    select.select([], [self._fd], [], remaining)
                    continue
                raise SerialLinkError(f"Serial write failed: {exc}") from exc
            if written <= 0:
                raise SerialLinkError("Serial write returned 0 bytes")
            sent += written

    def read_line(self, timeout_s: float, max_bytes: int) -> bytes:
        if self._fd is None:
            raise SerialLinkError("PosixSerialTransport is closed")
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            nl_idx = self._buf.find(b"\n")
            if nl_idx != -1:
                line = bytes(self._buf[: nl_idx + 1])
                del self._buf[: nl_idx + 1]
                if len(line.rstrip(b"\r\n")) > max_bytes:
                    raise FrameTooLargeError(
                        f"Reply line exceeds {max_bytes} bytes ({len(line)} B)"
                    )
                return line

            if len(self._buf) > max_bytes + 1:
                raise FrameTooLargeError(
                    f"Reply line exceeds {max_bytes} bytes without newline"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for serial reply")
            readable, _, _ = select.select([self._fd], [], [], remaining)
            if not readable:
                raise TimeoutError("Timed out waiting for serial reply")
            try:
                chunk = os.read(self._fd, 4096)
            except InterruptedError:
                continue
            except BlockingIOError:
                continue
            except OSError as exc:
                raise SerialLinkError(f"Serial read failed: {exc}") from exc
            if not chunk:
                raise SerialLinkError("Serial port closed (EOF)")
            self._buf.extend(chunk)

    def close(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        os.close(fd)


class SerialLink:
    """Newline-delimited JSON RPC link with event queuing and optional port locking."""

    def __init__(
        self,
        transport: ByteLineTransport,
        *,
        lock: PortLock | None = None,
        default_timeout_s: float = 5.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._transport = transport
        self._lock = lock
        self._default_timeout_s = default_timeout_s
        self._on_event = on_event
        self._next_id = 1
        self.events: deque[dict[str, Any]] = deque()
        self._closed = False

    @classmethod
    def open_serial(
        cls,
        port: str,
        *,
        baudrate: int = DEFAULT_BAUDRATE,
        timeout_s: float = 5.0,
        lock_dir: str | Path = DEFAULT_LOCK_DIR,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> SerialLink:
        """Acquire exclusive lockfile and open a real serial port via pyserial or termios."""
        if serial is None and termios is None:
            raise SerialDependencyError(
                "Neither pyserial nor termios is available; install `pyserial`"
            )
        lock = PortLock(port, lock_dir=lock_dir).acquire()
        try:
            transport: ByteLineTransport
            if serial is not None:
                transport = PySerialTransport(port, baudrate=baudrate, timeout_s=timeout_s)
            else:
                transport = PosixSerialTransport(port, baudrate=baudrate)
        except Exception:
            lock.release()
            raise
        return cls(transport, lock=lock, default_timeout_s=timeout_s, on_event=on_event)

    @classmethod
    def from_streams(
        cls,
        rx: Any,
        tx: Any,
        *,
        port_name: str | None = None,
        lock_dir: str | Path = DEFAULT_LOCK_DIR,
        default_timeout_s: float = 5.0,
        close_streams: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> SerialLink:
        """Wrap binary streams/pipes in a :class:`SerialLink` without requiring ``pyserial``."""
        lock = PortLock(port_name, lock_dir=lock_dir).acquire() if port_name else None
        transport = StreamTransport(rx, tx, close_streams=close_streams)
        return cls(transport, lock=lock, default_timeout_s=default_timeout_s, on_event=on_event)

    def next_request_id(self) -> int:
        req_id = self._next_id
        self._next_id += 1
        return req_id

    def _record_event(self, payload: dict[str, Any]) -> None:
        self.events.append(payload)
        if self._on_event is not None:
            self._on_event(payload)

    def _read_json_line(self, timeout_s: float) -> dict[str, Any]:
        while True:
            raw = self._transport.read_line(timeout_s=timeout_s, max_bytes=MAX_REPLY_BYTES)
            text = raw.decode("utf-8", errors="strict").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ProtocolError(f"Invalid JSON from board: {exc}") from exc
            if not isinstance(obj, dict):
                raise ProtocolError(f"Expected JSON object from board, got {type(obj).__name__}")
            return obj

    def request(
        self,
        cmd: str,
        *,
        timeout_s: float | None = None,
        check_ok: bool = False,
        **params: Any,
    ) -> dict[str, Any]:
        """Send a JSON request and wait for the reply with matching ``id``.

        Any interleaved ``{"event": ...}`` frames received while waiting are
        pushed into ``self.events`` (and passed to ``on_event`` if set).
        """
        if self._closed:
            raise SerialLinkError("SerialLink is closed")
        req_id = self.next_request_id()
        payload: dict[str, Any] = {"id": req_id, "cmd": cmd}
        for key, value in params.items():
            if value is not None:
                payload[key] = value

        line_bytes = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line_bytes) > MAX_REQUEST_BYTES:
            raise FrameTooLargeError(
                f"Request exceeds {MAX_REQUEST_BYTES} bytes ({len(line_bytes)} B)"
            )

        self._transport.write_line(line_bytes)
        deadline = time.monotonic() + (
            self._default_timeout_s if timeout_s is None else timeout_s
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for reply to cmd={cmd!r} (id={req_id})")
            msg = self._read_json_line(remaining)
            if "event" in msg and msg.get("id") != req_id:
                self._record_event(msg)
                continue
            if msg.get("id") == req_id:
                if check_ok and msg.get("ok") is False:
                    raise CommandError(str(msg.get("error", "COMMAND_FAILED")), msg)
                return msg
            # Unsolicited message without matching id: queue as event if it has no id
            if "id" not in msg:
                self._record_event(msg)
                continue
            reply_id = msg.get("id")
            if isinstance(reply_id, int) and not isinstance(reply_id, bool) and reply_id < req_id:
                # Stale late reply from an earlier request that timed out host-side: discard.
                continue
            raise ProtocolError(
                f"Mismatched reply id {msg.get('id')!r} (expected {req_id})"
            )

    def poll_events(self, timeout_s: float = 0.05) -> list[dict[str, Any]]:
        """Read any immediately available unsolicited events until timeout."""
        collected: list[dict[str, Any]] = []
        while self.events:
            collected.append(self.events.popleft())
        if timeout_s <= 0:
            return collected
        try:
            msg = self._read_json_line(timeout_s)
        except TimeoutError:
            return collected
        if "event" in msg or "id" not in msg:
            if self._on_event is not None:
                self._on_event(msg)
            collected.append(msg)
        return collected

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._transport.close()
        finally:
            if self._lock is not None:
                self._lock.release()

    def __enter__(self) -> SerialLink:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
