"""High-level Python SDK for interacting directly with boards or the local daemon.

Provides two symmetrical client classes:

* :class:`AegisNode` -- Direct USB CDC RPC wrapper around :class:`SerialLink`.
* :class:`AegisApiClient` -- HTTP/JSON client for the local ``aegis serve`` daemon
  over Unix Domain Socket (default) or loopback TCP.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import time
from typing import Any, Iterator
from urllib.parse import urlencode, urlsplit

from .serial_link import CommandError, SerialLink, default_state_dir
from .tui import validate_tx_power

DEFAULT_SOCKET_PATH = default_state_dir() / "aegisd.sock"
DEFAULT_TOKEN_PATH = default_state_dir() / "api.token"


class AegisApiError(RuntimeError):
    """Structured API or safety-guard error raised by SDK / local API operations."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        message = f"{code}: {detail}" if detail else code
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.payload = payload


def _unwrap_result(reply: dict[str, Any]) -> dict[str, Any]:
    val = reply.get("result")
    return val if isinstance(val, dict) else reply


class AegisNode:
    """Direct USB CDC wrapper around :class:`SerialLink` for a single board."""

    def __init__(self, link: SerialLink) -> None:
        self.link = link

    @classmethod
    def open(cls, port: str, *, timeout_s: float = 15.0) -> AegisNode:
        """Open a real board serial port with exclusive lockfile protection."""
        return cls(SerialLink.open_serial(port, timeout_s=timeout_s))

    def close(self) -> None:
        self.link.close()

    def __enter__(self) -> AegisNode:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _call(self, cmd: str, *, timeout_s: float | None = None, **params: Any) -> dict[str, Any]:
        reply = self.link.request(cmd, timeout_s=timeout_s, check_ok=True, **params)
        return _unwrap_result(reply)

    def status(self) -> dict[str, Any]:
        return self._call("status")

    def provision(
        self,
        label: str,
        pin: str,
        *,
        duress_pin: str | None = None,
        relay_while_locked: bool = False,
    ) -> dict[str, Any]:
        if not label or not pin:
            raise AegisApiError(400, "BAD_REQUEST", "label and pin must be non-empty")
        return self._call(
            "provision",
            timeout_s=15.0,
            label=label,
            pin=pin,
            duress_pin=duress_pin,
            relay_while_locked=relay_while_locked,
        )

    def unlock(self, pin: str) -> dict[str, Any]:
        if not pin:
            raise AegisApiError(400, "BAD_REQUEST", "pin must be non-empty")
        return self._call("unlock", timeout_s=15.0, pin=pin)

    def lock(self) -> dict[str, Any]:
        return self._call("lock")

    def panic_wipe(self, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            raise AegisApiError(
                400,
                "CONFIRM_REQUIRED",
                "panic_wipe requires confirm=True",
            )
        return self._call("panic_wipe", timeout_s=10.0, confirm=True)

    def time_sync(self, unix_ms: int | None = None) -> dict[str, Any]:
        ts = int(time.time() * 1000) if unix_ms is None else int(unix_ms)
        return self._call("time_sync", unix_ms=ts)

    def rf_config(
        self,
        *,
        tx_power_dbm: int | None = None,
        confirm_power: bool = False,
        rf_mode: str | None = None,
        preset: str | None = None,
        cover_traffic: bool | None = None,
        cover_mean_secs: int | None = None,
        relay_while_locked: bool | None = None,
    ) -> dict[str, Any]:
        if tx_power_dbm is not None:
            err = validate_tx_power(tx_power_dbm, confirm_power=confirm_power)
            if err is not None:
                raise AegisApiError(400, "ANTENNA_POWER_WARNING", err)
        return self._call(
            "rf_config_set",
            tx_power_dbm=tx_power_dbm,
            rf_mode=rf_mode,
            preset=preset,
            cover_traffic=cover_traffic,
            cover_mean_secs=cover_mean_secs,
            relay_while_locked=relay_while_locked,
        )

    def rf_enable(self, enabled: bool) -> dict[str, Any]:
        return self._call("rf_enable", enabled=bool(enabled))

    def rf_arm_next_boot(self, armed: bool = True) -> dict[str, Any]:
        return self._call("rf_arm_next_boot", armed=bool(armed))

    def mesh_key_generate(self) -> dict[str, Any]:
        return self._call("mesh_rf_key_set", key_hex="generate")

    def mesh_key_set(self, key_hex: str) -> dict[str, Any]:
        return self._call("mesh_rf_key_set", key_hex=key_hex)

    def contacts(self) -> dict[str, Any]:
        return self._call("contacts")

    def block_contact(self, contact_id: int) -> dict[str, Any]:
        return self._call("block", contact_id=int(contact_id))

    def unblock_contact(self, contact_id: int) -> dict[str, Any]:
        return self._call("unblock", contact_id=int(contact_id))

    def delete_contact(self, contact_id: int) -> dict[str, Any]:
        return self._call("contact_delete", contact_id=int(contact_id))

    def pair_offer(self) -> dict[str, Any]:
        return self._call("pair_offer", timeout_s=15.0)

    def pair_respond(self, record: str) -> dict[str, Any]:
        return self._call("pair_respond", timeout_s=15.0, record=record)

    def pair_import_response(self, record: str) -> dict[str, Any]:
        return self._call("pair_import_response", timeout_s=15.0, record=record)

    def pair_confirm(self, record: str, *, replace: bool = False) -> dict[str, Any]:
        return self._call("pair_confirm", timeout_s=15.0, record=record, replace=replace)

    def pair_abort(self) -> dict[str, Any]:
        return self._call("pair_abort")

    def send(self, contact_id: int, text: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
        return self._call("send", timeout_s=timeout_s, contact_id=int(contact_id), text=text)

    def poll_events(self, timeout_s: float = 0.05) -> list[dict[str, Any]]:
        return self.link.poll_events(timeout_s=timeout_s)

    def bootsel(self) -> dict[str, Any]:
        return self._call("reboot_bootsel")

    def reboot(self) -> dict[str, Any]:
        return self._call("reboot")


class _UnixHTTPConnection(http.client.HTTPConnection):
    """stdlib HTTP/1.1 connection over an AF_UNIX stream socket."""

    def __init__(self, socket_path: str | Path, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class AegisApiClient:
    """HTTP/JSON client for the local ``aegis serve`` zero-trust API daemon."""

    def __init__(
        self,
        *,
        socket_path: str | Path | None = DEFAULT_SOCKET_PATH,
        base_url: str | None = None,
        token: str | None = None,
        token_file: str | Path | None = DEFAULT_TOKEN_PATH,
        timeout_s: float = 15.0,
    ) -> None:
        self._base_url = base_url
        self._socket_path = Path(socket_path) if socket_path is not None else None
        self._timeout_s = timeout_s
        if base_url is not None:
            parsed = urlsplit(base_url)
            if parsed.scheme != "http" or not parsed.hostname:
                raise ValueError(f"Unsupported base_url {base_url!r}; expected http://host:port")
            self._tcp_host = parsed.hostname
            self._tcp_port = parsed.port or 80
            self._base_prefix = parsed.path.rstrip("/")
        else:
            if self._socket_path is None:
                raise ValueError("Provide either socket_path or base_url")
            self._tcp_host = ""
            self._tcp_port = 0
            self._base_prefix = ""

        resolved_token = token
        if resolved_token is None and token_file is not None:
            tpath = Path(token_file)
            if tpath.is_file():
                resolved_token = tpath.read_text(encoding="utf-8").strip()
        self._token = resolved_token

    def _open_conn(self, timeout_s: float | None = None) -> http.client.HTTPConnection:
        t = self._timeout_s if timeout_s is None else timeout_s
        if self._base_url is not None:
            return http.client.HTTPConnection(self._tcp_host, self._tcp_port, timeout=t)
        assert self._socket_path is not None
        return _UnixHTTPConnection(self._socket_path, timeout=t)

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        full_path = f"{self._base_prefix}{path}" if self._base_prefix else path
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        payload_bytes: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")

        conn = self._open_conn(timeout_s=timeout_s)
        try:
            conn.request(method, full_path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()

        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AegisApiError(resp.status, "INVALID_RESPONSE", str(exc)) from exc

        if not isinstance(data, dict):
            raise AegisApiError(resp.status, "INVALID_RESPONSE", "Expected JSON object response")

        if resp.status >= 400 or data.get("ok") is False:
            raise AegisApiError(
                resp.status,
                str(data.get("error", f"HTTP_{resp.status}")),
                str(data.get("detail", "")),
                data,
            )
        return data

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/v1/health")

    def list_boards(self) -> dict[str, Any]:
        return self.request("GET", "/v1/boards")

    def rescan_boards(self) -> dict[str, Any]:
        return self.request("POST", "/v1/boards/rescan", {})

    def status(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("GET", f"/v1/boards/{board}/status"))

    def provision(
        self,
        board: str,
        *,
        label: str,
        pin: str,
        duress_pin: str | None = None,
        relay_while_locked: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "label": label,
            "pin": pin,
            "relay_while_locked": relay_while_locked,
        }
        if duress_pin is not None:
            body["duress_pin"] = duress_pin
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/provision", body))

    def unlock(self, board: str, pin: str) -> dict[str, Any]:
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/unlock", {"pin": pin}))

    def lock(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/lock", {}))

    def panic_wipe(self, board: str, *, confirm: bool = False) -> dict[str, Any]:
        return _unwrap_result(
            self.request("POST", f"/v1/boards/{board}/panic-wipe", {"confirm": bool(confirm)})
        )

    def time_sync(self, board: str, unix_ms: int | None = None) -> dict[str, Any]:
        ts = int(time.time() * 1000) if unix_ms is None else int(unix_ms)
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/time-sync", {"unix_ms": ts}))

    def rf_config(
        self,
        board: str,
        *,
        tx_power_dbm: int | None = None,
        confirm_power: bool = False,
        rf_mode: str | None = None,
        preset: str | None = None,
        cover_traffic: bool | None = None,
        cover_mean_secs: int | None = None,
        relay_while_locked: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if tx_power_dbm is not None:
            body["tx_power_dbm"] = int(tx_power_dbm)
        if confirm_power:
            body["confirm_power"] = True
        if rf_mode is not None:
            body["rf_mode"] = rf_mode
        if preset is not None:
            body["preset"] = preset
        if cover_traffic is not None:
            body["cover_traffic"] = bool(cover_traffic)
        if cover_mean_secs is not None:
            body["cover_mean_secs"] = int(cover_mean_secs)
        if relay_while_locked is not None:
            body["relay_while_locked"] = bool(relay_while_locked)
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/rf/config", body))

    def rf_enable(self, board: str, enabled: bool) -> dict[str, Any]:
        return _unwrap_result(
            self.request("POST", f"/v1/boards/{board}/rf/enable", {"enabled": bool(enabled)})
        )

    def mesh_key(
        self,
        board: str,
        *,
        generate: bool = False,
        key_hex: str | None = None,
    ) -> dict[str, Any]:
        if generate and key_hex is not None:
            raise ValueError("Pass either generate=True or key_hex, not both")
        if not generate and key_hex is None:
            raise ValueError("Pass generate=True or key_hex")
        body: dict[str, Any] = {"generate": True} if generate else {"key_hex": key_hex}
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/mesh-key", body))

    def contacts(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("GET", f"/v1/boards/{board}/contacts"))

    def block_contact(self, board: str, cid: int) -> dict[str, Any]:
        return _unwrap_result(
            self.request("POST", f"/v1/boards/{board}/contacts/{int(cid)}/block", {})
        )

    def unblock_contact(self, board: str, cid: int) -> dict[str, Any]:
        return _unwrap_result(
            self.request("POST", f"/v1/boards/{board}/contacts/{int(cid)}/unblock", {})
        )

    def delete_contact(self, board: str, cid: int) -> dict[str, Any]:
        return _unwrap_result(
            self.request("DELETE", f"/v1/boards/{board}/contacts/{int(cid)}")
        )

    def pair_offer(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/pair/offer", {}))

    def pair_respond(self, board: str, record: str) -> dict[str, Any]:
        return _unwrap_result(
            self.request("POST", f"/v1/boards/{board}/pair/respond", {"record": record})
        )

    def pair_import_response(self, board: str, record: str) -> dict[str, Any]:
        return _unwrap_result(
            self.request("POST", f"/v1/boards/{board}/pair/import-response", {"record": record})
        )

    def pair_confirm(
        self,
        board: str,
        record: str,
        *,
        replace: bool = False,
    ) -> dict[str, Any]:
        return _unwrap_result(
            self.request(
                "POST",
                f"/v1/boards/{board}/pair/confirm",
                {"record": record, "replace": bool(replace)},
            )
        )

    def pair_abort(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/pair/abort", {}))

    def send(
        self,
        board: str,
        contact_id: int,
        text: str,
        *,
        timeout_s: float = 40.0,
    ) -> dict[str, Any]:
        return _unwrap_result(
            self.request(
                "POST",
                f"/v1/boards/{board}/send",
                {"contact_id": int(contact_id), "text": text, "timeout_s": float(timeout_s)},
                timeout_s=max(float(timeout_s) + 5.0, self._timeout_s),
            )
        )

    def events(self, board: str, *, since: int = 0, wait: float = 0.0) -> dict[str, Any]:
        qs = urlencode({"since": int(since), "wait": float(wait)})
        return self.request(
            "GET",
            f"/v1/boards/{board}/events?{qs}",
            timeout_s=max(self._timeout_s, float(wait) + 5.0),
        )

    def messages(self, board: str, contact_id: int | None = None) -> dict[str, Any]:
        path = f"/v1/boards/{board}/messages"
        if contact_id is not None:
            path = f"{path}?{urlencode({'contact_id': int(contact_id)})}"
        return self.request("GET", path)

    def clear_messages(self, board: str, contact_id: int | None = None) -> dict[str, Any]:
        path = f"/v1/boards/{board}/messages"
        if contact_id is not None:
            path = f"{path}?{urlencode({'contact_id': int(contact_id)})}"
        return _unwrap_result(self.request("DELETE", path))

    def set_contact_alias(self, board: str, cid: int, alias: str) -> dict[str, Any]:
        return _unwrap_result(
            self.request(
                "PATCH",
                f"/v1/boards/{board}/contacts/{int(cid)}/alias",
                {"alias": alias},
            )
        )

    def rename_board(self, board: str, name: str) -> dict[str, Any]:
        return _unwrap_result(
            self.request(
                "PATCH",
                f"/v1/boards/{board}/name",
                {"name": name},
            )
        )

    def update_status(self) -> dict[str, Any]:
        return self.request("GET", "/v1/update/status")

    def check_update(self, repo: str | None = None) -> dict[str, Any]:
        path = "/v1/update/check"
        if repo:
            path = f"{path}?{urlencode({'repo': repo})}"
        return self.request("GET", path, timeout_s=max(self._timeout_s, 20.0))

    def apply_update(
        self,
        repo: str | None = None,
        *,
        force: bool = False,
        restart: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force": bool(force), "restart": bool(restart)}
        if repo:
            body["repo"] = repo
        return self.request(
            "POST",
            "/v1/update/apply",
            body,
            timeout_s=max(self._timeout_s, 90.0),
        )

    def pair_local(
        self,
        board_a: str,
        board_b: str,
        alias_a: str | None = None,
        alias_b: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "board_a": board_a,
            "board_b": board_b,
            "replace": bool(replace),
        }
        if alias_a is not None:
            body["alias_a"] = alias_a
        if alias_b is not None:
            body["alias_b"] = alias_b
        return self.request("POST", "/v1/pair/local", body, timeout_s=max(self._timeout_s, 30.0))

    def time_sync_all(self, unix_ms: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if unix_ms is not None:
            body["unix_ms"] = int(unix_ms)
        return self.request("POST", "/v1/time-sync-all", body)

    def flash_status(self) -> dict[str, Any]:
        return self.request("GET", "/v1/flash/status")

    def flash(
        self,
        image: str = "radio",
        devices: list[str] | None = None,
        upgrade_boards: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"image": image, "dry_run": bool(dry_run)}
        if devices is not None:
            body["devices"] = list(devices)
        if upgrade_boards is not None:
            body["upgrade_boards"] = list(upgrade_boards)
        return self.request("POST", "/v1/flash", body, timeout_s=max(self._timeout_s, 30.0))

    def iter_stream(
        self,
        board: str | None = None,
        since: int = 0,
    ) -> Iterator[dict[str, Any]]:
        """Yield parsed event dictionaries from the SSE ``/v1/stream`` endpoint."""
        qs = urlencode({"since": int(since)})
        rel_path = f"/v1/boards/{board}/stream?{qs}" if board is not None else f"/v1/stream?{qs}"
        full_path = f"{self._base_prefix}{rel_path}" if self._base_prefix else rel_path
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        conn = self._open_conn(timeout_s=max(self._timeout_s, 30.0))
        try:
            conn.request("GET", full_path, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                raw = resp.read()
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise AegisApiError(resp.status, "INVALID_RESPONSE", str(exc)) from exc
                if isinstance(data, dict):
                    raise AegisApiError(
                        resp.status,
                        str(data.get("error", f"HTTP_{resp.status}")),
                        str(data.get("detail", "")),
                        data,
                    )
                raise AegisApiError(resp.status, f"HTTP_{resp.status}", "")

            event_name: str | None = None
            event_id: str | None = None
            data_lines: list[str] = []

            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if data_lines:
                        raw_payload = "\n".join(data_lines)
                        try:
                            parsed = json.loads(raw_payload)
                        except json.JSONDecodeError:
                            parsed = {"data": raw_payload}
                        if isinstance(parsed, dict):
                            if "type" not in parsed and event_name:
                                parsed["type"] = event_name
                            if "seq" not in parsed and event_id and event_id.isdigit():
                                parsed["seq"] = int(event_id)
                            yield parsed
                    event_name = None
                    event_id = None
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                field, _, value = line.partition(":")
                if value.startswith(" "):
                    value = value[1:]
                if field == "event":
                    event_name = value
                elif field == "id":
                    event_id = value
                elif field == "data":
                    data_lines.append(value)
        finally:
            conn.close()

    def bootsel(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/bootsel", {}))

    def reboot(self, board: str) -> dict[str, Any]:
        return _unwrap_result(self.request("POST", f"/v1/boards/{board}/reboot", {}))


__all__ = [
    "AegisApiClient",
    "AegisApiError",
    "AegisNode",
    "CommandError",
    "DEFAULT_SOCKET_PATH",
    "DEFAULT_TOKEN_PATH",
]
