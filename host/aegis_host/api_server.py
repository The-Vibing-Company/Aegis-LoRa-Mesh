"""Zero-trust local HTTP/JSON API daemon (`aegis serve`) for AEGIS-LoRa.

Exposes connected RP2350 boards over a ``0o600`` Unix Domain Socket (and
loopback-only TCP when requested) protected by a 256-bit Bearer token. Keeps all
keys, event rings, transcripts, and contact aliases strictly in RAM and clears
per-board sensitive state on lock, panic-wipe, disconnect, or shutdown.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
import errno
import hmac
import http.server
from importlib import resources
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import socketserver
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .api import AegisApiError, DEFAULT_SOCKET_PATH, DEFAULT_TOKEN_PATH, _unwrap_result
from .flasher import BootselDevice, FlashError, discover_bootsel_devices, flash_all, list_bundled_images
from .serial_link import CommandError, PortBusyError, SerialLink, SerialLinkError, discover_ports
from .tui import validate_tx_power
from .updater import UpdateError, apply_ota_update, check_for_update, detect_install_info

ALLOWED_TCP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_HTTP_BODY_BYTES = 16384
MAX_CUSTOM_BOARD_NAME = 32
MAX_FIRMWARE_LABEL_BYTES = 16
BOARD_NAMES_FILENAME = "board_names.json"
_CTRL_WS_RE = re.compile(r"[\r\n\t]+")
_MULTI_SPACE_RE = re.compile(r" {2,}")
EVENT_RING_SIZE = 256
EVENT_BUS_RING_SIZE = 512
MESSAGE_RING_SIZE = 500
MAX_EVENT_WAIT_SECS = 30.0
SSE_KEEPALIVE_SECS = 15.0
HOTPLUG_INTERVAL_SECS = 2.0
BOOTSEL_WAIT_TIMEOUT_SECS = 6.0
POST_FLASH_RESCAN_WAIT_SECS = 2.5
_BY_ID_SERIAL_RE = re.compile(r"_([0-9a-fA-F]{8,32})(?:-if\d+)?$")

_STATIC_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
}

_STATIC_CSP_HEADER = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "media-src 'self' blob:; connect-src 'self'"
)


def _derive_board_id(port: str, realpath: str, by_id: str | None) -> str:
    if by_id:
        match = _BY_ID_SERIAL_RE.search(by_id)
        if match:
            return match.group(1).lower()
    return Path(realpath or port).name


def _sanitize_board_name(raw: str) -> str:
    cleaned = _MULTI_SPACE_RE.sub(" ", _CTRL_WS_RE.sub(" ", raw)).strip()
    if len(cleaned) > MAX_CUSTOM_BOARD_NAME:
        raise AegisApiError(
            400,
            "BAD_REQUEST",
            f"Board name must be at most {MAX_CUSTOM_BOARD_NAME} characters",
        )
    return cleaned


def _truncate_utf8(text: str, max_bytes: int = MAX_FIRMWARE_LABEL_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    cut = encoded[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8").strip()
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def _current_app_version() -> str:
    from . import __version__

    return __version__


class EventBus:
    """Thread-safe global ring buffer and condition variable for SSE subscribers."""

    def __init__(self, maxlen: int = EVENT_BUS_RING_SIZE) -> None:
        self._cond = threading.Condition()
        self._ring: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._next_seq = 1

    def publish(
        self,
        event_type: str,
        board_id: str | None,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        ts_ms = int(time.time() * 1000)
        with self._cond:
            seq = self._next_seq
            self._next_seq += 1
            item: dict[str, Any] = {
                "seq": seq,
                "type": event_type,
                "board_id": board_id,
                "ts_ms": ts_ms,
                "data": data,
            }
            self._ring.append(item)
            self._cond.notify_all()
            return dict(item)

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def events_since(
        self,
        since: int = 0,
        *,
        board_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._cond:
            items = [
                dict(ev)
                for ev in self._ring
                if ev["seq"] > since and (board_id is None or ev.get("board_id") == board_id)
            ]
            return items, self._next_seq - 1

    def wait_since(
        self,
        since: int,
        timeout_s: float,
        *,
        board_id: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._cond:
            while True:
                if stop_event is not None and stop_event.is_set():
                    return [], self._next_seq - 1
                items = [
                    dict(ev)
                    for ev in self._ring
                    if ev["seq"] > since and (board_id is None or ev.get("board_id") == board_id)
                ]
                high_seq = self._next_seq - 1
                if items:
                    return items, high_seq
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return [], high_seq
                self._cond.wait(timeout=remaining)


@dataclass
class ManagedBoard:
    """Thread-safe handle and RAM-only event/transcript/alias state for one board."""

    board_id: str
    link: SerialLink
    port: str = ""
    realpath: str = ""
    by_id: str | None = None
    label: str = ""
    firmware_label: str = ""
    event_bus: EventBus | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    cond: threading.Condition = field(default_factory=threading.Condition)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=EVENT_RING_SIZE))
    messages: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MESSAGE_RING_SIZE))
    aliases: dict[int, str] = field(default_factory=dict)
    next_seq: int = 1
    next_msg_id: int = 1

    def append_events(self, raw_events: list[dict[str, Any]]) -> None:
        if not raw_events:
            return
        ts_ms = int(time.time() * 1000)
        recorded_items: list[dict[str, Any]] = []
        recorded_msgs: list[dict[str, Any]] = []
        with self.cond:
            for ev in raw_events:
                item = dict(ev)
                item["seq"] = self.next_seq
                item["ts_ms"] = ts_ms
                self.next_seq += 1
                self.events.append(item)
                recorded_items.append(item)
                if item.get("event") == "received":
                    msg_id = self.next_msg_id
                    self.next_msg_id += 1
                    msg = {
                        "msg_id": msg_id,
                        "direction": "rx",
                        "contact_id": int(item.get("contact_id", 0)),
                        "text": str(item.get("text", "")),
                        "status": "received",
                        "n": item.get("n"),
                        "epoch": item.get("epoch"),
                        "ts_ms": ts_ms,
                    }
                    self.messages.append(msg)
                    recorded_msgs.append(dict(msg))
            self.cond.notify_all()

        if self.event_bus is not None:
            for msg in recorded_msgs:
                self.event_bus.publish("message_recorded", self.board_id, msg)
            for item in recorded_items:
                ev_type = item.get("event")
                if isinstance(ev_type, str) and ev_type:
                    self.event_bus.publish(ev_type, self.board_id, dict(item))

    def record_tx_message(self, contact_id: int, text: str) -> dict[str, Any]:
        ts_ms = int(time.time() * 1000)
        with self.cond:
            msg_id = self.next_msg_id
            self.next_msg_id += 1
            msg = {
                "msg_id": msg_id,
                "direction": "tx",
                "contact_id": int(contact_id),
                "text": text,
                "status": "sending",
                "n": None,
                "epoch": None,
                "ts_ms": ts_ms,
            }
            self.messages.append(msg)
            snapshot = dict(msg)
        if self.event_bus is not None:
            self.event_bus.publish("message_recorded", self.board_id, dict(snapshot))
        return snapshot

    def update_tx_message(
        self,
        msg_id: int,
        *,
        status: str,
        n: int | None = None,
        epoch: int | None = None,
    ) -> dict[str, Any] | None:
        snapshot: dict[str, Any] | None = None
        with self.cond:
            for msg in self.messages:
                if msg["msg_id"] == msg_id:
                    msg["status"] = status
                    if n is not None:
                        msg["n"] = n
                    if epoch is not None:
                        msg["epoch"] = epoch
                    snapshot = dict(msg)
                    break
        if snapshot is not None and self.event_bus is not None:
            self.event_bus.publish("message_recorded", self.board_id, dict(snapshot))
        return snapshot

    def list_messages(self, contact_id: int | None = None) -> list[dict[str, Any]]:
        with self.cond:
            return [
                dict(m)
                for m in self.messages
                if contact_id is None or m["contact_id"] == contact_id
            ]

    def clear_messages(self, contact_id: int | None = None) -> None:
        with self.cond:
            if contact_id is None:
                self.messages.clear()
            else:
                cid = int(contact_id)
                kept = [m for m in self.messages if m.get("contact_id") != cid]
                self.messages.clear()
                self.messages.extend(kept)

    def set_alias(self, contact_id: int, alias: str) -> str:
        cid = int(contact_id)
        cleaned = alias.strip()
        with self.cond:
            if cleaned:
                self.aliases[cid] = cleaned
            else:
                self.aliases.pop(cid, None)
        if self.event_bus is not None:
            self.event_bus.publish(
                "alias_updated",
                self.board_id,
                {"contact_id": cid, "alias": cleaned},
            )
        return cleaned

    def get_alias(self, contact_id: int) -> str:
        with self.cond:
            return self.aliases.get(int(contact_id), "")

    def clear_events(self) -> None:
        with self.cond:
            self.events.clear()
            self.cond.notify_all()

    def clear_sensitive_state(self) -> None:
        """Clear all RAM-only plaintext transcripts, aliases, and event buffers."""
        with self.cond:
            self.events.clear()
            self.messages.clear()
            self.aliases.clear()
            self.cond.notify_all()

    def drain_link_events(self) -> None:
        drained: list[dict[str, Any]] = []
        while self.link.events:
            drained.append(self.link.events.popleft())
        if drained:
            self.append_events(drained)

    def events_since(self, since: int, wait_s: float) -> tuple[list[dict[str, Any]], int]:
        clamped_wait = max(0.0, min(MAX_EVENT_WAIT_SECS, wait_s))
        deadline = time.monotonic() + clamped_wait
        with self.cond:
            while True:
                items = [dict(ev) for ev in self.events if ev["seq"] > since]
                if items or clamped_wait <= 0:
                    return items, self.next_seq - 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return items, self.next_seq - 1
                self.cond.wait(timeout=remaining)

    def metadata(self) -> dict[str, Any]:
        with self.cond:
            buffered = len(self.events)
            last_seq = self.next_seq - 1
        return {
            "board_id": self.board_id,
            "port": self.port,
            "realpath": self.realpath,
            "by_id": self.by_id,
            "label": self.label,
            "firmware_label": self.firmware_label,
            "buffered_events": buffered,
            "last_seq": last_seq,
        }


def _friendly_port_error(port: str, exc: Exception) -> str:
    if isinstance(exc, PortBusyError):
        return f"Port {port} is busy (already open by another process)"
    if isinstance(exc, PermissionError) or (
        isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM)
    ):
        return (
            f"Permission denied opening {port}. On Linux, add your user to the dialout "
            "group and re-login: sudo usermod -aG dialout $USER && newgrp dialout"
        )
    return f"{port}: {exc}"


class BoardRegistry:
    """Tracks connected :class:`ManagedBoard` handles and polls unsolicited USB events."""

    def __init__(
        self,
        *,
        timeout_s: float = 15.0,
        event_bus: EventBus | None = None,
        names_path: str | Path | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self.event_bus = event_bus or EventBus()
        self._guard = threading.RLock()
        self._boards: list[ManagedBoard] = []
        self._port_errors: list[dict[str, str]] = []
        self._stop_event = threading.Event()
        self._poller: threading.Thread | None = None
        self._names_path: Path | None = Path(names_path) if names_path is not None else None
        self._custom_names: dict[str, str] = {}
        if self._names_path is not None:
            self._load_custom_names_locked()

    def _load_custom_names_locked(self) -> None:
        if self._names_path is None or not self._names_path.is_file():
            return
        try:
            raw = json.loads(self._names_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        loaded: dict[str, str] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, str):
                cleaned = _MULTI_SPACE_RE.sub(" ", _CTRL_WS_RE.sub(" ", v)).strip()[:MAX_CUSTOM_BOARD_NAME]
                if cleaned:
                    loaded[k] = cleaned
        self._custom_names = loaded

    def _save_custom_names_locked(self) -> None:
        if self._names_path is None:
            return
        _ensure_private_dir(self._names_path.parent)
        tmp = self._names_path.parent / f".{self._names_path.name}.{os.getpid()}.tmp"
        payload = json.dumps(self._custom_names, indent=2, sort_keys=True) + "\n"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, self._names_path)
        try:
            os.chmod(self._names_path, 0o600)
        except OSError:
            pass

    def configure_names_path(self, path: str | Path) -> None:
        """Bind a persistent ``board_names.json`` store if not already configured."""
        with self._guard:
            if self._names_path is not None:
                return
            self._names_path = Path(path)
            self._load_custom_names_locked()
            for board in self._boards:
                custom = self._custom_names.get(board.board_id)
                if custom:
                    board.label = custom

    def get_custom_name(self, board_id: str) -> str:
        with self._guard:
            return self._custom_names.get(board_id, "")

    def set_custom_name(self, board_ref: str, raw_name: str, *, publish: bool = True) -> dict[str, str]:
        cleaned = _sanitize_board_name(raw_name)
        with self._guard:
            board = self.resolve(board_ref)
            if cleaned:
                self._custom_names[board.board_id] = cleaned
                board.label = cleaned
            else:
                self._custom_names.pop(board.board_id, None)
                board.label = board.firmware_label
            self._save_custom_names_locked()
            result = {
                "board_id": board.board_id,
                "label": board.label,
                "firmware_label": board.firmware_label,
            }
            boards_snapshot = self.list_boards()
            errors_snapshot = self.list_port_errors()
        if publish:
            self.event_bus.publish("board_renamed", board.board_id, dict(result))
            self.event_bus.publish(
                "boards_changed",
                None,
                {"boards": boards_snapshot, "port_errors": errors_snapshot},
            )
        return result

    def list_port_errors(self) -> list[dict[str, str]]:
        with self._guard:
            return [dict(e) for e in self._port_errors]

    def add_board(
        self,
        board_id: str,
        link: SerialLink,
        *,
        port: str = "",
        realpath: str = "",
        by_id: str | None = None,
        label: str = "",
    ) -> ManagedBoard:
        with self._guard:
            if any(b.board_id == board_id for b in self._boards):
                raise ValueError(f"Duplicate board_id {board_id!r}")
            custom = self._custom_names.get(board_id, "")
            board = ManagedBoard(
                board_id=board_id,
                link=link,
                port=port or board_id,
                realpath=realpath or port or board_id,
                by_id=by_id,
                label=custom or label,
                firmware_label=label,
                event_bus=self.event_bus,
            )
            self._boards.append(board)
            return board

    def open_ports(self, ports: list[str] | None = None) -> list[dict[str, Any]]:
        if ports is None:
            # Prune vanished or re-enumerated physical /dev/* boards before re-scanning
            vanished_ids: list[str] = []
            with self._guard:
                for b in self._boards:
                    if b.realpath.startswith("/dev/"):
                        if not Path(b.realpath).exists():
                            vanished_ids.append(b.board_id)
                        elif b.port.startswith("/dev/") and Path(b.port).exists() and os.path.realpath(b.port) != b.realpath:
                            vanished_ids.append(b.board_id)
            for bid in vanished_ids:
                self.remove(bid)

            discovered = discover_ports()
            targets = [(p.path, p.realpath, p.by_id) for p in discovered]
        else:
            targets = [(p, os.path.realpath(p) if os.path.exists(p) else p, None) for p in ports]

        with self._guard:
            existing_reals = {b.realpath for b in self._boards}
            existing_ids = {b.board_id for b in self._boards}

        errors: list[dict[str, str]] = []
        probe_timeout = 2.0 if ports is None else self._timeout_s

        for path, realpath, by_id in targets:
            if realpath in existing_reals:
                continue
            base_id = _derive_board_id(path, realpath, by_id)
            board_id = base_id
            suffix = 2
            while board_id in existing_ids:
                board_id = f"{base_id}_{suffix}"
                suffix += 1
            try:
                link = SerialLink.open_serial(path, timeout_s=self._timeout_s)
            except Exception as exc:
                errors.append({"port": path, "error": _friendly_port_error(path, exc)})
                continue

            label = ""
            probe_ok = False
            try:
                st = _unwrap_result(link.request("status", timeout_s=probe_timeout))
                if isinstance(st, dict) and any(
                    k in st
                    for k in ("provisioned", "firmware_version", "board", "radio_available", "unlocked")
                ):
                    probe_ok = True
                    if isinstance(st.get("label"), str):
                        label = st["label"]
            except Exception as exc:
                if ports is None:
                    try:
                        link.close()
                    except Exception:
                        pass
                    errors.append(
                        {"port": path, "error": f"Skipped non-AEGIS or unresponsive port {path}: {exc}"}
                    )
                    continue

            if ports is None and not probe_ok:
                try:
                    link.close()
                except Exception:
                    pass
                errors.append(
                    {"port": path, "error": f"Skipped {path}: device is not AEGIS-LoRa firmware"}
                )
                continue

            board = self.add_board(
                board_id,
                link,
                port=path,
                realpath=realpath,
                by_id=by_id,
                label=label,
            )
            board.drain_link_events()
            existing_reals.add(realpath)
            existing_ids.add(board_id)

        with self._guard:
            self._port_errors = errors
        return self.list_boards()

    def list_boards(self) -> list[dict[str, Any]]:
        with self._guard:
            return [b.metadata() for b in self._boards]

    def snapshot_boards(self) -> list[ManagedBoard]:
        with self._guard:
            return list(self._boards)

    def resolve(self, ref: str) -> ManagedBoard:
        with self._guard:
            for b in self._boards:
                if b.board_id == ref:
                    return b
            label_matches = [b for b in self._boards if b.label and b.label == ref]
            if len(label_matches) == 1:
                return label_matches[0]
            if len(label_matches) > 1:
                raise AegisApiError(409, "AMBIGUOUS_BOARD", f"Multiple boards share label {ref!r}")
            for b in self._boards:
                if Path(b.port).name == ref or Path(b.realpath).name == ref:
                    return b
            if ref.isdigit():
                idx = int(ref)
                if 0 <= idx < len(self._boards):
                    return self._boards[idx]
        raise AegisApiError(404, "BOARD_NOT_FOUND", f"Unknown board reference {ref!r}")

    def remove(self, board_id: str) -> None:
        removed: ManagedBoard | None = None
        with self._guard:
            for idx, b in enumerate(self._boards):
                if b.board_id == board_id:
                    removed = self._boards.pop(idx)
                    break
        if removed is not None:
            removed.clear_sensitive_state()
            try:
                removed.link.close()
            except Exception:
                pass

    def close_all(self) -> None:
        self.stop_poller()
        with self._guard:
            boards = list(self._boards)
            self._boards.clear()
        for b in boards:
            b.clear_sensitive_state()
            try:
                b.link.close()
            except Exception:
                pass

    def poll_once(self) -> None:
        with self._guard:
            boards = list(self._boards)
        for board in boards:
            if not board.lock.acquire(blocking=False):
                continue
            try:
                polled = board.link.poll_events(0.01)
                board.drain_link_events()
                if polled:
                    board.append_events(polled)
            except Exception:
                pass
            finally:
                board.lock.release()

    def start_poller(self, interval_s: float = 0.1) -> None:
        if self._poller is not None and self._poller.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.wait(interval_s):
                self.poll_once()

        self._poller = threading.Thread(target=_loop, name="aegis-event-poller", daemon=True)
        self._poller.start()

    def stop_poller(self) -> None:
        self._stop_event.set()
        if self._poller is not None and self._poller.is_alive():
            self._poller.join(timeout=2.0)
        self._poller = None


class _ThreadingUnixHttpServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class _ThreadingTcpHttpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True


def _map_command_error(code: str) -> int:
    if code in ("LOCKED", "VAULT_WIPED", "UNLOCK_FAILED"):
        return 403
    if code in ("CONTACT_NOT_FOUND",):
        return 404
    if code in ("ALREADY_PROVISIONED", "DUPLICATE_CONTACT", "RADIO_MUST_BE_OFF", "BUSY"):
        return 409
    return 400


def _resolve_web_root(web_dir: str | Path | None, serve_bundled_web: bool) -> Any | None:
    if web_dir is not None:
        return Path(web_dir).resolve()
    if serve_bundled_web:
        try:
            root = resources.files("aegis_host").joinpath("web_assets")
            if root.is_dir():
                return root
        except Exception:
            return None
    return None


def _guess_mime_type(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in _STATIC_MIME_TYPES:
        return _STATIC_MIME_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _make_handler(
    server_owner: AegisApiServer,
) -> type[http.server.BaseHTTPRequestHandler]:
    registry = server_owner.registry
    token = server_owner.token
    explicit_ports = server_owner._explicit_ports
    event_bus = server_owner.event_bus
    stop_event = server_owner._stop_event
    web_root = _resolve_web_root(server_owner._web_dir, server_owner._serve_bundled_web)
    expected_auth = f"Bearer {token}"

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self) -> str:
            return "local"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static_bytes(self, status_code: int, content_type: str, data: bytes) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", _STATIC_CSP_HEADER)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _check_auth(self) -> bool:
            header = self.headers.get("Authorization", "")
            if hmac.compare_digest(header, expected_auth):
                return True
            self._send_json(
                401,
                {"ok": False, "error": "UNAUTHORIZED", "detail": "Invalid or missing Bearer token"},
            )
            return False

        def _check_sse_auth(self, qs: dict[str, list[str]]) -> bool:
            header = self.headers.get("Authorization", "")
            if hmac.compare_digest(header, expected_auth):
                return True
            q_token = qs.get("token", [""])[0]
            if q_token and hmac.compare_digest(q_token, token):
                return True
            self._send_json(
                401,
                {"ok": False, "error": "UNAUTHORIZED", "detail": "Invalid or missing Bearer token"},
            )
            return False

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise AegisApiError(400, "BAD_REQUEST", "Invalid Content-Length") from exc
            if length < 0 or length > MAX_HTTP_BODY_BYTES:
                raise AegisApiError(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    f"Body exceeds {MAX_HTTP_BODY_BYTES} bytes",
                )
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AegisApiError(400, "BAD_REQUEST", f"Invalid JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise AegisApiError(400, "BAD_REQUEST", "JSON body must be an object")
            return parsed

        def _rpc_board(
            self,
            board: ManagedBoard,
            cmd: str,
            *,
            timeout_s: float = 15.0,
            clear_sensitive_on_ok: bool = False,
            remove_after_ok: bool = False,
            update_label: str | None = None,
            **params: Any,
        ) -> dict[str, Any]:
            with board.lock:
                reply = board.link.request(cmd, timeout_s=timeout_s, check_ok=True, **params)
                board.drain_link_events()
                result = _unwrap_result(reply)
                if update_label:
                    board.firmware_label = update_label
                elif isinstance(result.get("label"), str) and result["label"]:
                    board.firmware_label = result["label"]
                custom = registry.get_custom_name(board.board_id)
                board.label = custom or board.firmware_label or board.label
                if cmd == "status" and isinstance(result, dict):
                    result = dict(result)
                    result["firmware_label"] = board.firmware_label or str(result.get("label") or "")
                    if board.label:
                        result["label"] = board.label
            if clear_sensitive_on_ok:
                board.clear_sensitive_state()
            if remove_after_ok:
                registry.remove(board.board_id)
            return result

        def _serve_sse(self, *, board_id: str | None, since: int) -> None:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.flush()

            def _write_chunk(chunk: str) -> bool:
                try:
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                    return True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return False

            def _format_event(ev: dict[str, Any]) -> str:
                payload = json.dumps(ev, separators=(",", ":"))
                return f"id: {ev['seq']}\nevent: {ev['type']}\ndata: {payload}\n\n"

            cursor = since
            initial, high_seq = event_bus.events_since(cursor, board_id=board_id)
            cursor = max(cursor, high_seq)
            for ev in initial:
                if not _write_chunk(_format_event(ev)):
                    return

            while not stop_event.is_set():
                events, high_seq = event_bus.wait_since(
                    cursor,
                    SSE_KEEPALIVE_SECS,
                    board_id=board_id,
                    stop_event=stop_event,
                )
                if stop_event.is_set():
                    break
                cursor = max(cursor, high_seq)
                if events:
                    for ev in events:
                        if not _write_chunk(_format_event(ev)):
                            return
                else:
                    if not _write_chunk(": keepalive\n\n"):
                        return

        def _serve_static(self, req_path: str) -> None:
            if web_root is None:
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": req_path})
                return

            raw_segs = req_path.replace("\\", "/").split("/")
            if ".." in raw_segs or "\\" in req_path or "\x00" in req_path:
                self._send_json(403, {"ok": False, "error": "FORBIDDEN", "detail": "Invalid path"})
                return

            decoded = unquote(req_path)
            if "\x00" in decoded or "\\" in decoded:
                self._send_json(403, {"ok": False, "error": "FORBIDDEN", "detail": "Invalid path"})
                return

            segs = [seg for seg in decoded.split("/") if seg and seg != "."]
            if ".." in segs:
                self._send_json(403, {"ok": False, "error": "FORBIDDEN", "detail": "Invalid path"})
                return

            rel_parts = ["index.html"] if not segs else segs
            last_seg = rel_parts[-1]

            if isinstance(web_root, Path):
                candidate = web_root.joinpath(*rel_parts).resolve()
                if not candidate.is_relative_to(web_root):
                    self._send_json(403, {"ok": False, "error": "FORBIDDEN", "detail": "Invalid path"})
                    return
                if not candidate.is_file():
                    if "." not in last_seg:
                        candidate = (web_root / "index.html").resolve()
                        if not candidate.is_relative_to(web_root) or not candidate.is_file():
                            self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": req_path})
                            return
                    else:
                        self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": req_path})
                        return
                data = candidate.read_bytes()
                ctype = _guess_mime_type(candidate.name)
            else:
                node = web_root
                for part in rel_parts:
                    node = node.joinpath(part)
                if not node.is_file():
                    if "." not in last_seg:
                        node = web_root.joinpath("index.html")
                        if not node.is_file():
                            self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": req_path})
                            return
                        ctype = _guess_mime_type("index.html")
                    else:
                        self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": req_path})
                        return
                else:
                    ctype = _guess_mime_type(last_seg)
                data = node.read_bytes()

            self._send_static_bytes(200, ctype, data)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PATCH(self) -> None:  # noqa: N802
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

        def _handle_pair_local(self, body: dict[str, Any]) -> None:
            ref_a = body.get("board_a")
            ref_b = body.get("board_b")
            if not isinstance(ref_a, str) or not ref_a or not isinstance(ref_b, str) or not ref_b:
                raise AegisApiError(400, "BAD_REQUEST", "board_a and board_b are required")
            b_a = registry.resolve(ref_a)
            b_b = registry.resolve(ref_b)
            if b_a.board_id == b_b.board_id:
                raise AegisApiError(400, "BAD_REQUEST", "board_a and board_b must be distinct boards")
            replace = bool(body.get("replace", False))

            try:
                offer_res = self._rpc_board(b_a, "pair_offer", timeout_s=15.0)
                offer_rec = offer_res.get("record") or offer_res.get("offer")
                if not isinstance(offer_rec, str) or not offer_rec:
                    raise AegisApiError(502, "PAIRING_ERROR", "pair_offer did not return a record")

                resp_res = self._rpc_board(b_b, "pair_respond", timeout_s=15.0, record=offer_rec)
                resp_rec = resp_res.get("response") or resp_res.get("record")
                conf_b = resp_res.get("confirm")
                if not isinstance(resp_rec, str) or not resp_rec:
                    raise AegisApiError(502, "PAIRING_ERROR", "pair_respond did not return response record")

                imp_res = self._rpc_board(
                    b_a,
                    "pair_import_response",
                    timeout_s=15.0,
                    record=resp_rec,
                )
                conf_a = imp_res.get("confirm") or imp_res.get("record")
                if not isinstance(conf_b, str) or not conf_b:
                    conf_b = conf_a
                if not isinstance(conf_a, str) or not conf_a or not isinstance(conf_b, str) or not conf_b:
                    raise AegisApiError(502, "PAIRING_ERROR", "Missing confirmation records during pairing")

                conf_res_a = self._rpc_board(
                    b_a,
                    "pair_confirm",
                    timeout_s=15.0,
                    record=conf_b,
                    replace=replace,
                )
                conf_res_b = self._rpc_board(
                    b_b,
                    "pair_confirm",
                    timeout_s=15.0,
                    record=conf_a,
                    replace=replace,
                )
            except Exception:
                for board in (b_a, b_b):
                    try:
                        self._rpc_board(board, "pair_abort", timeout_s=5.0)
                    except Exception:
                        pass
                raise

            cid_a = int(conf_res_a["contact_id"])
            cid_b = int(conf_res_b["contact_id"])
            fp = str(
                conf_res_a.get("fingerprint")
                or conf_res_b.get("fingerprint")
                or imp_res.get("fingerprint")
                or resp_res.get("fingerprint")
                or ""
            )
            sas = (
                conf_res_a.get("sas_words")
                or conf_res_b.get("sas_words")
                or imp_res.get("sas_words")
                or resp_res.get("sas_words")
                or []
            )

            raw_alias_a = body.get("alias_a")
            raw_alias_b = body.get("alias_b")
            alias_a = raw_alias_a.strip() if isinstance(raw_alias_a, str) and raw_alias_a.strip() else (b_b.label or b_b.board_id)
            alias_b = raw_alias_b.strip() if isinstance(raw_alias_b, str) and raw_alias_b.strip() else (b_a.label or b_a.board_id)
            b_a.set_alias(cid_a, alias_a)
            b_b.set_alias(cid_b, alias_b)

            self._send_json(
                200,
                {
                    "ok": True,
                    "board_a": b_a.board_id,
                    "board_b": b_b.board_id,
                    "contact_id_a": cid_a,
                    "contact_id_b": cid_b,
                    "fingerprint": fp,
                    "sas_words": sas,
                },
            )

        def _handle_time_sync_all(self, body: dict[str, Any]) -> None:
            unix_ms = body.get("unix_ms")
            ts = int(time.time() * 1000) if unix_ms is None else int(unix_ms)
            synced: list[str] = []
            errors: dict[str, str] = {}
            for board in registry.snapshot_boards():
                try:
                    self._rpc_board(board, "time_sync", unix_ms=ts)
                    synced.append(board.board_id)
                except Exception as exc:
                    errors[board.board_id] = str(exc)
            self._send_json(
                200,
                {"ok": True, "unix_ms": ts, "synced": synced, "errors": errors},
            )

        def _handle_flash(self, body: dict[str, Any]) -> None:
            image = str(body.get("image") or "radio")
            raw_devices = body.get("devices")
            devices: list[str] | None = None
            if raw_devices is not None:
                if not isinstance(raw_devices, list):
                    raise AegisApiError(400, "BAD_REQUEST", "devices must be a list of strings")
                devices = [str(d) for d in raw_devices]
            raw_upgrade = body.get("upgrade_boards")
            upgrade_boards: list[str] | None = None
            if raw_upgrade is not None:
                if raw_upgrade == "all":
                    upgrade_boards = ["all"]
                elif isinstance(raw_upgrade, list):
                    upgrade_boards = [str(b) for b in raw_upgrade]
                else:
                    raise AegisApiError(400, "BAD_REQUEST", "upgrade_boards must be a list")
            dry_run = bool(body.get("dry_run", False))

            server_owner._flash_in_progress.set()
            try:
                if upgrade_boards and not dry_run:
                    if upgrade_boards == ["all"]:
                        targets = registry.snapshot_boards()
                    else:
                        targets = [registry.resolve(ref) for ref in upgrade_boards]

                    if targets:
                        for board in targets:
                            self._rpc_board(
                                board,
                                "reboot_bootsel",
                                clear_sensitive_on_ok=True,
                                remove_after_ok=True,
                            )
                        event_bus.publish(
                            "boards_changed",
                            None,
                            {"boards": registry.list_boards(), "port_errors": registry.list_port_errors()},
                        )
                        deadline = time.monotonic() + BOOTSEL_WAIT_TIMEOUT_SECS
                        while time.monotonic() < deadline and not stop_event.is_set():
                            found = discover_bootsel_devices()
                            if len(found) >= len(targets):
                                break
                            if stop_event.wait(0.25):
                                break

                def _on_progress(serial: str, stage: str, detail: str) -> None:
                    event_bus.publish(
                        "flash_progress",
                        None,
                        {
                            "serial": serial,
                            "device": serial,
                            "stage": stage,
                            "step": stage,
                            "detail": detail,
                            "message": detail,
                        },
                    )

                try:
                    res = flash_all(
                        image,
                        devices=devices,
                        dry_run=dry_run,
                        on_progress=_on_progress,
                    )
                except FlashError as exc:
                    raise AegisApiError(400, "FLASH_ERROR", str(exc)) from exc

                if not dry_run and res["flashed"]:
                    stop_event.wait(server_owner._post_flash_wait_s)
                    if not stop_event.is_set():
                        try:
                            boards = registry.open_ports(explicit_ports)
                        except Exception:
                            boards = registry.list_boards()
                        event_bus.publish(
                            "boards_changed",
                            None,
                            {"boards": boards, "port_errors": registry.list_port_errors()},
                        )

                server_owner.refresh_bootsel_snapshot()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "image": res["image"],
                        "filename": res["filename"],
                        "sha256": res["sha256"],
                        "dry_run": res["dry_run"],
                        "flashed": res["flashed"],
                        "failed": res["failed"],
                        "boards": registry.list_boards(),
                    },
                )
            finally:
                server_owner._flash_in_progress.clear()

        def _dispatch(self, method: str) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if method == "GET" and not (path == "/v1" or path.startswith("/v1/")):
                    self._serve_static(path)
                    return

                if method == "GET" and path == "/v1/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "version": "v1",
                            "app_version": _current_app_version(),
                            "boards": len(registry.list_boards()),
                            "bootsel_count": server_owner.bootsel_count(),
                        },
                    )
                    return

                if method == "GET" and path == "/v1/stream":
                    if not self._check_sse_auth(qs):
                        return
                    since = int(qs.get("since", ["0"])[0])
                    self._serve_sse(board_id=None, since=since)
                    return

                if method == "GET" and path.startswith("/v1/boards/"):
                    parts_probe = [p for p in path[len("/v1/boards/") :].split("/") if p]
                    if len(parts_probe) == 2 and parts_probe[1] == "stream":
                        if not self._check_sse_auth(qs):
                            return
                        board = registry.resolve(parts_probe[0])
                        since = int(qs.get("since", ["0"])[0])
                        self._serve_sse(board_id=board.board_id, since=since)
                        return

                if not self._check_auth():
                    return

                if method == "GET" and path == "/v1/boards":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "boards": registry.list_boards(),
                            "port_errors": registry.list_port_errors(),
                        },
                    )
                    return

                if method == "POST" and path == "/v1/boards/rescan":
                    self._read_json_body()
                    boards = registry.open_ports(explicit_ports)
                    port_errors = registry.list_port_errors()
                    event_bus.publish(
                        "boards_changed",
                        None,
                        {"boards": boards, "port_errors": port_errors},
                    )
                    self._send_json(
                        200,
                        {"ok": True, "boards": boards, "port_errors": port_errors},
                    )
                    return

                if method == "POST" and path == "/v1/time-sync-all":
                    body = self._read_json_body()
                    self._handle_time_sync_all(body)
                    return

                if method == "POST" and path == "/v1/pair/local":
                    body = self._read_json_body()
                    self._handle_pair_local(body)
                    return

                if method == "GET" and path == "/v1/flash/status":
                    bootsel = server_owner.refresh_bootsel_snapshot()
                    images = [asdict(img) for img in list_bundled_images()]
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "images": images,
                            "bootsel_devices": [asdict(dev) for dev in bootsel],
                        },
                    )
                    return

                if method == "POST" and path == "/v1/flash":
                    body = self._read_json_body()
                    self._handle_flash(body)
                    return

                if method == "GET" and path == "/v1/update/status":
                    info = detect_install_info()
                    self._send_json(200, {"ok": True, **info})
                    return

                if method == "GET" and path == "/v1/update/check":
                    repo_param = qs.get("repo", [None])[0]
                    try:
                        res = check_for_update(repo=repo_param)
                    except UpdateError as exc:
                        raise AegisApiError(400, "UPDATE_ERROR", str(exc)) from exc
                    self._send_json(200, res)
                    return

                if method == "POST" and path == "/v1/update/apply":
                    body = self._read_json_body()
                    repo_arg = body.get("repo")
                    repo_str = str(repo_arg) if isinstance(repo_arg, str) and repo_arg.strip() else None
                    force = bool(body.get("force", False))
                    restart = bool(body.get("restart", False))

                    def _on_upd(stage: str, detail: str) -> None:
                        event_bus.publish(
                            "update_progress",
                            None,
                            {"stage": stage, "detail": detail},
                        )

                    try:
                        res = apply_ota_update(
                            repo=repo_str,
                            force=force,
                            on_progress=_on_upd,
                        )
                    except UpdateError as exc:
                        event_bus.publish("update_progress", None, {"stage": "error", "detail": str(exc)})
                        raise AegisApiError(400, "UPDATE_ERROR", str(exc)) from exc

                    will_restart = (
                        restart
                        and bool(res.get("updated"))
                        and res.get("install_kind") in ("zipapp", "binary")
                    )
                    res_out = dict(res)
                    res_out["restarting"] = will_restart
                    self._send_json(200, res_out)
                    if will_restart:
                        server_owner.schedule_self_restart(
                            installed_path=str(res["installed_path"]),
                            install_kind=str(res["install_kind"]),
                        )
                    return

                if not path.startswith("/v1/boards/"):
                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": path})
                    return

                parts = [p for p in path[len("/v1/boards/") :].split("/") if p]
                if len(parts) < 2:
                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": path})
                    return

                board_ref, tail = parts[0], parts[1:]
                board = registry.resolve(board_ref)

                if method == "GET" and tail == ["status"]:
                    res = self._rpc_board(board, "status")
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method in ("PATCH", "POST") and tail in (["name"], ["label"]):
                    body = self._read_json_body()
                    if "name" in body:
                        raw_name = "" if body["name"] is None else str(body["name"])
                    elif "label" in body:
                        raw_name = "" if body["label"] is None else str(body["label"])
                    else:
                        raise AegisApiError(400, "BAD_REQUEST", "name field is required")
                    saved = registry.set_custom_name(board.board_id, raw_name)
                    self._send_json(
                        200,
                        {"ok": True, "board_id": board.board_id, "result": saved},
                    )
                    return

                if method == "GET" and tail == ["contacts"]:
                    res = self._rpc_board(board, "contacts")
                    contacts = res.get("contacts")
                    if isinstance(contacts, list):
                        enriched = []
                        for item in contacts:
                            if isinstance(item, dict) and "contact_id" in item:
                                copy_item = dict(item)
                                copy_item["alias"] = board.get_alias(int(item["contact_id"]))
                                enriched.append(copy_item)
                            else:
                                enriched.append(item)
                        res = dict(res)
                        res["contacts"] = enriched
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method in ("PATCH", "POST") and len(tail) == 3 and tail[0] == "contacts" and tail[1].isdigit() and tail[2] == "alias":
                    cid = int(tail[1])
                    body = self._read_json_body()
                    if "alias" not in body:
                        raise AegisApiError(400, "BAD_REQUEST", "alias field is required")
                    raw_alias = "" if body["alias"] is None else str(body["alias"])
                    saved = board.set_alias(cid, raw_alias)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "board_id": board.board_id,
                            "result": {"contact_id": cid, "alias": saved},
                        },
                    )
                    return

                if method == "GET" and tail == ["messages"]:
                    cid_param = qs.get("contact_id", [None])[0]
                    cid_filter = int(cid_param) if cid_param is not None and cid_param != "" else None
                    msgs = board.list_messages(contact_id=cid_filter)
                    self._send_json(
                        200,
                        {"ok": True, "board_id": board.board_id, "messages": msgs},
                    )
                    return

                if method == "DELETE" and tail == ["messages"]:
                    cid_param = qs.get("contact_id", [None])[0]
                    cid_filter = int(cid_param) if cid_param is not None and cid_param != "" else None
                    board.clear_messages(contact_id=cid_filter)
                    self._send_json(
                        200,
                        {"ok": True, "board_id": board.board_id, "result": {"cleared": True}},
                    )
                    return

                if method == "GET" and tail == ["events"]:
                    since = int(qs.get("since", ["0"])[0])
                    wait_s = float(qs.get("wait", ["0"])[0])
                    registry.poll_once()
                    events, last_seq = board.events_since(since=since, wait_s=wait_s)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "board_id": board.board_id,
                            "events": events,
                            "next_seq": last_seq,
                        },
                    )
                    return

                if method == "POST" and tail == ["provision"]:
                    body = self._read_json_body()
                    label = _sanitize_board_name(str(body.get("label") or ""))
                    pin = str(body.get("pin") or "")
                    if not label or not pin:
                        raise AegisApiError(400, "BAD_REQUEST", "label and pin are required")
                    duress_pin = body.get("duress_pin")
                    relay_while_locked = bool(body.get("relay_while_locked", False))
                    fw_label = _truncate_utf8(label, MAX_FIRMWARE_LABEL_BYTES) or "aegis-node"
                    res = self._rpc_board(
                        board,
                        "provision",
                        update_label=fw_label,
                        label=fw_label,
                        pin=pin,
                        duress_pin=duress_pin,
                        relay_while_locked=relay_while_locked,
                    )
                    if label != fw_label:
                        registry.set_custom_name(board.board_id, label)
                    elif registry.get_custom_name(board.board_id):
                        registry.set_custom_name(board.board_id, "")
                    if isinstance(res, dict):
                        res = dict(res)
                        res["firmware_label"] = fw_label
                        res["label"] = board.label or label
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["unlock"]:
                    body = self._read_json_body()
                    pin = str(body.get("pin") or "")
                    if not pin:
                        raise AegisApiError(400, "BAD_REQUEST", "pin is required")
                    res = self._rpc_board(board, "unlock", pin=pin)
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["lock"]:
                    self._read_json_body()
                    res = self._rpc_board(board, "lock", clear_sensitive_on_ok=True)
                    event_bus.publish("vault_locked", board.board_id, {"reason": "manual"})
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["panic-wipe"]:
                    body = self._read_json_body()
                    if body.get("confirm") is not True:
                        raise AegisApiError(
                            400,
                            "CONFIRM_REQUIRED",
                            'panic-wipe requires JSON {"confirm": true}',
                        )
                    res = self._rpc_board(
                        board,
                        "panic_wipe",
                        timeout_s=10.0,
                        clear_sensitive_on_ok=True,
                        confirm=True,
                    )
                    event_bus.publish("vault_locked", board.board_id, {"reason": "panic_wipe"})
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["time-sync"]:
                    body = self._read_json_body()
                    unix_ms = body.get("unix_ms")
                    ts = int(time.time() * 1000) if unix_ms is None else int(unix_ms)
                    res = self._rpc_board(board, "time_sync", unix_ms=ts)
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["rf", "config"]:
                    body = self._read_json_body()
                    tx_power_dbm = body.get("tx_power_dbm")
                    confirm_power = bool(body.get("confirm_power", False))
                    if tx_power_dbm is not None:
                        tx_power_dbm = int(tx_power_dbm)
                        err = validate_tx_power(tx_power_dbm, confirm_power=confirm_power)
                        if err is not None:
                            raise AegisApiError(400, "ANTENNA_POWER_WARNING", err)
                    res = self._rpc_board(
                        board,
                        "rf_config_set",
                        tx_power_dbm=tx_power_dbm,
                        rf_mode=body.get("rf_mode"),
                        preset=body.get("preset"),
                        cover_traffic=body.get("cover_traffic"),
                        cover_mean_secs=body.get("cover_mean_secs"),
                        relay_while_locked=body.get("relay_while_locked"),
                    )
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["rf", "enable"]:
                    body = self._read_json_body()
                    if "enabled" not in body:
                        raise AegisApiError(400, "BAD_REQUEST", "enabled boolean is required")
                    res = self._rpc_board(board, "rf_enable", enabled=bool(body["enabled"]))
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["mesh-key"]:
                    body = self._read_json_body()
                    if body.get("generate") is True:
                        key_hex = "generate"
                    elif isinstance(body.get("key_hex"), str) and body["key_hex"]:
                        key_hex = body["key_hex"]
                    else:
                        raise AegisApiError(400, "BAD_REQUEST", "Provide generate=true or key_hex")
                    res = self._rpc_board(board, "mesh_rf_key_set", key_hex=key_hex)
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and len(tail) == 3 and tail[0] == "contacts" and tail[1].isdigit():
                    cid = int(tail[1])
                    if tail[2] == "block":
                        res = self._rpc_board(board, "block", contact_id=cid)
                        self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                        return
                    if tail[2] == "unblock":
                        res = self._rpc_board(board, "unblock", contact_id=cid)
                        self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                        return

                if method == "DELETE" and len(tail) == 2 and tail[0] == "contacts" and tail[1].isdigit():
                    cid = int(tail[1])
                    res = self._rpc_board(board, "contact_delete", contact_id=cid)
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["pair", "offer"]:
                    self._read_json_body()
                    res = self._rpc_board(board, "pair_offer")
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["pair", "respond"]:
                    body = self._read_json_body()
                    rec = body.get("record")
                    if not isinstance(rec, str) or not rec:
                        raise AegisApiError(400, "BAD_REQUEST", "record is required")
                    res = self._rpc_board(board, "pair_respond", record=rec)
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["pair", "import-response"]:
                    body = self._read_json_body()
                    rec = body.get("record")
                    if not isinstance(rec, str) or not rec:
                        raise AegisApiError(400, "BAD_REQUEST", "record is required")
                    res = self._rpc_board(board, "pair_import_response", record=rec)
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["pair", "confirm"]:
                    body = self._read_json_body()
                    rec = body.get("record")
                    if not isinstance(rec, str) or not rec:
                        raise AegisApiError(400, "BAD_REQUEST", "record is required")
                    res = self._rpc_board(
                        board,
                        "pair_confirm",
                        record=rec,
                        replace=bool(body.get("replace", False)),
                    )
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["pair", "abort"]:
                    self._read_json_body()
                    res = self._rpc_board(board, "pair_abort")
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["send"]:
                    body = self._read_json_body()
                    cid = body.get("contact_id")
                    text = body.get("text")
                    if cid is None or not isinstance(text, str):
                        raise AegisApiError(400, "BAD_REQUEST", "contact_id and text are required")
                    cid_int = int(cid)
                    send_timeout = min(60.0, max(1.0, float(body.get("timeout_s", 40.0))))
                    tx_msg = board.record_tx_message(cid_int, text)
                    try:
                        res = self._rpc_board(
                            board,
                            "send",
                            timeout_s=send_timeout,
                            contact_id=cid_int,
                            text=text,
                        )
                    except Exception:
                        board.update_tx_message(tx_msg["msg_id"], status="failed")
                        raise
                    final_status = str(res.get("status") or "UNCONFIRMED")
                    board.update_tx_message(
                        tx_msg["msg_id"],
                        status=final_status,
                        n=res.get("n"),
                        epoch=res.get("epoch"),
                    )
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["bootsel"]:
                    self._read_json_body()
                    res = self._rpc_board(
                        board,
                        "reboot_bootsel",
                        clear_sensitive_on_ok=True,
                        remove_after_ok=True,
                    )
                    event_bus.publish("boards_changed", None, {"boards": registry.list_boards()})
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                if method == "POST" and tail == ["reboot"]:
                    self._read_json_body()
                    res = self._rpc_board(
                        board,
                        "reboot",
                        clear_sensitive_on_ok=True,
                        remove_after_ok=True,
                    )
                    event_bus.publish("boards_changed", None, {"boards": registry.list_boards()})
                    self._send_json(200, {"ok": True, "board_id": board.board_id, "result": res})
                    return

                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "detail": path})
            except AegisApiError as exc:
                self._send_json(
                    exc.status_code,
                    {"ok": False, "error": exc.code, "detail": exc.detail},
                )
            except CommandError as exc:
                self._send_json(
                    _map_command_error(exc.error),
                    {"ok": False, "error": exc.error, "detail": str(exc)},
                )
            except SerialLinkError as exc:
                self._send_json(502, {"ok": False, "error": "SERIAL_ERROR", "detail": str(exc)})
            except TimeoutError as exc:
                self._send_json(504, {"ok": False, "error": "TIMEOUT", "detail": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "BAD_REQUEST", "detail": str(exc)})

    return _Handler


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def load_or_create_token(token_file: Path, explicit_token: str | None = None) -> str:
    """Return explicit token or generate a fresh 256-bit Bearer token written ``0o600``."""
    if explicit_token:
        return explicit_token.strip()
    preserve = os.environ.pop("AEGIS_PRESERVE_TOKEN", None) == "1"
    if preserve and token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    _ensure_private_dir(token_file.parent)
    token = secrets.token_hex(32)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(token_file, 0o600)
    return token


class AegisApiServer:
    """Lifecycle manager for the local UDS + optional loopback TCP API server."""

    def __init__(
        self,
        registry: BoardRegistry,
        *,
        socket_path: str | Path | None = DEFAULT_SOCKET_PATH,
        tcp_bind: tuple[str, int] | None = None,
        token: str | None = None,
        token_file: str | Path = DEFAULT_TOKEN_PATH,
        explicit_ports: list[str] | None = None,
        web_dir: str | Path | None = None,
        serve_bundled_web: bool = False,
        auto_hotplug: bool = True,
    ) -> None:
        if tcp_bind is not None:
            host, port = tcp_bind
            if host not in ALLOWED_TCP_HOSTS:
                raise ValueError(
                    f"Refusing to bind non-loopback TCP host {host!r}; "
                    f"allowed hosts: {sorted(ALLOWED_TCP_HOSTS)}"
                )
            self.tcp_bind: tuple[str, int] | None = (host, int(port))
        else:
            self.tcp_bind = None

        if socket_path is None and self.tcp_bind is None:
            raise ValueError("At least one listener (socket_path or tcp_bind) is required")

        self.registry = registry
        self.event_bus = registry.event_bus
        self.socket_path = Path(socket_path) if socket_path is not None else None
        self.token_file = Path(token_file)
        self.token = load_or_create_token(self.token_file, explicit_token=token)
        if hasattr(registry, "configure_names_path"):
            registry.configure_names_path(self.token_file.parent / BOARD_NAMES_FILENAME)
        self._explicit_ports = explicit_ports
        self._web_dir = web_dir
        self._serve_bundled_web = serve_bundled_web
        self._auto_hotplug = auto_hotplug
        self._post_flash_wait_s = POST_FLASH_RESCAN_WAIT_SECS

        self._stop_event = threading.Event()
        self._flash_in_progress = threading.Event()
        self._bootsel_lock = threading.Lock()
        self._last_bootsel: list[BootselDevice] = []
        self._last_serial_sig: list[str] = []
        self._hotplug_thread: threading.Thread | None = None
        self._servers: list[tuple[socketserver.BaseServer, threading.Thread]] = []
        self._tcp_port: int | None = None

    @property
    def tcp_port(self) -> int | None:
        return self._tcp_port

    def bootsel_count(self) -> int:
        with self._bootsel_lock:
            return len(self._last_bootsel)

    def refresh_bootsel_snapshot(self, *, publish_if_changed: bool = True) -> list[BootselDevice]:
        try:
            devs = discover_bootsel_devices()
        except Exception:
            return []
        sig = [(d.serial, d.device_path, d.mountpoint) for d in devs]
        changed = False
        with self._bootsel_lock:
            prev_sig = [(d.serial, d.device_path, d.mountpoint) for d in self._last_bootsel]
            if sig != prev_sig:
                self._last_bootsel = list(devs)
                changed = True
        if changed and publish_if_changed:
            self.event_bus.publish(
                "bootsel_changed",
                None,
                {
                    "bootsel_devices": [asdict(d) for d in devs],
                    "count": len(devs),
                },
            )
        return devs

    def refresh_serial_hotplug(self) -> None:
        if self._explicit_ports is not None or self._flash_in_progress.is_set():
            return
        try:
            devs = discover_ports()
        except Exception:
            return
        sig = sorted(d.realpath for d in devs)
        vanished = any(
            b.realpath.startswith("/dev/")
            and (
                not Path(b.realpath).exists()
                or (b.port.startswith("/dev/") and Path(b.port).exists() and os.path.realpath(b.port) != b.realpath)
            )
            for b in self.registry.snapshot_boards()
        )
        if sig == self._last_serial_sig and not vanished:
            return

        prev_ids = [b["board_id"] for b in self.registry.list_boards()]
        prev_errs = self.registry.list_port_errors()
        boards = self.registry.open_ports(None)
        self._last_serial_sig = sig
        new_ids = [b["board_id"] for b in boards]
        new_errs = self.registry.list_port_errors()
        if new_ids != prev_ids or new_errs != prev_errs:
            self.event_bus.publish(
                "boards_changed",
                None,
                {"boards": boards, "port_errors": new_errs},
            )

    def _start_hotplug(self) -> None:
        if not self._auto_hotplug:
            return
        if self._hotplug_thread is not None and self._hotplug_thread.is_alive():
            return
        self.refresh_bootsel_snapshot(publish_if_changed=False)
        if self._explicit_ports is None:
            try:
                self._last_serial_sig = sorted(d.realpath for d in discover_ports())
            except Exception:
                self._last_serial_sig = []

        def _loop() -> None:
            while not self._stop_event.wait(HOTPLUG_INTERVAL_SECS):
                self.refresh_bootsel_snapshot(publish_if_changed=True)
                self.refresh_serial_hotplug()

        self._hotplug_thread = threading.Thread(
            target=_loop,
            name="aegis-bootsel-hotplug",
            daemon=True,
        )
        self._hotplug_thread.start()

    def start(self) -> None:
        self._stop_event.clear()
        handler_cls = _make_handler(self)
        if self.socket_path is not None:
            _ensure_private_dir(self.socket_path.parent)
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
            unix_srv = _ThreadingUnixHttpServer(str(self.socket_path), handler_cls)
            os.chmod(self.socket_path, 0o600)
            unix_thr = threading.Thread(
                target=unix_srv.serve_forever,
                name="aegis-uds-http",
                daemon=True,
            )
            unix_thr.start()
            self._servers.append((unix_srv, unix_thr))

        if self.tcp_bind is not None:
            tcp_srv = _ThreadingTcpHttpServer(self.tcp_bind, handler_cls)
            self._tcp_port = int(tcp_srv.server_address[1])
            tcp_thr = threading.Thread(
                target=tcp_srv.serve_forever,
                name="aegis-tcp-http",
                daemon=True,
            )
            tcp_thr.start()
            self._servers.append((tcp_srv, tcp_thr))

        self.registry.start_poller()
        self._start_hotplug()

    def schedule_self_restart(self, *, installed_path: str, install_kind: str) -> None:
        """Cleanly shut down listeners and re-exec the newly installed OTA binary."""

        def _restart_worker() -> None:
            time.sleep(0.5)
            try:
                self.shutdown()
                self.registry.close_all()
            except Exception:
                pass
            os.environ["AEGIS_PRESERVE_TOKEN"] = "1"
            argv_tail = list(sys.argv[1:])
            if install_kind == "zipapp":
                cmd = [sys.executable, installed_path, *argv_tail]
                os.execv(sys.executable, cmd)
            else:
                cmd = [installed_path, *argv_tail]
                os.execv(installed_path, cmd)

        thr = threading.Thread(target=_restart_worker, name="aegis-ota-restart", daemon=True)
        thr.start()

    def serve_forever(self) -> None:
        self.start()
        try:
            while any(thr.is_alive() for _srv, thr in self._servers):
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop_event.set()
        self.event_bus.notify_all()
        self.registry.stop_poller()
        if self._hotplug_thread is not None and self._hotplug_thread.is_alive():
            self._hotplug_thread.join(timeout=2.0)
        self._hotplug_thread = None

        servers = list(self._servers)
        self._servers.clear()
        for srv, thr in servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
            if thr.is_alive():
                thr.join(timeout=2.0)
        if self.socket_path is not None and self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass


__all__ = [
    "ALLOWED_TCP_HOSTS",
    "AegisApiServer",
    "BoardRegistry",
    "EventBus",
    "ManagedBoard",
    "load_or_create_token",
]
