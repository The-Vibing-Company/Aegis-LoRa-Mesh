"""Fast API-backed Terminal Chat Room CLI, Split-Pane Curses TUI, and `--plain` fallback."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import getpass
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, TextIO

from .api import (
    DEFAULT_SOCKET_PATH,
    DEFAULT_TOKEN_PATH,
    AegisApiClient,
    AegisApiError,
    _unwrap_result,
)
from .pairing import (
    PairingFormatError,
    chunk_aegis_string,
    decode_aegis1_record,
    export_aegis_file,
    format_sas_banner,
    import_aegis_file,
)
from .qr_term import render_qr_terminal
from .tui import ANTENNA_POWER_WARNING, validate_tx_power

try:
    import curses
except ImportError:  # pragma: no cover - platform without curses
    curses = None  # type: ignore[assignment]

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ORIG_GETPASS = getpass.getpass


@dataclass
class ChatEntry:
    """Single message or system notice entry in the terminal chat room."""

    ts_ms: int
    direction: str  # "tx" | "rx" | "sys"
    text: str
    order: int = 0
    board_id: str | None = None
    contact_id: int | None = None
    peer_label: str = ""
    status: str = ""
    msg_id: str | None = None


def _fmt_hhmmss(ts_ms: int) -> str:
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0)
        return dt.strftime("%H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return "--:--:--"


def _host_package_root() -> str:
    return str(Path(__file__).resolve().parent.parent)


def _health_client(
    *,
    socket_path: str | Path | None,
    token_file: str | Path | None,
    tcp_bind: str | None,
    timeout_s: float = 0.4,
) -> AegisApiClient:
    if socket_path is not None:
        return AegisApiClient(
            socket_path=socket_path,
            token_file=token_file,
            timeout_s=timeout_s,
        )
    if tcp_bind:
        url = tcp_bind if tcp_bind.startswith("http") else f"http://{tcp_bind}"
        return AegisApiClient(
            socket_path=None,
            base_url=url,
            token_file=token_file,
            timeout_s=timeout_s,
        )
    return AegisApiClient(
        socket_path=DEFAULT_SOCKET_PATH,
        token_file=token_file,
        timeout_s=timeout_s,
    )


def ensure_daemon_running(
    socket_path: str | Path | None = DEFAULT_SOCKET_PATH,
    token_file: str | Path | None = DEFAULT_TOKEN_PATH,
    tcp_bind: str | None = None,
    web_dir: str | Path | None = None,
    serve_bundled_web: bool = False,
    timeout_s: float = 4.0,
) -> bool:
    """Ensure ``aegis serve`` is reachable; spawn it detached if not running.

    Returns ``False`` if an existing daemon responded immediately, or ``True``
    if a new background daemon was spawned and became healthy.
    """
    probe = _health_client(
        socket_path=socket_path,
        token_file=token_file,
        tcp_bind=tcp_bind,
        timeout_s=0.4,
    )
    try:
        health = probe.health()
        if isinstance(health, dict) and health.get("ok") is True:
            return False
    except (OSError, AegisApiError, http.client.HTTPException, TimeoutError, ValueError):
        pass

    cmd = [sys.executable, "-m", "aegis_host", "serve"]
    if socket_path is not None:
        cmd.extend(["--socket", str(socket_path)])
    if token_file is not None:
        cmd.extend(["--token-file", str(token_file)])
    if tcp_bind:
        cmd.extend(["--tcp", str(tcp_bind)])
    if web_dir is not None:
        cmd.extend(["--web-dir", str(web_dir)])
    if serve_bundled_web:
        cmd.append("--serve-bundled-web")

    env = os.environ.copy()
    pkg_root = _host_package_root()
    existing_pp = env.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p]
    if pkg_root not in pp_parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg_root, *pp_parts]) if pp_parts else pkg_root

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )

    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while True:
        rc = proc.poll()
        if rc is not None:
            raise RuntimeError(f"`aegis serve` exited early with status {rc}")
        try:
            health = probe.health()
            if isinstance(health, dict) and health.get("ok") is True:
                return True
        except (OSError, AegisApiError, http.client.HTTPException, TimeoutError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Timed out waiting {timeout_s:.1f}s for `aegis serve` daemon"
            )
        time.sleep(0.05)


class ChatCliController:
    """Decoupled MVC controller for the AEGIS-LoRa terminal chat room."""

    HELP_LINES: tuple[str, ...] = (
        "AEGIS-LoRa Chat Commands:",
        "  <text>                                  Send encrypted message to active peer",
        "  /board [<id|index|label>]               List or switch active board",
        "  /rename <name|--reset>                  Rename active board (persistent host display name)",
        "  /rescan                                 Rescan USB boards & BOOTSEL devices",
        "  /status                                 Show full active board status",
        "  /provision <label> [relay-locked]       Provision vault (hidden PIN + optional Duress PIN)",
        "  /unlock                                 Unlock active board (hidden PIN prompt)",
        "  /lock                                   Lock active board and clear RAM chat",
        "  /panic-wipe CONFIRM                     Zeroize flash vault & RAM keys",
        "  /contacts                               List paired contacts on active board",
        "  /to <cid|alias>                         Select active peer conversation",
        "  /alias <cid> <nickname>                 Set contact alias",
        "  /block <cid> | /unblock <cid>           Block or unblock a contact",
        "  /delete-contact <cid>                   Delete a paired contact",
        "  /pair offer [--qr] [--out <file>]       Create AEGIS1 offer (optionally render terminal QR)",
        "  /pair respond <AEGIS1:|path> [--qr]     Respond to peer offer, show QR & 6-word SAS",
        "  /pair import <AEGIS1:|path> [--qr]      Import peer response, show confirm QR & SAS",
        "  /pair confirm <AEGIS1:|path> [replace]  Confirm pairing & show 6-word SAS",
        "  /pair qr <AEGIS1:|path>                 Render terminal QR code(s) for an AEGIS1 record",
        "  /pair local <other_board> [replace]     Pair two local USB boards & show SAS",
        "  /pair-abort                             Abort in-progress pairing session",
        "  /rf [on|off]                            Enable/disable LoRa radio TX/RX",
        "  /power <2..20> [--confirm-power]        Set TX power (+2..+20 dBm; antenna guard >+2)",
        "  /mode fixed|fhss                        Set RF channel mode",
        "  /preset fast|balanced|long              Set LoRa modulation preset",
        "  /cover on|off [secs]                    Configure cover traffic",
        "  /relay-locked on|off                    Allow relay while vault is locked",
        "  /mesh-key generate|<64-hex>             Generate or install FHSS mesh key",
        "  /time-sync [all]                        Sync UTC clock on active or all boards",
        "  /flash [radio|bench] [--upgrade all|<board>] [--dry-run]",
        "                                          Flash BOOTSEL/connected RP2350 boards",
        "  /update [check|apply|status] [--repo owner/repo]",
        "                                          Check or install SHA-256 verified OTA app updates",
        "  /bootsel | /reboot                      Reboot active board to BOOTSEL or normal",
        "  /clear                                  Clear current transcript pane",
        "  /help | /quit                           Show help or exit",
    )

    def __init__(
        self,
        client: Any,
        *,
        initial_board: str | None = None,
        on_change: Callable[[], None] | None = None,
        on_output: Callable[[ChatEntry], None] | None = None,
    ) -> None:
        self.client = client
        self._lock = threading.RLock()
        self._on_change = on_change
        self._on_output = on_output
        self._initial_board = initial_board

        self.boards: list[dict[str, Any]] = []
        self.active_board_id: str | None = None
        self.status: dict[str, Any] = {}
        self.board_statuses: dict[str, dict[str, Any]] = {}
        self.contacts: list[dict[str, Any]] = []
        self.active_contact_id: int | None = None
        self.transcript: dict[tuple[str, int], list[ChatEntry]] = {}
        self.notices: list[ChatEntry] = []
        self.unread: dict[tuple[str, int], int] = {}
        self.bootsel_devices: list[dict[str, Any]] = []
        self.port_errors: list[dict[str, Any]] = []
        self.last_sas_banner: str | None = None
        self.pin_prompt_mode: str | None = None
        self.pin_prompt_label: str = "PIN: "
        self.running: bool = True

        self._pin_stage: str | None = None
        self._pin_context: dict[str, Any] = {}
        self._order_seq: int = 0
        self._last_sse_seq: int = 0

    def _notify(self) -> None:
        cb = self._on_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def _next_order(self) -> int:
        self._order_seq += 1
        return self._order_seq

    def _add_notice(
        self,
        text: str,
        *,
        board_id: str | None = None,
        ts_ms: int | None = None,
        emit: bool = True,
    ) -> ChatEntry:
        now_ms = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
        with self._lock:
            entry = ChatEntry(
                ts_ms=now_ms,
                direction="sys",
                text=text,
                order=self._next_order(),
                board_id=board_id if board_id is not None else self.active_board_id,
            )
            self.notices.append(entry)
            if len(self.notices) > 1000:
                self.notices = self.notices[-1000:]
        if emit and self._on_output is not None:
            self._on_output(entry)
        self._notify()
        return entry

    def _add_chat_entry(
        self,
        board_id: str,
        contact_id: int,
        entry: ChatEntry,
        *,
        emit: bool = True,
    ) -> ChatEntry:
        with self._lock:
            entry.order = self._next_order()
            key = (board_id, int(contact_id))
            bucket = self.transcript.setdefault(key, [])
            bucket.append(entry)
            if len(bucket) > 1000:
                del bucket[:-1000]
        if emit and self._on_output is not None:
            self._on_output(entry)
        self._notify()
        return entry

    def _api_call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        resp = self.client.request(method, path, body, timeout_s=timeout_s)
        return _unwrap_result(resp) if isinstance(resp, dict) else {}

    def _raw_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        resp = self.client.request(method, path, body, timeout_s=timeout_s)
        return resp if isinstance(resp, dict) else {}

    def bootstrap(self) -> None:
        """Load initial boards, active status, contacts, history, and BOOTSEL state."""
        self.refresh_boards(select_if_needed=True, preferred=self._initial_board)
        self._refresh_all_board_statuses()
        if self.active_board_id is not None:
            self.refresh_active_board_data()
        self.refresh_flash_status(quiet=True)

    def refresh_boards(
        self,
        *,
        select_if_needed: bool = True,
        preferred: str | None = None,
    ) -> list[dict[str, Any]]:
        resp = self.client.list_boards()
        boards = list(resp.get("boards", [])) if isinstance(resp, dict) else []
        port_errors = list(resp.get("port_errors", [])) if isinstance(resp, dict) else []
        with self._lock:
            self.boards = boards
            prev_errors = self.port_errors
            self.port_errors = port_errors
            ids = [str(b.get("board_id", "")) for b in boards]
            if preferred:
                found = self._resolve_board_id_locked(preferred)
                if found is not None:
                    self.active_board_id = found
            if select_if_needed:
                if self.active_board_id not in ids:
                    self.active_board_id = ids[0] if ids else None
            self.status = dict(self.board_statuses.get(self.active_board_id or "", {}))
        if port_errors and port_errors != prev_errors:
            for err in port_errors:
                if isinstance(err, dict) and err.get("error"):
                    self._add_notice(f"Port warning: {err['error']}", board_id=None)
        self._notify()
        return boards

    def _refresh_all_board_statuses(self) -> None:
        with self._lock:
            board_ids = [str(b.get("board_id", "")) for b in self.boards if b.get("board_id")]
        for bid in board_ids:
            try:
                st = _unwrap_result(self.client.status(bid))
            except Exception:
                continue
            with self._lock:
                self.board_statuses[bid] = st
                if bid == self.active_board_id:
                    self.status = dict(st)
        self._notify()

    def refresh_active_board_data(self) -> None:
        bid = self.active_board_id
        if not bid:
            with self._lock:
                self.status = {}
                self.contacts = []
                self.active_contact_id = None
            return
        try:
            st = _unwrap_result(self.client.status(bid))
        except Exception:
            st = {}
        with self._lock:
            if st:
                self.board_statuses[bid] = st
                if bid == self.active_board_id:
                    self.status = dict(st)
            unlocked = bool(st.get("unlocked", False))

        if unlocked:
            self.refresh_contacts(quiet=True)
            self.refresh_messages(quiet=True)
        else:
            with self._lock:
                if bid == self.active_board_id:
                    self.contacts = []
                    self.active_contact_id = None
        self._notify()

    def refresh_contacts(self, *, quiet: bool = False) -> list[dict[str, Any]]:
        bid = self.active_board_id
        if not bid:
            return []
        try:
            res = _unwrap_result(self.client.contacts(bid))
            contacts = list(res.get("contacts", [])) if isinstance(res, dict) else []
        except Exception as exc:
            if not quiet:
                self._add_notice(f"Contacts error: {exc}", board_id=bid)
            return []
        with self._lock:
            if bid == self.active_board_id:
                self.contacts = contacts
                valid_cids = {int(c["contact_id"]) for c in contacts if "contact_id" in c}
                if self.active_contact_id is not None and self.active_contact_id not in valid_cids:
                    self.active_contact_id = None
        self._notify()
        return contacts

    def refresh_messages(self, *, quiet: bool = False) -> None:
        bid = self.active_board_id
        if not bid:
            return
        try:
            raw = self._raw_request("GET", f"/v1/boards/{bid}/messages")
        except Exception as exc:
            if not quiet:
                self._add_notice(f"Messages fetch error: {exc}", board_id=bid)
            return
        msgs = raw.get("messages")
        if not isinstance(msgs, list):
            res = _unwrap_result(raw)
            msgs = res.get("messages") if isinstance(res, dict) else None
        if not isinstance(msgs, list):
            return
        for item in msgs:
            if isinstance(item, dict):
                self._ingest_recorded_message(bid, item, mark_unread=False, emit=False)
        self._notify()

    def refresh_flash_status(self, *, quiet: bool = False) -> dict[str, Any]:
        try:
            raw = self._raw_request("GET", "/v1/flash/status")
            res = _unwrap_result(raw)
        except Exception as exc:
            if not quiet:
                self._add_notice(f"Flash status error: {exc}")
            return {}
        devs = res.get("bootsel_devices", res.get("devices", res.get("bootsel", [])))
        if isinstance(devs, list):
            with self._lock:
                self.bootsel_devices = list(devs)
            self._notify()
        return res

    def _resolve_board_id_locked(self, target: str) -> str | None:
        for b in self.boards:
            if str(b.get("board_id", "")) == target:
                return str(b["board_id"])
        label_matches = [
            str(b["board_id"])
            for b in self.boards
            if b.get("label") and str(b["label"]) == target
        ]
        if len(label_matches) == 1:
            return label_matches[0]
        lower_matches = [
            str(b["board_id"])
            for b in self.boards
            if b.get("label") and str(b["label"]).lower() == target.lower()
        ]
        if len(lower_matches) == 1:
            return lower_matches[0]
        if target.isdigit():
            idx = int(target)
            if 0 <= idx < len(self.boards):
                return str(self.boards[idx].get("board_id", ""))
        for b in self.boards:
            port = str(b.get("port", ""))
            realpath = str(b.get("realpath", ""))
            if Path(port).name == target or Path(realpath).name == target:
                return str(b.get("board_id", ""))
        return None

    def board_display_name(self, board_id: str | None = None) -> str:
        with self._lock:
            bid = board_id or self.active_board_id
            if not bid:
                return "(no board)"
            st = self.board_statuses.get(bid, {})
            if isinstance(st.get("label"), str) and st["label"]:
                return str(st["label"])
            for b in self.boards:
                if b.get("board_id") == bid and b.get("label"):
                    return str(b["label"])
            return bid

    def contact_display_name(self, contact_id: int | None = None) -> str:
        with self._lock:
            cid = contact_id if contact_id is not None else self.active_contact_id
            if cid is None:
                return "(no peer)"
            for c in self.contacts:
                if int(c.get("contact_id", -1)) == int(cid):
                    alias = str(c.get("alias") or "").strip()
                    fp = str(c.get("pubkey_fp") or "").strip()
                    if alias:
                        return alias
                    if fp:
                        return f"#{cid} ({fp[:8]})"
                    return f"#{cid}"
            return f"#{cid}"

    def _resolve_contact_id(self, target: str) -> int | None:
        with self._lock:
            contacts = list(self.contacts)
        if not contacts and self.active_board_id:
            contacts = self.refresh_contacts(quiet=True)

        stripped = target.strip()
        if stripped.lstrip("#").isdigit():
            cid = int(stripped.lstrip("#"))
            for c in contacts:
                if int(c.get("contact_id", -1)) == cid:
                    return cid
            return cid

        lower = stripped.lower()
        for c in contacts:
            alias = str(c.get("alias") or "").strip()
            if alias and alias.lower() == lower:
                return int(c["contact_id"])
        fp_matches = [
            int(c["contact_id"])
            for c in contacts
            if str(c.get("pubkey_fp") or "").lower().startswith(lower)
        ]
        if len(fp_matches) == 1:
            return fp_matches[0]
        return None

    def visible_entries(self) -> list[ChatEntry]:
        with self._lock:
            bid = self.active_board_id
            cid = self.active_contact_id
            msgs = list(self.transcript.get((bid, cid), [])) if (bid and cid is not None) else []
            notices = [
                n for n in self.notices if n.board_id is None or n.board_id == bid
            ]
        combined = msgs + notices
        combined.sort(key=lambda e: e.order)
        return combined

    def cycle_active(self) -> str:
        """Cycle through contacts on active board, or boards if no contacts."""
        with self._lock:
            bid = self.active_board_id
            if self.contacts and bid:
                cids = [int(c["contact_id"]) for c in self.contacts if "contact_id" in c]
                if cids:
                    if self.active_contact_id in cids:
                        idx = (cids.index(self.active_contact_id) + 1) % len(cids)
                    else:
                        idx = 0
                    new_cid = cids[idx]
                    self.active_contact_id = new_cid
                    self.unread.pop((bid, new_cid), None)
                    peer = self.contact_display_name(new_cid)
                    self._notify()
                    return f"Active peer: {peer}"
            if len(self.boards) > 1:
                bids = [str(b.get("board_id", "")) for b in self.boards]
                idx = (bids.index(bid) + 1) % len(bids) if bid in bids else 0
                next_bid = bids[idx]
                self.active_board_id = next_bid
                self.active_contact_id = None
                self.status = dict(self.board_statuses.get(next_bid, {}))
            else:
                return "Nothing to cycle"
        self.refresh_active_board_data()
        return f"Switched to board {self.board_display_name()}"

    def cancel_pin_prompt(self) -> str:
        with self._lock:
            self.pin_prompt_mode = None
            self.pin_prompt_label = "PIN: "
            self._pin_stage = None
            self._pin_context.clear()
        return self._add_notice("PIN prompt cancelled.").text

    def submit_pin(self, pin: str) -> str:
        """Process one step of the hidden PIN prompt state machine."""
        with self._lock:
            mode = self.pin_prompt_mode
            stage = self._pin_stage
            ctx = dict(self._pin_context)

        if mode is None or stage is None:
            return ""

        bid = str(ctx.get("board_id") or self.active_board_id or "")
        if not bid:
            self.cancel_pin_prompt()
            return self._add_notice("No active board selected.").text

        if stage == "unlock_pin":
            self._clear_pin_state()
            if not pin:
                return self._add_notice("Unlock cancelled (empty PIN).", board_id=bid).text
            try:
                res = _unwrap_result(self.client.unlock(bid, pin))
            except Exception as exc:
                return self._add_notice(f"Unlock failed on {self.board_display_name(bid)}: {exc}", board_id=bid).text
            with self._lock:
                st = dict(self.board_statuses.get(bid, {}))
                st.update(res)
                st["unlocked"] = True
                self.board_statuses[bid] = st
                if bid == self.active_board_id:
                    self.status = dict(st)
            self.refresh_active_board_data()
            return self._add_notice(f"Unlocked {self.board_display_name(bid)}.", board_id=bid).text

        if stage == "prov_pin":
            if not pin:
                self._clear_pin_state()
                return self._add_notice("Provision cancelled (empty PIN).", board_id=bid).text
            with self._lock:
                self._pin_context["pin"] = pin
                self._pin_stage = "prov_confirm"
                self.pin_prompt_label = "Confirm Vault PIN: "
            self._notify()
            return "Confirm Vault PIN"

        if stage == "prov_confirm":
            first_pin = str(ctx.get("pin", ""))
            if pin != first_pin:
                self._clear_pin_state()
                return self._add_notice("Provision aborted: PIN confirmation mismatch.", board_id=bid).text
            with self._lock:
                self._pin_stage = "prov_duress"
                self.pin_prompt_label = "Duress PIN (optional, Enter to skip): "
            self._notify()
            return "Enter optional Duress PIN"

        if stage == "prov_duress":
            first_pin = str(ctx.get("pin", ""))
            label = str(ctx.get("label", "aegis-node"))
            relay_locked = bool(ctx.get("relay_while_locked", False))
            duress = pin if pin else None
            self._clear_pin_state()
            try:
                res = _unwrap_result(
                    self.client.provision(
                        bid,
                        label=label,
                        pin=first_pin,
                        duress_pin=duress,
                        relay_while_locked=relay_locked,
                    )
                )
            except Exception as exc:
                return self._add_notice(f"Provision failed: {exc}", board_id=bid).text
            with self._lock:
                st = dict(self.board_statuses.get(bid, {}))
                st.update(res)
                st["label"] = label
                st["provisioned"] = True
                st.setdefault("unlocked", True)
                self.board_statuses[bid] = st
                if bid == self.active_board_id:
                    self.status = dict(st)
                for b in self.boards:
                    if b.get("board_id") == bid:
                        b["label"] = label
            self.refresh_active_board_data()
            return self._add_notice(f"Provisioned {label} ({bid}).", board_id=bid).text

        self._clear_pin_state()
        return ""

    def _clear_pin_state(self) -> None:
        with self._lock:
            self.pin_prompt_mode = None
            self.pin_prompt_label = "PIN: "
            self._pin_stage = None
            self._pin_context.clear()
        self._notify()

    def execute_line(self, raw_line: str) -> str:
        """Execute a user input line synchronously (plain text sends synchronously)."""
        line = raw_line.strip()
        if not line:
            return ""
        if not line.startswith("/"):
            return self.send_sync(line)
        return self._execute_slash(line)

    def execute_line_async(
        self,
        raw_line: str,
        *,
        on_done: Callable[[str], None] | None = None,
    ) -> threading.Thread | None:
        """Run plain-text send in a background thread so UI never blocks on ACK retries."""
        line = raw_line.strip()
        if not line:
            return None
        if line.startswith("/"):
            res = self._execute_slash(line)
            if on_done is not None:
                on_done(res)
            return None

        def _worker() -> None:
            res = self.send_sync(line)
            if on_done is not None:
                on_done(res)

        thr = threading.Thread(target=_worker, name="aegis-chat-send", daemon=True)
        thr.start()
        return thr

    def send_sync(self, text: str) -> str:
        """Send plaintext message synchronously to active board & active peer."""
        with self._lock:
            bid = self.active_board_id
            cid = self.active_contact_id
        if not bid:
            return self._add_notice("No active board selected. Use /board or /rescan.").text
        if cid is None:
            return self._add_notice("No peer selected. Use /to <cid|alias> first.", board_id=bid).text

        peer_name = self.contact_display_name(cid)
        entry = ChatEntry(
            ts_ms=int(time.time() * 1000),
            direction="tx",
            text=text,
            board_id=bid,
            contact_id=cid,
            peer_label=peer_name,
            status="Sending...",
        )
        self._add_chat_entry(bid, cid, entry, emit=False)

        try:
            resp = self.client.request(
                "POST",
                f"/v1/boards/{bid}/send",
                {"contact_id": int(cid), "text": text, "timeout_s": 40.0},
                timeout_s=45.0,
            )
            res = _unwrap_result(resp) if isinstance(resp, dict) else {}
            status = str(res.get("status", "Delivered"))
            with self._lock:
                entry.status = status
                if res.get("msg_id") is not None:
                    entry.msg_id = str(res["msg_id"])
            if self._on_output is not None:
                self._on_output(entry)
            self._notify()
            return status
        except Exception as exc:
            err_status = f"Failed: {exc}"
            with self._lock:
                entry.status = err_status
            if self._on_output is not None:
                self._on_output(entry)
            self._notify()
            return err_status

    def _require_board(self) -> str | None:
        if not self.active_board_id:
            self._add_notice("No active board selected. Run /rescan or /board.")
            return None
        return self.active_board_id

    def _execute_slash(self, line: str) -> str:
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            return self._add_notice(f"Command parse error: {exc}").text
        if not parts:
            return ""
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("/quit", "/exit"):
            self.running = False
            self._notify()
            return "Exiting AEGIS chat"
        if cmd == "/help":
            return self._cmd_help()
        if cmd == "/clear":
            return self._cmd_clear()
        if cmd == "/rescan":
            return self._cmd_rescan()
        if cmd == "/board":
            return self._cmd_board(args)
        if cmd == "/rename":
            return self._cmd_rename(args)
        if cmd == "/status":
            return self._cmd_status()
        if cmd == "/provision":
            return self._cmd_provision(args)
        if cmd == "/unlock":
            return self._cmd_unlock(args)
        if cmd == "/lock":
            return self._cmd_lock()
        if cmd == "/panic-wipe":
            return self._cmd_panic_wipe(args)
        if cmd == "/contacts":
            return self._cmd_contacts()
        if cmd == "/to":
            return self._cmd_to(args)
        if cmd == "/alias":
            return self._cmd_alias(args)
        if cmd == "/block":
            return self._cmd_block(args, blocked=True)
        if cmd == "/unblock":
            return self._cmd_block(args, blocked=False)
        if cmd == "/delete-contact":
            return self._cmd_delete_contact(args)
        if cmd == "/pair":
            return self._cmd_pair(args)
        if cmd == "/pair-abort":
            return self._cmd_pair_abort()
        if cmd == "/rf":
            return self._cmd_rf(args)
        if cmd == "/power":
            return self._cmd_power(args)
        if cmd == "/mode":
            return self._cmd_mode(args)
        if cmd == "/preset":
            return self._cmd_preset(args)
        if cmd == "/cover":
            return self._cmd_cover(args)
        if cmd == "/relay-locked":
            return self._cmd_relay_locked(args)
        if cmd == "/mesh-key":
            return self._cmd_mesh_key(args)
        if cmd == "/time-sync":
            return self._cmd_time_sync(args)
        if cmd == "/flash":
            return self._cmd_flash(args)
        if cmd == "/update":
            return self._cmd_update(args)
        if cmd == "/bootsel":
            return self._cmd_reboot(bootsel=True)
        if cmd == "/reboot":
            return self._cmd_reboot(bootsel=("--bootsel" in args))

        return self._add_notice(f"Unknown command: {cmd} (type /help)").text

    def _cmd_help(self) -> str:
        msg = "\n".join(self.HELP_LINES)
        return self._add_notice(msg).text

    def _cmd_clear(self) -> str:
        with self._lock:
            bid = self.active_board_id
            cid = self.active_contact_id
            if bid and cid is not None:
                self.transcript.pop((bid, cid), None)
            self.notices = [
                n for n in self.notices if n.board_id not in (None, bid)
            ]
        if bid and cid is not None and hasattr(self.client, "clear_messages"):
            try:
                self.client.clear_messages(bid, contact_id=cid)
            except TypeError:
                try:
                    self.client.clear_messages(bid)
                except Exception:
                    pass
            except Exception:
                pass
        self._notify()
        return "Cleared transcript"

    def _cmd_rescan(self) -> str:
        try:
            resp = self.client.rescan_boards()
        except Exception as exc:
            return self._add_notice(f"Rescan failed: {exc}").text
        boards = list(resp.get("boards", [])) if isinstance(resp, dict) else []
        port_errors = list(resp.get("port_errors", [])) if isinstance(resp, dict) else []
        with self._lock:
            self.boards = boards
            self.port_errors = port_errors
            ids = [str(b.get("board_id", "")) for b in boards]
            if self.active_board_id not in ids:
                self.active_board_id = ids[0] if ids else None
                self.active_contact_id = None
        self._refresh_all_board_statuses()
        if self.active_board_id:
            self.refresh_active_board_data()
        self.refresh_flash_status(quiet=True)
        for err in port_errors:
            if isinstance(err, dict) and err.get("error"):
                self._add_notice(f"Port warning: {err['error']}", board_id=None)
        names = [str(b.get("label") or b.get("board_id")) for b in boards]
        return self._add_notice(f"Rescanned boards ({len(boards)}): {', '.join(names) or 'none'}").text

    def _cmd_board(self, args: list[str]) -> str:
        if not args:
            if not self.boards:
                return self._add_notice("No boards connected. Run /rescan.").text
            lines = ["Connected boards:"]
            for idx, b in enumerate(self.boards):
                bid = str(b.get("board_id", ""))
                lbl = str(b.get("label") or bid)
                st = self.board_statuses.get(bid, {})
                lock_s = "U" if st.get("unlocked") else "L"
                rf_s = "RF:ON" if st.get("rf_enabled") else "RF:OFF"
                mark = "*" if bid == self.active_board_id else " "
                lines.append(f"  {mark}[{idx}] {lbl} (id={bid}, {lock_s}, {rf_s})")
            return self._add_notice("\n".join(lines)).text

        target = args[0]
        if target.lower() == "rename":
            return self._cmd_rename(args[1:])
        with self._lock:
            bid = self._resolve_board_id_locked(target)
        if bid is None:
            return self._add_notice(f"Board {target!r} not found.").text
        with self._lock:
            self.active_board_id = bid
            self.active_contact_id = None
            self.status = dict(self.board_statuses.get(bid, {}))
        self.refresh_active_board_data()
        return self._add_notice(f"Switched active board to {self.board_display_name(bid)} ({bid}).", board_id=bid).text

    def _cmd_rename(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if not args:
            return self._add_notice("Usage: /rename <new_name> | /rename --reset", board_id=bid).text
        new_name = "" if args == ["--reset"] else " ".join(args).strip()
        try:
            res = self._api_call("PATCH", f"/v1/boards/{bid}/name", {"name": new_name})
        except Exception as exc:
            return self._add_notice(f"Rename failed: {exc}", board_id=bid).text
        eff_label = str(res.get("label") or new_name or bid)
        with self._lock:
            for b in self.boards:
                if b.get("board_id") == bid:
                    b["label"] = eff_label
            st = dict(self.board_statuses.get(bid, {}))
            st["label"] = eff_label
            if "firmware_label" in res:
                st["firmware_label"] = res["firmware_label"]
            self.board_statuses[bid] = st
            if bid == self.active_board_id:
                self.status = dict(st)
        self._notify()
        return self._add_notice(f"Renamed board {bid} to {eff_label!r}.", board_id=bid).text

    def _cmd_status(self) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        try:
            st = _unwrap_result(self.client.status(bid))
        except Exception as exc:
            return self._add_notice(f"Status error: {exc}", board_id=bid).text
        with self._lock:
            self.board_statuses[bid] = st
            if bid == self.active_board_id:
                self.status = dict(st)

        lines = [
            f"Status for {st.get('label') or bid} ({bid}):",
            f"  provisioned={st.get('provisioned')} unlocked={st.get('unlocked')} contacts={st.get('contacts_count', 0)}",
            f"  radio_available={st.get('radio_available')} version={st.get('radio_version')} dio0_ok={st.get('radio_dio0_ok')} stage={st.get('radio_stage')}",
            f"  rf_enabled={st.get('rf_enabled')} tx_power=+{st.get('tx_power_dbm', '?')}dBm mode={st.get('rf_mode')} preset={st.get('preset')}",
            f"  cover_traffic={st.get('cover_traffic')} mean_secs={st.get('cover_mean_secs')} relay_while_locked={st.get('relay_while_locked')}",
            f"  has_mesh_rf_key={st.get('has_mesh_rf_key')} time_valid={st.get('time_valid')} unix_seconds={st.get('unix_seconds')}",
        ]
        if "counters" in st:
            lines.append(f"  counters={st.get('counters')}")
        return self._add_notice("\n".join(lines), board_id=bid).text

    def _cmd_provision(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if not args:
            return self._add_notice("Usage: /provision <label> [relay-locked]", board_id=bid).text

        label = args[0]
        relay_locked = False
        inline_pin: str | None = None
        inline_duress: str | None = None
        i = 1
        while i < len(args):
            tok = args[i]
            if tok in ("relay-locked", "--relay-locked"):
                relay_locked = True
            elif tok == "--pin" and i + 1 < len(args):
                inline_pin = args[i + 1]
                i += 1
            elif tok == "--duress-pin" and i + 1 < len(args):
                inline_duress = args[i + 1]
                i += 1
            else:
                return self._add_notice("Usage: /provision <label> [relay-locked]", board_id=bid).text
            i += 1

        if inline_pin is not None:
            try:
                res = _unwrap_result(
                    self.client.provision(
                        bid,
                        label=label,
                        pin=inline_pin,
                        duress_pin=inline_duress,
                        relay_while_locked=relay_locked,
                    )
                )
            except Exception as exc:
                return self._add_notice(f"Provision failed: {exc}", board_id=bid).text
            with self._lock:
                st = dict(self.board_statuses.get(bid, {}))
                st.update(res)
                st["label"] = label
                st["provisioned"] = True
                self.board_statuses[bid] = st
                if bid == self.active_board_id:
                    self.status = dict(st)
            self.refresh_active_board_data()
            return self._add_notice(f"Provisioned {label} ({bid}).", board_id=bid).text

        with self._lock:
            self.pin_prompt_mode = "provision"
            self._pin_stage = "prov_pin"
            self.pin_prompt_label = "New Vault PIN: "
            self._pin_context = {
                "board_id": bid,
                "label": label,
                "relay_while_locked": relay_locked,
            }
        self._notify()
        return "Enter New Vault PIN (hidden)"

    def _cmd_unlock(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if args:
            return self._add_notice(
                "Security guard: never pass PIN in command text. Run /unlock and type it at the hidden prompt.",
                board_id=bid,
            ).text
        with self._lock:
            self.pin_prompt_mode = "unlock"
            self._pin_stage = "unlock_pin"
            self.pin_prompt_label = "Vault PIN: "
            self._pin_context = {"board_id": bid}
        self._notify()
        return "Enter Vault PIN (hidden)"

    def _cmd_lock(self) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        try:
            self.client.lock(bid)
        except Exception as exc:
            return self._add_notice(f"Lock failed: {exc}", board_id=bid).text
        self._clear_board_secrets(bid)
        return self._add_notice(
            f"Locked {self.board_display_name(bid)}; cleared contacts & RAM transcript.",
            board_id=bid,
        ).text

    def _clear_board_secrets(self, bid: str, *, wiped: bool = False) -> None:
        with self._lock:
            for key in [k for k in self.transcript if k[0] == bid]:
                self.transcript.pop(key, None)
            for key in [k for k in self.unread if k[0] == bid]:
                self.unread.pop(key, None)
            st = dict(self.board_statuses.get(bid, {}))
            st["unlocked"] = False
            if wiped:
                st["provisioned"] = False
            self.board_statuses[bid] = st
            if bid == self.active_board_id:
                self.status = dict(st)
                self.contacts = []
                self.active_contact_id = None
        self._notify()

    def _cmd_panic_wipe(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if args != ["CONFIRM"]:
            return self._add_notice(
                "Safety guard: run `/panic-wipe CONFIRM` to zeroize flash vault and RAM.",
                board_id=bid,
            ).text
        try:
            self.client.panic_wipe(bid, confirm=True)
        except Exception as exc:
            return self._add_notice(f"Panic-wipe failed: {exc}", board_id=bid).text
        self._clear_board_secrets(bid, wiped=True)
        return self._add_notice(f"PANIC WIPE executed on {self.board_display_name(bid)}.", board_id=bid).text

    def _cmd_contacts(self) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        try:
            res = _unwrap_result(self.client.contacts(bid))
        except Exception as exc:
            return self._add_notice(f"Contacts error: {exc}", board_id=bid).text
        contacts = list(res.get("contacts", [])) if isinstance(res, dict) else []
        with self._lock:
            self.contacts = contacts
        if not contacts:
            return self._add_notice("No paired contacts.", board_id=bid).text
        lines = [f"Contacts on {self.board_display_name(bid)}:"]
        for c in contacts:
            cid = c.get("contact_id")
            alias = c.get("alias") or "(no alias)"
            fp = c.get("pubkey_fp", "?")
            blk = " [BLK]" if c.get("blocked") else ""
            mark = "*" if cid == self.active_contact_id else " "
            lines.append(f"  {mark}[{cid}] {alias} fp={fp} ns={c.get('ns', 0)} nr={c.get('nr', 0)}{blk}")
        return self._add_notice("\n".join(lines), board_id=bid).text

    def _cmd_to(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) != 1:
            return self._add_notice("Usage: /to <cid|alias>", board_id=bid).text
        cid = self._resolve_contact_id(args[0])
        if cid is None:
            return self._add_notice(f"Peer {args[0]!r} not found in contacts.", board_id=bid).text
        with self._lock:
            self.active_contact_id = cid
            self.unread.pop((bid, cid), None)
        self.refresh_messages(quiet=True)
        return self._add_notice(f"Active peer set to {self.contact_display_name(cid)} (#{cid}).", board_id=bid).text

    def _cmd_alias(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) < 2:
            return self._add_notice("Usage: /alias <cid> <nickname>", board_id=bid).text
        cid = self._resolve_contact_id(args[0])
        if cid is None:
            return self._add_notice(f"Invalid contact id: {args[0]!r}", board_id=bid).text
        nickname = " ".join(args[1:]).strip()
        try:
            self._api_call(
                "PATCH",
                f"/v1/boards/{bid}/contacts/{cid}/alias",
                {"alias": nickname},
            )
        except Exception as exc:
            return self._add_notice(f"Alias update failed: {exc}", board_id=bid).text
        with self._lock:
            for c in self.contacts:
                if int(c.get("contact_id", -1)) == cid:
                    c["alias"] = nickname
        self.refresh_contacts(quiet=True)
        return self._add_notice(f"Contact #{cid} alias set to {nickname!r}.", board_id=bid).text

    def _cmd_block(self, args: list[str], *, blocked: bool) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        op = "/block" if blocked else "/unblock"
        if len(args) != 1:
            return self._add_notice(f"Usage: {op} <cid>", board_id=bid).text
        cid = self._resolve_contact_id(args[0])
        if cid is None:
            return self._add_notice(f"Invalid contact id: {args[0]!r}", board_id=bid).text
        try:
            if blocked:
                self.client.block_contact(bid, cid)
            else:
                self.client.unblock_contact(bid, cid)
        except Exception as exc:
            return self._add_notice(f"{op} failed: {exc}", board_id=bid).text
        self.refresh_contacts(quiet=True)
        verb = "Blocked" if blocked else "Unblocked"
        return self._add_notice(f"{verb} contact #{cid}.", board_id=bid).text

    def _cmd_delete_contact(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) != 1:
            return self._add_notice("Usage: /delete-contact <cid>", board_id=bid).text
        cid = self._resolve_contact_id(args[0])
        if cid is None:
            return self._add_notice(f"Invalid contact id: {args[0]!r}", board_id=bid).text
        try:
            self.client.delete_contact(bid, cid)
        except Exception as exc:
            return self._add_notice(f"Delete contact failed: {exc}", board_id=bid).text
        with self._lock:
            if self.active_contact_id == cid:
                self.active_contact_id = None
            self.transcript.pop((bid, cid), None)
            self.unread.pop((bid, cid), None)
        self.refresh_contacts(quiet=True)
        return self._add_notice(f"Deleted contact #{cid}.", board_id=bid).text

    def _load_pairing_record(self, source: str) -> str:
        cleaned = source.strip()
        if cleaned.startswith("AEGIS1:"):
            decode_aegis1_record(cleaned)
            return cleaned
        path = Path(cleaned)
        if path.is_file():
            return import_aegis_file(path)
        decode_aegis1_record(cleaned)
        return cleaned

    def _maybe_format_sas(self, res: dict[str, Any], *, peer_label: str | None = None) -> str | None:
        words = res.get("sas_words") or res.get("sas")
        if not isinstance(words, list) or len(words) != 6:
            return None
        fp = res.get("fingerprint_hex") or res.get("fingerprint") or res.get("pubkey_fp")
        label = peer_label or res.get("peer_label") or res.get("alias")
        banner = format_sas_banner(
            [str(w) for w in words],
            fingerprint_hex=str(fp) if fp else None,
            peer_label=str(label) if label else None,
        )
        with self._lock:
            self.last_sas_banner = banner
        return banner

    def _format_record_qrs(self, rec: str, title: str) -> list[str]:
        cleaned = rec.strip()
        if not cleaned.startswith("AEGIS1:"):
            return []
        if len(cleaned) <= 480:
            frames = [cleaned]
        else:
            frames = chunk_aegis_string(cleaned, max_chunk_chars=440)
        lines: list[str] = []
        total = len(frames)
        for idx, frame in enumerate(frames, start=1):
            label = f"{title} QR" if total == 1 else f"{title} QR [{idx}/{total}]"
            lines.append(label)
            lines.append(render_qr_terminal(frame))
        return lines

    def _cmd_pair(self, args: list[str]) -> str:
        if not args:
            bid = self._require_board()
            if not bid:
                return "No active board"
            return self._add_notice(
                "Usage: /pair offer [--qr] | respond <rec|path> [--qr] | import <rec|path> [--qr] | confirm <rec|path> [replace] | qr <rec|path> | local <board> [replace]",
                board_id=bid,
            ).text

        sub = args[0].lower()
        rest = args[1:]

        if sub == "qr":
            if not rest:
                return self._add_notice("Usage: /pair qr <AEGIS1:|path>").text
            try:
                record = self._load_pairing_record(rest[0])
                qr_lines = self._format_record_qrs(record, "AEGIS1 Pairing")
            except (OSError, PairingFormatError, Exception) as exc:
                return self._add_notice(f"QR encode failed: {exc}").text
            return self._add_notice("\n".join(qr_lines)).text

        bid = self._require_board()
        if not bid:
            return "No active board"

        if sub == "abort":
            return self._cmd_pair_abort()

        if sub == "offer":
            out_path: str | None = None
            show_qr = False
            i = 0
            while i < len(rest):
                if rest[i] == "--qr":
                    show_qr = True
                elif rest[i] == "--out" and i + 1 < len(rest):
                    out_path = rest[i + 1]
                    i += 1
                else:
                    return self._add_notice("Usage: /pair offer [--qr] [--out <path>]", board_id=bid).text
                i += 1
            try:
                res = _unwrap_result(self.client.pair_offer(bid))
            except Exception as exc:
                return self._add_notice(f"Pair offer failed: {exc}", board_id=bid).text
            rec = res.get("record") or res.get("offer") or res.get("aegis") or ""
            lines = [f"Pairing Offer ({self.board_display_name(bid)}):", str(rec)]
            if show_qr and isinstance(rec, str):
                lines.extend(self._format_record_qrs(rec, "Pairing Offer"))
            if out_path and isinstance(rec, str) and rec.startswith("AEGIS1:"):
                saved = export_aegis_file(out_path, rec)
                lines.append(f"Saved offer to {saved}")
            return self._add_notice("\n".join(lines), board_id=bid).text

        if sub == "respond":
            if not rest:
                return self._add_notice("Usage: /pair respond <AEGIS1:|path> [--qr] [--out <path>]", board_id=bid).text
            out_path = None
            show_qr = False
            i = 1
            while i < len(rest):
                if rest[i] == "--qr":
                    show_qr = True
                elif rest[i] == "--out" and i + 1 < len(rest):
                    out_path = rest[i + 1]
                    i += 1
                i += 1
            try:
                record = self._load_pairing_record(rest[0])
                res = _unwrap_result(self.client.pair_respond(bid, record))
            except (OSError, PairingFormatError, Exception) as exc:
                return self._add_notice(f"Pair respond failed: {exc}", board_id=bid).text
            resp_rec = res.get("record") or res.get("response") or res.get("aegis") or ""
            conf_rec = res.get("confirm") or ""
            parts_out = [f"Pairing Response ({self.board_display_name(bid)}):", str(resp_rec)]
            if conf_rec:
                parts_out.append("Pairing Confirm (share with peer once verified):")
                parts_out.append(str(conf_rec))
            if show_qr and isinstance(resp_rec, str):
                parts_out.extend(self._format_record_qrs(resp_rec, "Pairing Response"))
                if isinstance(conf_rec, str) and conf_rec:
                    parts_out.extend(self._format_record_qrs(conf_rec, "Pairing Confirm"))
            if out_path and isinstance(resp_rec, str) and resp_rec.startswith("AEGIS1:"):
                saved = export_aegis_file(
                    out_path,
                    resp_rec,
                    sas_words=res.get("sas_words"),
                    fingerprint_hex=res.get("fingerprint_hex") or res.get("fingerprint"),
                )
                parts_out.append(f"Saved response to {saved}")
            banner = self._maybe_format_sas(res)
            if banner:
                parts_out.append(banner)
            return self._add_notice("\n".join(parts_out), board_id=bid).text

        if sub == "import":
            if not rest:
                return self._add_notice("Usage: /pair import <AEGIS1:|path> [--qr] [--out <path>]", board_id=bid).text
            out_path = None
            show_qr = False
            i = 1
            while i < len(rest):
                if rest[i] == "--qr":
                    show_qr = True
                elif rest[i] == "--out" and i + 1 < len(rest):
                    out_path = rest[i + 1]
                    i += 1
                i += 1
            try:
                record = self._load_pairing_record(rest[0])
                res = _unwrap_result(self.client.pair_import_response(bid, record))
            except (OSError, PairingFormatError, Exception) as exc:
                return self._add_notice(f"Pair import failed: {exc}", board_id=bid).text
            conf_rec = res.get("record") or res.get("confirm") or res.get("aegis") or ""
            parts_out = [f"Imported Pairing Response ({self.board_display_name(bid)}):"]
            if conf_rec:
                parts_out.append(str(conf_rec))
            if show_qr and isinstance(conf_rec, str):
                parts_out.extend(self._format_record_qrs(conf_rec, "Pairing Confirm"))
            if out_path and isinstance(conf_rec, str) and conf_rec.startswith("AEGIS1:"):
                saved = export_aegis_file(
                    out_path,
                    conf_rec,
                    sas_words=res.get("sas_words"),
                    fingerprint_hex=res.get("fingerprint_hex") or res.get("fingerprint"),
                )
                parts_out.append(f"Saved confirm to {saved}")
            banner = self._maybe_format_sas(res)
            if banner:
                parts_out.append(banner)
            return self._add_notice("\n".join(parts_out), board_id=bid).text

        if sub == "confirm":
            if not rest:
                return self._add_notice("Usage: /pair confirm <AEGIS1:|path> [replace]", board_id=bid).text
            replace = any(tok in ("replace", "--replace") for tok in rest[1:])
            try:
                record = self._load_pairing_record(rest[0])
                res = _unwrap_result(self.client.pair_confirm(bid, record, replace=replace))
            except (OSError, PairingFormatError, Exception) as exc:
                return self._add_notice(f"Pair confirm failed: {exc}", board_id=bid).text
            parts_out = [f"Pairing confirmed on {self.board_display_name(bid)}."]
            banner = self._maybe_format_sas(res)
            if banner:
                parts_out.append(banner)
            self.refresh_contacts(quiet=True)
            return self._add_notice("\n".join(parts_out), board_id=bid).text

        if sub == "local":
            if not rest:
                return self._add_notice("Usage: /pair local <other_board> [replace]", board_id=bid).text
            other_ref = rest[0]
            with self._lock:
                other_id = self._resolve_board_id_locked(other_ref) or other_ref
            replace = False
            alias_a: str | None = None
            alias_b: str | None = None
            idx = 1
            while idx < len(rest):
                tok = rest[idx]
                if tok in ("replace", "--replace"):
                    replace = True
                elif tok == "--alias-a" and idx + 1 < len(rest):
                    alias_a = rest[idx + 1]
                    idx += 1
                elif tok == "--alias-b" and idx + 1 < len(rest):
                    alias_b = rest[idx + 1]
                    idx += 1
                idx += 1
            body: dict[str, Any] = {"board_a": bid, "board_b": other_id}
            if alias_a is not None:
                body["alias_a"] = alias_a
            if alias_b is not None:
                body["alias_b"] = alias_b
            if replace:
                body["replace"] = True
            try:
                res = self._api_call("POST", "/v1/pair/local", body)
            except Exception as exc:
                return self._add_notice(f"Local pair failed: {exc}", board_id=bid).text
            parts_out = [f"Local pairing complete: {self.board_display_name(bid)} <-> {self.board_display_name(other_id)}"]
            banner = self._maybe_format_sas(res, peer_label=self.board_display_name(other_id))
            if banner:
                parts_out.append(banner)
            self.refresh_contacts(quiet=True)
            return self._add_notice("\n".join(parts_out), board_id=bid).text

        return self._add_notice(f"Unknown /pair subcommand: {sub}", board_id=bid).text

    def _cmd_pair_abort(self) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        try:
            self.client.pair_abort(bid)
        except Exception as exc:
            return self._add_notice(f"Pair abort failed: {exc}", board_id=bid).text
        return self._add_notice("Aborted in-progress pairing session.", board_id=bid).text

    def _apply_rf_update(self, bid: str, res: dict[str, Any], notice_text: str) -> str:
        with self._lock:
            st = dict(self.board_statuses.get(bid, {}))
            st.update(res)
            self.board_statuses[bid] = st
            if bid == self.active_board_id:
                self.status = dict(st)
        return self._add_notice(notice_text, board_id=bid).text

    def _cmd_rf(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if not args or args == ["status"]:
            with self._lock:
                st = self.board_statuses.get(bid, {})
            return self._add_notice(
                f"RF: enabled={st.get('rf_enabled')} +{st.get('tx_power_dbm', '?')}dBm mode={st.get('rf_mode')} preset={st.get('preset')}",
                board_id=bid,
            ).text
        if len(args) != 1 or args[0].lower() not in ("on", "off"):
            return self._add_notice("Usage: /rf on|off", board_id=bid).text
        enabled = args[0].lower() == "on"
        try:
            res = _unwrap_result(self.client.rf_enable(bid, enabled))
        except Exception as exc:
            return self._add_notice(f"RF enable failed: {exc}", board_id=bid).text
        res.setdefault("rf_enabled", enabled)
        return self._apply_rf_update(bid, res, f"RF {'enabled' if enabled else 'disabled'}.")

    def _cmd_power(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if not args:
            return self._add_notice("Usage: /power <2..20> [--confirm-power]", board_id=bid).text
        try:
            dbm = int(args[0].lstrip("+"))
        except ValueError:
            return self._add_notice("Usage: /power <2..20> [--confirm-power]", board_id=bid).text
        confirm = "--confirm-power" in args[1:]
        err = validate_tx_power(dbm, confirm_power=confirm)
        if err is not None:
            return self._add_notice(err, board_id=bid).text
        try:
            res = _unwrap_result(self.client.rf_config(bid, tx_power_dbm=dbm, confirm_power=confirm))
        except Exception as exc:
            return self._add_notice(f"TX power update failed: {exc}", board_id=bid).text
        res.setdefault("tx_power_dbm", dbm)
        warn_suffix = f" ({ANTENNA_POWER_WARNING})" if dbm > 2 else ""
        return self._apply_rf_update(bid, res, f"TX power set to +{dbm} dBm.{warn_suffix}")

    def _cmd_mode(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) != 1 or args[0].lower() not in ("fixed", "fhss"):
            return self._add_notice("Usage: /mode fixed|fhss", board_id=bid).text
        mode = args[0].lower()
        try:
            res = _unwrap_result(self.client.rf_config(bid, rf_mode=mode))
        except Exception as exc:
            return self._add_notice(f"RF mode update failed: {exc}", board_id=bid).text
        res.setdefault("rf_mode", mode)
        return self._apply_rf_update(bid, res, f"RF mode set to {mode.upper()}.")

    def _cmd_preset(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) != 1 or args[0].lower() not in ("fast", "balanced", "long"):
            return self._add_notice("Usage: /preset fast|balanced|long", board_id=bid).text
        preset = args[0].lower()
        try:
            res = _unwrap_result(self.client.rf_config(bid, preset=preset))
        except Exception as exc:
            return self._add_notice(f"Preset update failed: {exc}", board_id=bid).text
        res.setdefault("preset", preset)
        return self._apply_rf_update(bid, res, f"LoRa preset set to {preset}.")

    def _cmd_cover(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if not args or args[0].lower() not in ("on", "off"):
            return self._add_notice("Usage: /cover on|off [secs]", board_id=bid).text
        enabled = args[0].lower() == "on"
        secs: int | None = None
        if len(args) >= 2:
            try:
                secs = int(args[1])
                if not (15 <= secs <= 120):
                    raise ValueError
            except ValueError:
                return self._add_notice(
                    "Cover mean seconds must be between 15 and 120.",
                    board_id=bid,
                ).text
        try:
            res = _unwrap_result(
                self.client.rf_config(bid, cover_traffic=enabled, cover_mean_secs=secs)
            )
        except Exception as exc:
            return self._add_notice(f"Cover traffic update failed: {exc}", board_id=bid).text
        res.setdefault("cover_traffic", enabled)
        if secs is not None:
            res.setdefault("cover_mean_secs", secs)
        extra = f" (mean {secs}s)" if secs is not None else ""
        return self._apply_rf_update(bid, res, f"Cover traffic {'enabled' if enabled else 'disabled'}{extra}.")

    def _cmd_relay_locked(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) != 1 or args[0].lower() not in ("on", "off"):
            return self._add_notice("Usage: /relay-locked on|off", board_id=bid).text
        enabled = args[0].lower() == "on"
        try:
            res = _unwrap_result(self.client.rf_config(bid, relay_while_locked=enabled))
        except Exception as exc:
            return self._add_notice(f"relay-locked update failed: {exc}", board_id=bid).text
        res.setdefault("relay_while_locked", enabled)
        return self._apply_rf_update(bid, res, f"Relay while locked {'enabled' if enabled else 'disabled'}.")

    def _cmd_mesh_key(self, args: list[str]) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        if len(args) != 1:
            return self._add_notice("Usage: /mesh-key generate|<64-hex>", board_id=bid).text
        val = args[0].strip()
        try:
            if val.lower() == "generate":
                res = _unwrap_result(self.client.mesh_key(bid, generate=True))
                summary = "Generated new 256-bit mesh RF key on board."
                if isinstance(res.get("key_hex"), str):
                    summary += f" key_hex={res['key_hex']}"
            elif _HEX64_RE.fullmatch(val):
                res = _unwrap_result(self.client.mesh_key(bid, key_hex=val.lower()))
                summary = "Installed 256-bit mesh RF key on board."
            else:
                return self._add_notice("Usage: /mesh-key generate|<64-hex>", board_id=bid).text
        except Exception as exc:
            return self._add_notice(f"Mesh key failed: {exc}", board_id=bid).text
        with self._lock:
            st = dict(self.board_statuses.get(bid, {}))
            st["has_mesh_rf_key"] = True
            self.board_statuses[bid] = st
            if bid == self.active_board_id:
                self.status = dict(st)
        return self._add_notice(summary, board_id=bid).text

    def _cmd_time_sync(self, args: list[str]) -> str:
        if args in (["all"], ["--all"]):
            try:
                res = self._api_call("POST", "/v1/time-sync-all", {})
            except Exception as exc:
                return self._add_notice(f"Time-sync all failed: {exc}").text
            self._refresh_all_board_statuses()
            return self._add_notice(f"Synced UTC time across all unlocked boards: {res}").text
        if args:
            return self._add_notice("Usage: /time-sync [all]").text
        bid = self._require_board()
        if not bid:
            return "No active board"
        try:
            res = _unwrap_result(self.client.time_sync(bid))
        except Exception as exc:
            return self._add_notice(f"Time sync failed: {exc}", board_id=bid).text
        with self._lock:
            st = dict(self.board_statuses.get(bid, {}))
            st.update(res)
            st.setdefault("time_valid", True)
            self.board_statuses[bid] = st
            if bid == self.active_board_id:
                self.status = dict(st)
        return self._add_notice(f"Synced UTC clock on {self.board_display_name(bid)}.", board_id=bid).text

    def _cmd_flash(self, args: list[str]) -> str:
        if args == ["status"]:
            res = self.refresh_flash_status(quiet=False)
            return self._add_notice(f"Flash status: {res}").text

        image = "radio"
        upgrade_boards: list[str] | None = None
        dry_run = False
        i = 0
        while i < len(args):
            tok = args[i]
            if tok in ("radio", "bench"):
                image = tok
            elif tok == "--dry-run":
                dry_run = True
            elif tok == "--upgrade":
                if i + 1 >= len(args):
                    return self._add_notice("Usage: /flash [radio|bench] [--upgrade all|<board>] [--dry-run]").text
                target = args[i + 1]
                if target == "all":
                    upgrade_boards = ["all"]
                else:
                    with self._lock:
                        resolved = self._resolve_board_id_locked(target) or target
                    upgrade_boards = [resolved]
                i += 1
            else:
                return self._add_notice("Usage: /flash [radio|bench] [--upgrade all|<board>] [--dry-run]").text
            i += 1

        body: dict[str, Any] = {
            "image": image,
            "dry_run": dry_run,
        }
        if upgrade_boards is not None:
            body["upgrade_boards"] = upgrade_boards

        try:
            res = self._api_call("POST", "/v1/flash", body, timeout_s=120.0)
        except Exception as exc:
            return self._add_notice(f"Flash failed: {exc}").text
        self.refresh_flash_status(quiet=True)
        return self._add_notice(f"Flash ({image}, dry_run={dry_run}): {res}").text

    def _cmd_update(self, args: list[str]) -> str:
        action = "check"
        repo: str | None = None
        force = False
        i = 0
        while i < len(args):
            tok = args[i]
            if tok in ("check", "apply", "status"):
                action = tok
            elif tok == "--force":
                force = True
            elif tok == "--repo" and i + 1 < len(args):
                repo = args[i + 1]
                i += 1
            else:
                return self._add_notice("Usage: /update [check|apply|status] [--repo OWNER/REPO] [--force]").text
            i += 1

        try:
            if action == "status":
                res = self._raw_request("GET", "/v1/update/status")
                return self._add_notice(
                    f"Version: v{res.get('version')} | Mode: {res.get('install_kind')} | "
                    f"Path: {res.get('executable_path')} | Self-update: {res.get('can_self_update')}"
                ).text
            if action == "apply":
                res = self._raw_request(
                    "POST",
                    "/v1/update/apply",
                    {"repo": repo, "force": force, "restart": False},
                    timeout_s=90.0,
                )
                if res.get("updated"):
                    return self._add_notice(
                        f"OTA installed {res.get('tag')} ({str(res.get('sha256', ''))[:12]}...) to "
                        f"{res.get('installed_path')}. Restart AEGIS-LoRa to use the new version."
                    ).text
                return self._add_notice(
                    f"Already up to date (v{res.get('old_version')}; latest {res.get('tag')})."
                ).text
            path = f"/v1/update/check?repo={repo}" if repo else "/v1/update/check"
            res = self._raw_request("GET", path, timeout_s=20.0)
            if res.get("update_available"):
                return self._add_notice(
                    f"Update available: v{res.get('current_version')} -> {res.get('tag')} "
                    f"({res.get('release_url')}). Run `/update apply` to install."
                ).text
            return self._add_notice(
                f"Up to date: v{res.get('current_version')} (latest {res.get('tag')})."
            ).text
        except Exception as exc:
            return self._add_notice(f"Update failed: {exc}").text

    def _cmd_reboot(self, *, bootsel: bool) -> str:
        bid = self._require_board()
        if not bid:
            return "No active board"
        try:
            if bootsel:
                self.client.bootsel(bid)
            else:
                self.client.reboot(bid)
        except Exception as exc:
            return self._add_notice(f"Reboot failed: {exc}", board_id=bid).text
        self._clear_board_secrets(bid)
        kind = "BOOTSEL" if bootsel else "normal"
        return self._add_notice(f"Rebooted {self.board_display_name(bid)} ({kind}).", board_id=bid).text

    def _ingest_recorded_message(
        self,
        board_id: str,
        item: dict[str, Any],
        *,
        mark_unread: bool,
        emit: bool,
    ) -> None:
        cid_raw = item.get("contact_id")
        if cid_raw is None:
            return
        cid = int(cid_raw)
        direction = str(item.get("direction") or ("rx" if item.get("from_peer") else "tx"))
        if direction not in ("tx", "rx"):
            direction = "rx"
        text = str(item.get("text", ""))
        ts_ms = int(item.get("ts_ms") or time.time() * 1000)
        status = str(item.get("status") or ("Authenticated" if direction == "rx" else "Delivered"))
        msg_id = str(item["msg_id"]) if item.get("msg_id") is not None else None
        peer_label = str(item.get("peer_label") or self.contact_display_name(cid))

        with self._lock:
            bucket = self.transcript.setdefault((board_id, cid), [])
            for existing in reversed(bucket[-20:]):
                if msg_id and existing.msg_id == msg_id:
                    if status:
                        existing.status = status
                    self._notify()
                    return
                if (
                    existing.direction == direction
                    and existing.text == text
                    and abs(existing.ts_ms - ts_ms) <= 5000
                ):
                    if msg_id:
                        existing.msg_id = msg_id
                    if status:
                        existing.status = status
                    self._notify()
                    return
            entry = ChatEntry(
                ts_ms=ts_ms,
                direction=direction,
                text=text,
                order=self._next_order(),
                board_id=board_id,
                contact_id=cid,
                peer_label=peer_label,
                status=status,
                msg_id=msg_id,
            )
            bucket.append(entry)
            if mark_unread and direction == "rx":
                if (board_id, cid) != (self.active_board_id, self.active_contact_id):
                    self.unread[(board_id, cid)] = self.unread.get((board_id, cid), 0) + 1
        if emit and self._on_output is not None:
            self._on_output(entry)
        self._notify()

    def handle_sse_event(self, ev: dict[str, Any]) -> None:
        """Apply an incoming daemon SSE event to controller state."""
        if not isinstance(ev, dict):
            return
        seq = ev.get("seq")
        if isinstance(seq, int) and seq > self._last_sse_seq:
            self._last_sse_seq = seq

        ev_type = str(ev.get("type") or ev.get("event") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else ev
        board_id = ev.get("board_id") or data.get("board_id")
        board_id = str(board_id) if board_id is not None else None
        ts_ms = int(ev.get("ts_ms") or data.get("ts_ms") or time.time() * 1000)

        if ev_type == "received" and board_id:
            cid = int(data.get("contact_id", 0))
            text = str(data.get("text", ""))
            msg_id = str(data["msg_id"]) if data.get("msg_id") is not None else None
            peer_label = self.contact_display_name(cid) if board_id == self.active_board_id else f"#{cid}"
            self._ingest_recorded_message(
                board_id,
                {
                    "contact_id": cid,
                    "direction": "rx",
                    "text": text,
                    "ts_ms": ts_ms,
                    "status": "Authenticated",
                    "msg_id": msg_id,
                    "peer_label": peer_label,
                },
                mark_unread=True,
                emit=True,
            )
            return

        if ev_type == "message_recorded" and board_id:
            item = dict(data)
            item.setdefault("ts_ms", ts_ms)
            self._ingest_recorded_message(board_id, item, mark_unread=True, emit=True)
            return

        if ev_type == "tx_result" and board_id:
            cid = data.get("contact_id")
            status = str(data.get("status") or data.get("error") or "Acknowledged")
            msg_id = str(data["msg_id"]) if data.get("msg_id") is not None else None
            updated = False
            with self._lock:
                if cid is not None:
                    bucket = self.transcript.get((board_id, int(cid)), [])
                    for entry in reversed(bucket):
                        if msg_id and entry.msg_id == msg_id:
                            entry.status = status
                            updated = True
                            break
                        if entry.direction == "tx" and entry.status in ("Sending...", "Pending"):
                            entry.status = status
                            updated = True
                            break
            if not updated:
                self._add_notice(f"TX result (peer #{cid}): {status}", board_id=board_id, ts_ms=ts_ms)
            else:
                self._notify()
            return

        if ev_type == "vault_locked" and board_id:
            self._clear_board_secrets(board_id)
            self._add_notice(
                f"Vault locked on {self.board_display_name(board_id)}; cleared RAM contacts & transcript.",
                board_id=board_id,
                ts_ms=ts_ms,
            )
            return

        if ev_type == "boards_changed":
            boards = data.get("boards")
            port_errors = data.get("port_errors")
            old_ids = [str(b.get("board_id", "")) for b in self.boards]
            if isinstance(boards, list):
                with self._lock:
                    self.boards = list(boards)
                    if isinstance(port_errors, list):
                        self.port_errors = list(port_errors)
                    ids = [str(b.get("board_id", "")) for b in self.boards]
                    if self.active_board_id not in ids:
                        self.active_board_id = ids[0] if ids else None
                        self.active_contact_id = None
                        self.status = dict(self.board_statuses.get(self.active_board_id or "", {}))
            else:
                self.refresh_boards(select_if_needed=True)
                ids = [str(b.get("board_id", "")) for b in self.boards]

            if set(ids) != set(old_ids):
                def _bg_refresh() -> None:
                    self._refresh_all_board_statuses()
                    if self.active_board_id:
                        self.refresh_active_board_data()

                threading.Thread(target=_bg_refresh, name="aegis-board-sync", daemon=True).start()

            self._add_notice(f"Boards updated ({len(self.boards)} connected).", board_id=None, ts_ms=ts_ms)
            return

        if ev_type == "bootsel_changed":
            devs = data.get("devices", data.get("bootsel_devices", data.get("bootsel")))
            if isinstance(devs, list):
                with self._lock:
                    self.bootsel_devices = list(devs)
                summary = f"USB BOOTSEL devices: {len(devs)}"
            elif isinstance(data.get("count"), int):
                count = int(data["count"])
                with self._lock:
                    self.bootsel_devices = [{"count": count}] if count > 0 else []
                summary = f"USB BOOTSEL devices: {count}"
            else:
                summary = f"USB BOOTSEL update: {data}"
            self._add_notice(summary, board_id=None, ts_ms=ts_ms)
            return

        if ev_type == "flash_progress":
            msg = data.get("message") or data.get("detail") or data.get("stage") or str(data)
            pct = data.get("progress")
            prefix = f"[{pct}%] " if pct is not None else ""
            self._add_notice(f"Flash: {prefix}{msg}", board_id=board_id, ts_ms=ts_ms)
            return

        if ev_type == "alias_updated" and board_id:
            cid = data.get("contact_id")
            alias = str(data.get("alias") or "")
            if cid is not None:
                with self._lock:
                    if board_id == self.active_board_id:
                        for c in self.contacts:
                            if int(c.get("contact_id", -1)) == int(cid):
                                c["alias"] = alias
                self._add_notice(f"Alias updated: #{cid} -> {alias!r}", board_id=board_id, ts_ms=ts_ms)
            return

        if ev_type == "board_renamed" and board_id:
            new_lbl = str(data.get("label") or "")
            with self._lock:
                for b in self.boards:
                    if b.get("board_id") == board_id:
                        b["label"] = new_lbl
                st = dict(self.board_statuses.get(board_id, {}))
                if st or new_lbl:
                    st["label"] = new_lbl
                    if "firmware_label" in data:
                        st["firmware_label"] = data["firmware_label"]
                    self.board_statuses[board_id] = st
                if board_id == self.active_board_id:
                    self.status = dict(st)
            self._add_notice(f"Board {board_id} renamed to {new_lbl!r}", board_id=board_id, ts_ms=ts_ms)
            return

        if ev_type == "update_progress":
            stage = str(data.get("stage") or "update")
            detail = str(data.get("detail") or "")
            self._add_notice(f"Update [{stage}]: {detail}", board_id=None, ts_ms=ts_ms)
            return


def iter_sse_events(
    client: Any,
    *,
    since: int = 0,
    stop_event: threading.Event | None = None,
    read_timeout_s: float = 15.0,
) -> Iterator[dict[str, Any]]:
    """Stream parsed JSON events from daemon ``GET /v1/stream``."""
    if hasattr(client, "stream_events") and callable(client.stream_events):
        for ev in client.stream_events(since=since):
            if stop_event is not None and stop_event.is_set():
                return
            if isinstance(ev, dict):
                yield ev
        return

    if not hasattr(client, "_open_conn"):
        return

    conn = client._open_conn(timeout_s=read_timeout_s)
    base_prefix = getattr(client, "_base_prefix", "")
    token = getattr(client, "_token", None)
    path = f"{base_prefix}/v1/stream?since={int(since)}"
    headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        if resp.status == 404:
            return
        if resp.status >= 400:
            raise AegisApiError(resp.status, f"SSE_HTTP_{resp.status}", resp.reason or "")

        data_lines: list[str] = []
        while stop_event is None or not stop_event.is_set():
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == "":
                if data_lines:
                    payload = "\n".join(data_lines)
                    data_lines.clear()
                    try:
                        parsed = json.loads(payload)
                        if isinstance(parsed, dict):
                            yield parsed
                    except json.JSONDecodeError:
                        continue
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _start_sse_thread(
    controller: ChatCliController,
    client: Any,
    stop_event: threading.Event,
) -> threading.Thread:
    def _runner() -> None:
        while not stop_event.is_set() and controller.running:
            since = controller._last_sse_seq
            try:
                got_any = False
                for ev in iter_sse_events(client, since=since, stop_event=stop_event):
                    got_any = True
                    controller.handle_sse_event(ev)
                    if stop_event.is_set() or not controller.running:
                        return
                if not got_any and not hasattr(client, "stream_events"):
                    # Older daemon without /v1/stream: idle briefly
                    stop_event.wait(0.5)
            except Exception:
                stop_event.wait(0.5)

    thr = threading.Thread(target=_runner, name="aegis-sse-listener", daemon=True)
    thr.start()
    return thr


def _format_entry_lines(entry: ChatEntry, width: int) -> list[str]:
    ts = _fmt_hhmmss(entry.ts_ms)
    if entry.direction == "sys":
        raw_lines = entry.text.splitlines() or [""]
        first = f"[{ts}] * {raw_lines[0]}"
        out = [first] + [f"           {ln}" for ln in raw_lines[1:]]
    elif entry.direction == "tx":
        peer = entry.peer_label or f"#{entry.contact_id}"
        st = f" [{entry.status}]" if entry.status else ""
        out = [f"[{ts}] me -> {peer}{st}: {entry.text}"]
    else:
        peer = entry.peer_label or f"#{entry.contact_id}"
        out = [f"[{ts}] {peer} -> me: {entry.text}"]

    wrapped: list[str] = []
    max_w = max(12, width)
    for ln in out:
        if len(ln) <= max_w:
            wrapped.append(ln)
        else:
            pos = 0
            while pos < len(ln):
                wrapped.append(ln[pos : pos + max_w])
                pos += max_w
    return wrapped


def _safe_addnstr(stdscr: Any, y: int, x: int, text: str, n: int, attr: int = 0) -> None:
    if n <= 0 or y < 0 or x < 0:
        return
    try:
        stdscr.addnstr(y, x, text, n, attr)
    except Exception:
        pass


def _draw_box(
    stdscr: Any,
    y: int,
    x: int,
    h: int,
    w: int,
    title: str,
    *,
    border_attr: int = 0,
    title_attr: int = 0,
) -> None:
    if h < 3 or w < 4:
        return
    inner_w = w - 2
    if title:
        clean_title = f" {title} "[: max(1, inner_w)]
        fill = max(0, inner_w - len(clean_title))
        top_line = "┌" + clean_title + ("─" * fill) + "┐"
    else:
        top_line = "┌" + ("─" * inner_w) + "┐"
    _safe_addnstr(stdscr, y, x, top_line, w, border_attr)
    if title and len(clean_title) <= inner_w:
        _safe_addnstr(stdscr, y, x + 1, clean_title, len(clean_title), title_attr)

    for row in range(y + 1, y + h - 1):
        _safe_addnstr(stdscr, row, x, "│", 1, border_attr)
        _safe_addnstr(stdscr, row, x + w - 1, "│", 1, border_attr)

    bottom_line = "└" + ("─" * inner_w) + "┘"
    _safe_addnstr(stdscr, y + h - 1, x, bottom_line, w, border_attr)


def _format_contact_entry_lines(entry: ChatEntry, width: int) -> list[tuple[str, str]]:
    ts = _fmt_hhmmss(entry.ts_ms)
    if entry.direction == "sys":
        raw_lines = entry.text.splitlines() or [""]
        out = [(f"[{ts}] * {raw_lines[0]}", "sys")] + [(f"           {ln}", "sys") for ln in raw_lines[1:]]
    elif entry.direction == "tx":
        peer = entry.peer_label or f"#{entry.contact_id}"
        st_l = (entry.status or "").lower()
        glyph = "✓" if ("ack" in st_l or "deliv" in st_l) else ("✗" if "fail" in st_l else "…")
        kind = "tx_ack" if glyph == "✓" else ("tx_fail" if glyph == "✗" else "tx_pend")
        out = [(f"[{ts}] me -> {peer} [{glyph} {entry.status}]: {entry.text}", kind)]
    else:
        peer = entry.peer_label or f"#{entry.contact_id}"
        out = [(f"[{ts}] {peer} -> me: {entry.text}", "rx")]

    wrapped: list[tuple[str, str]] = []
    max_w = max(12, width)
    for ln, kind in out:
        if len(ln) <= max_w:
            wrapped.append((ln, kind))
        else:
            pos = 0
            while pos < len(ln):
                wrapped.append((ln[pos : pos + max_w], kind))
                pos += max_w
    return wrapped


def _curses_chat_main(stdscr: Any, controller: ChatCliController, client: Any) -> None:
    if curses is None:  # pragma: no cover
        raise RuntimeError("curses module is not available on this platform")

    curses.curs_set(1)
    curses.noecho()
    stdscr.keypad(True)
    stdscr.timeout(100)

    has_colors = False
    if curses.has_colors():
        try:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_CYAN, -1)
            curses.init_pair(2, curses.COLOR_GREEN, -1)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            curses.init_pair(4, curses.COLOR_RED, -1)
            has_colors = True
        except curses.error:
            has_colors = False

    dirty = threading.Event()
    dirty.set()
    orig_on_change = controller._on_change

    def _mark_dirty() -> None:
        dirty.set()
        if orig_on_change is not None:
            orig_on_change()

    controller._on_change = _mark_dirty

    stop_event = threading.Event()
    sse_thread = _start_sse_thread(controller, client, stop_event)

    input_buf: list[str] = []
    pin_buf: list[str] = []
    scroll_offset = 0
    focus_pane = "input"  # "peers" | "chat" | "boards" | "input"
    peer_cursor = 0
    board_cursor = 0
    single_pane = False
    show_help_modal = False

    key_left = getattr(curses, "KEY_LEFT", 260)
    key_right = getattr(curses, "KEY_RIGHT", 261)
    key_f2 = getattr(curses, "KEY_F2", 266)

    try:
        while controller.running:
            dirty.clear()
            max_y, max_x = stdscr.getmaxyx()
            stdscr.erase()

            active_box_attr = (curses.color_pair(2) | curses.A_BOLD) if has_colors else curses.A_BOLD
            idle_box_attr = curses.A_DIM
            mint_attr = (curses.color_pair(2) | curses.A_BOLD) if has_colors else curses.A_BOLD
            cyan_attr = curses.color_pair(1) if has_colors else curses.A_NORMAL
            amber_attr = curses.color_pair(3) if has_colors else curses.A_NORMAL
            red_attr = curses.color_pair(4) if has_colors else curses.A_NORMAL

            with controller._lock:
                boards = list(controller.boards)
                active_bid = controller.active_board_id
                board_statuses = {k: dict(v) for k, v in controller.board_statuses.items()}
                contacts = list(controller.contacts)
                active_cid = controller.active_contact_id
                unread = dict(controller.unread)
                bootsel = list(controller.bootsel_devices)
                pin_mode = controller.pin_prompt_mode
                pin_label = controller.pin_prompt_label
                active_st = dict(controller.status)
            entries = controller.visible_entries()

            if contacts:
                peer_cursor = max(0, min(peer_cursor, len(contacts) - 1))
            else:
                peer_cursor = 0
            if boards:
                board_cursor = max(0, min(board_cursor, len(boards) - 1))
            else:
                board_cursor = 0

            node_name = controller.board_display_name(active_bid)
            lock_txt = "UNLOCKED" if active_st.get("unlocked") else "LOCKED"
            peer_txt = controller.contact_display_name(active_cid)
            rf_txt = "RF:ON" if active_st.get("rf_enabled") else "EMCON"
            pwr_txt = f"+{active_st.get('tx_power_dbm', 2)}dBm"
            mode_txt = str(active_st.get("rf_mode", "fixed")).upper()
            dio_txt = "DIO0:OK" if active_st.get("radio_dio0_ok", True) else "!DIO0"
            pane_tag = "1P" if single_pane else ("3P" if max_x >= 96 else ("2P" if max_x >= 72 else "1P"))
            header = (
                f" AEGIS {pane_tag} | {node_name} [{lock_txt}] | {peer_txt} | "
                f"{rf_txt} {pwr_txt} {mode_txt} {dio_txt} | ^K:Cmds ^S:Pane "
            )
            if max_y >= 1:
                hdr_attr = curses.A_REVERSE | (curses.color_pair(2) if has_colors else 0)
                _safe_addnstr(stdscr, 0, 0, header.ljust(max(1, max_x - 1)), max(1, max_x - 1), hdr_attr)

            use_single = single_pane or max_x < 72 or max_y < 10
            use_three = (not use_single) and max_x >= 96

            input_h = 3 if max_y >= 10 else 1
            body_top = 1
            body_h = max(3, max_y - body_top - input_h)

            if use_three:
                left_w = 24
                right_w = 28
                chat_x = left_w
                chat_w = max(20, max_x - left_w - right_w)
                right_x = chat_x + chat_w
            elif not use_single:
                left_w = 28
                right_w = 0
                chat_x = left_w
                chat_w = max(20, max_x - left_w)
                right_x = 0
            else:
                left_w = 0
                right_w = 0
                chat_x = 0
                chat_w = max(12, max_x)
                right_x = 0

            # Left Pane: PEERS (+ BOARDS when 2-pane)
            if left_w > 0 and max_y > 5:
                left_title = "PEERS" if use_three else "PEERS & BOARDS"
                _draw_box(
                    stdscr,
                    body_top,
                    0,
                    body_h,
                    left_w,
                    left_title,
                    border_attr=active_box_attr if focus_pane == "peers" else idle_box_attr,
                    title_attr=active_box_attr if focus_pane == "peers" else curses.A_BOLD,
                )
                ly = body_top + 1
                max_ly = body_top + body_h - 1
                inner_lw = max(4, left_w - 2)

                if not contacts and ly < max_ly:
                    _safe_addnstr(stdscr, ly, 1, " (no peers)", inner_lw, curses.A_DIM)
                    ly += 1
                for idx, c in enumerate(contacts):
                    if ly >= max_ly:
                        break
                    cid = int(c.get("contact_id", 0))
                    alias = str(c.get("alias") or "").strip()
                    fp = str(c.get("pubkey_fp") or "")[:6]
                    name = alias or fp or f"peer-{cid}"
                    ucnt = unread.get((active_bid or "", cid), 0)
                    ubadge = f"[{ucnt}]" if ucnt > 0 else ""
                    blk = "!" if c.get("blocked") else ""
                    mark = ">" if (cid == active_cid or (focus_pane == "peers" and idx == peer_cursor)) else " "
                    line = f"{mark}{blk}#{cid} {name} {ubadge}".rstrip()
                    is_sel = cid == active_cid
                    is_cur = focus_pane == "peers" and idx == peer_cursor
                    row_attr = (
                        (curses.A_REVERSE | mint_attr)
                        if is_cur
                        else (mint_attr if is_sel else curses.A_NORMAL)
                    )
                    _safe_addnstr(stdscr, ly, 1, line, inner_lw, row_attr)
                    ly += 1

                if not use_three:
                    if ly < max_ly:
                        _safe_addnstr(stdscr, ly, 1, "─ BOARDS ─", inner_lw, curses.A_BOLD)
                        ly += 1
                    for idx, b in enumerate(boards):
                        if ly >= max_ly:
                            break
                        bid = str(b.get("board_id", ""))
                        st = board_statuses.get(bid, {})
                        lbl = str(st.get("label") or b.get("label") or bid)[:10]
                        lck = "U" if st.get("unlocked") else "L"
                        rfs = "RF" if st.get("rf_enabled") else "--"
                        mark = ">" if bid == active_bid else " "
                        _safe_addnstr(
                            stdscr,
                            ly,
                            1,
                            f"{mark}{idx}:{lbl} {lck}/{rfs}",
                            inner_lw,
                            mint_attr if bid == active_bid else curses.A_NORMAL,
                        )
                        ly += 1
                    if bootsel and ly < max_ly:
                        _safe_addnstr(stdscr, ly, 1, f"USB BOOTSEL: {len(bootsel)}", inner_lw, amber_attr)

            # Right Pane (3-pane mode): BOARDS, TELEMETRY, USB BOOTSEL
            if right_w > 0 and max_y > 5:
                _draw_box(
                    stdscr,
                    body_top,
                    right_x,
                    body_h,
                    right_w,
                    "BOARDS & RADIO",
                    border_attr=active_box_attr if focus_pane == "boards" else idle_box_attr,
                    title_attr=active_box_attr if focus_pane == "boards" else curses.A_BOLD,
                )
                ry = body_top + 1
                max_ry = body_top + body_h - 1
                inner_rw = max(4, right_w - 2)

                for idx, b in enumerate(boards):
                    if ry >= max_ry:
                        break
                    bid = str(b.get("board_id", ""))
                    st = board_statuses.get(bid, {})
                    lbl = str(st.get("label") or b.get("label") or bid)[:9]
                    lck = "U" if st.get("unlocked") else "L"
                    rfs = "RF" if st.get("rf_enabled") else "OFF"
                    mod = "FH" if st.get("rf_mode") == "fhss" else "FX"
                    mark = ">" if (bid == active_bid or (focus_pane == "boards" and idx == board_cursor)) else " "
                    row = f"{mark}{idx}:{lbl} {lck}/{rfs}/{mod}"
                    is_cur = focus_pane == "boards" and idx == board_cursor
                    rattr = (
                        (curses.A_REVERSE | mint_attr)
                        if is_cur
                        else (mint_attr if bid == active_bid else curses.A_NORMAL)
                    )
                    _safe_addnstr(stdscr, ry, right_x + 1, row, inner_rw, rattr)
                    ry += 1

                if active_st and ry + 1 < max_ry:
                    _safe_addnstr(stdscr, ry, right_x + 1, "─ TELEMETRY ─", inner_rw, curses.A_BOLD)
                    ry += 1
                    ctrs = active_st.get("counters") if isinstance(active_st.get("counters"), dict) else {}
                    tel_rows = [
                        f"Stage: {active_st.get('radio_stage', 'idle')}",
                        f"TX:{ctrs.get('tx_ok', 0)}/{ctrs.get('tx_attempts', 0)} RX:{ctrs.get('rx_ok', 0)}",
                        f"Fwd:{ctrs.get('forwards', 0)} CRC:{ctrs.get('rx_crc_bad', 0)}",
                        f"Key:{'YES' if active_st.get('has_mesh_rf_key') else 'NO'} UTC:{'OK' if active_st.get('time_valid') else 'NO'}",
                    ]
                    for tr in tel_rows:
                        if ry >= max_ry:
                            break
                        _safe_addnstr(stdscr, ry, right_x + 1, f" {tr}", inner_rw, cyan_attr)
                        ry += 1

                if bootsel and ry < max_ry:
                    _safe_addnstr(stdscr, ry, right_x + 1, "─ USB BOOTSEL ─", inner_rw, curses.A_BOLD)
                    ry += 1
                    if ry < max_ry:
                        _safe_addnstr(
                            stdscr,
                            ry,
                            right_x + 1,
                            f" {len(bootsel)} RP2350 ready (/flash)",
                            inner_rw,
                            amber_attr,
                        )

            # Center Pane: CHAT Transcript
            chat_title = f"CHAT · {peer_txt}"
            if body_h >= 3:
                _draw_box(
                    stdscr,
                    body_top,
                    chat_x,
                    body_h,
                    chat_w,
                    chat_title,
                    border_attr=active_box_attr if focus_pane == "chat" else idle_box_attr,
                    title_attr=active_box_attr if focus_pane == "chat" else curses.A_BOLD,
                )
                tx_top = body_top + 1
                tx_bottom = body_top + body_h - 1
                tx_x = chat_x + 1
                tx_w = max(8, chat_w - 2)
            else:
                tx_top = body_top
                tx_bottom = body_top + body_h
                tx_x = chat_x
                tx_w = chat_w
            tx_height = max(0, tx_bottom - tx_top)

            rendered: list[tuple[str, str]] = []
            for ent in entries:
                for ln, kind in _format_contact_entry_lines(ent, tx_w - 1):
                    rendered.append((kind, ln))

            max_scroll = max(0, len(rendered) - tx_height)
            if scroll_offset > max_scroll:
                scroll_offset = max_scroll
            end_idx = len(rendered) - scroll_offset
            start_idx = max(0, end_idx - tx_height)
            visible_lines = rendered[start_idx:end_idx]

            for row_i, (kind, ln) in enumerate(visible_lines):
                if tx_top + row_i >= tx_bottom:
                    break
                if kind in ("rx", "tx_ack"):
                    lattr = mint_attr if kind == "rx" else (curses.color_pair(2) if has_colors else curses.A_NORMAL)
                elif kind == "tx_fail":
                    lattr = red_attr
                elif kind in ("sys", "tx_pend"):
                    lattr = amber_attr if kind == "tx_pend" else cyan_attr
                else:
                    lattr = curses.A_NORMAL
                _safe_addnstr(stdscr, tx_top + row_i, tx_x, ln, tx_w, lattr)

            # Composer Box (bottom)
            if pin_mode is not None:
                prompt_str = f"{pin_label}{'*' * len(pin_buf)}"
            else:
                prompt_str = f"> {''.join(input_buf)}"

            if input_h >= 3 and max_y >= 10:
                imp_y = max_y - 3
                hint = "COMPOSER · Enter=Send  Tab=Next  F2/Arrows=Panes  /help"
                _draw_box(
                    stdscr,
                    imp_y,
                    0,
                    3,
                    max(4, max_x - 1),
                    hint,
                    border_attr=active_box_attr if (focus_pane == "input" or pin_mode is not None) else idle_box_attr,
                    title_attr=active_box_attr if focus_pane == "input" else curses.A_DIM,
                )
                in_w = max(8, max_x - 4)
                visible_prompt = prompt_str[-in_w:] if len(prompt_str) >= in_w else prompt_str
                _safe_addnstr(stdscr, imp_y + 1, 2, visible_prompt, in_w)
                try:
                    stdscr.move(imp_y + 1, min(max_x - 3, 2 + len(visible_prompt)))
                except Exception:
                    pass
            elif max_y >= 1:
                in_w = max(8, max_x - 2)
                visible_prompt = prompt_str[-in_w:] if len(prompt_str) >= in_w else prompt_str
                _safe_addnstr(stdscr, max_y - 1, 0, visible_prompt, in_w)
                try:
                    stdscr.move(max_y - 1, min(max_x - 1, len(visible_prompt)))
                except Exception:
                    pass

            # Ctrl+K Command Palette Modal
            if show_help_modal and max_y >= 14 and max_x >= 44:
                mh = min(max_y - 4, len(controller.HELP_LINES) + 3)
                mw = min(max_x - 6, 78)
                my = max(1, (max_y - mh) // 2)
                mx = max(2, (max_x - mw) // 2)
                for row in range(my, my + mh):
                    _safe_addnstr(stdscr, row, mx, " " * mw, mw, curses.A_NORMAL)
                _draw_box(
                    stdscr,
                    my,
                    mx,
                    mh,
                    mw,
                    "AEGIS Commands & TUI Keys (Esc / ^K to close)",
                    border_attr=active_box_attr,
                    title_attr=active_box_attr,
                )
                for i, hline in enumerate(controller.HELP_LINES[: max(0, mh - 2)]):
                    _safe_addnstr(stdscr, my + 1 + i, mx + 2, hline, mw - 4, cyan_attr if i == 0 else curses.A_NORMAL)

            stdscr.refresh()
            ch = stdscr.getch()
            if ch == -1:
                continue

            if pin_mode is not None:
                if ch in (10, 13, curses.KEY_ENTER):
                    pin_str = "".join(pin_buf)
                    pin_buf.clear()
                    controller.submit_pin(pin_str)
                elif ch == 27:
                    pin_buf.clear()
                    controller.cancel_pin_prompt()
                elif ch == 3:
                    pin_buf.clear()
                    controller.cancel_pin_prompt()
                    controller.running = False
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    if pin_buf:
                        pin_buf.pop()
                elif 32 <= ch <= 126:
                    pin_buf.append(chr(ch))
                continue

            if show_help_modal:
                if ch in (27, 11, 10, 13, curses.KEY_ENTER):
                    show_help_modal = False
                elif ch == 3:
                    controller.running = False
                continue

            if ch == 11:  # Ctrl+K
                show_help_modal = True
                continue
            if ch == 19:  # Ctrl+S single-pane toggle
                single_pane = not single_pane
                continue
            if ch == key_f2:
                order = ["input", "peers", "chat", "boards"] if use_three else ["input", "peers", "chat"]
                focus_pane = order[(order.index(focus_pane) + 1) % len(order)] if focus_pane in order else "input"
                continue
            if not input_buf and ch in (key_left, key_right):
                order = ["peers", "chat", "boards", "input"] if use_three else ["peers", "chat", "input"]
                step = -1 if ch == key_left else 1
                idx = order.index(focus_pane) if focus_pane in order else 0
                focus_pane = order[(idx + step) % len(order)]
                continue

            if ch == 9:  # Tab cycles active contact/board (parity with tests & contact muscle memory)
                controller.cycle_active()
                scroll_offset = 0
                continue

            if focus_pane == "peers":
                if ch == curses.KEY_UP and contacts:
                    peer_cursor = (peer_cursor - 1) % len(contacts)
                    continue
                if ch == curses.KEY_DOWN and contacts:
                    peer_cursor = (peer_cursor + 1) % len(contacts)
                    continue
                if ch in (10, 13, curses.KEY_ENTER) and contacts:
                    cid = int(contacts[peer_cursor].get("contact_id", 0))
                    controller.execute_line(f"/to {cid}")
                    focus_pane = "input"
                    scroll_offset = 0
                    continue
                if ch == 27:
                    focus_pane = "input"
                    continue

            if focus_pane == "boards":
                if ch == curses.KEY_UP and boards:
                    board_cursor = (board_cursor - 1) % len(boards)
                    continue
                if ch == curses.KEY_DOWN and boards:
                    board_cursor = (board_cursor + 1) % len(boards)
                    continue
                if ch in (10, 13, curses.KEY_ENTER) and boards:
                    controller.execute_line(f"/board {board_cursor}")
                    focus_pane = "input"
                    scroll_offset = 0
                    continue
                if ch == 27:
                    focus_pane = "input"
                    continue

            if ch in (10, 13, curses.KEY_ENTER):
                line = "".join(input_buf)
                input_buf.clear()
                scroll_offset = 0
                focus_pane = "input"
                controller.execute_line_async(line)
            elif ch == curses.KEY_PPAGE:
                scroll_offset = min(max_scroll, scroll_offset + max(1, tx_height - 1))
            elif ch == curses.KEY_NPAGE:
                scroll_offset = max(0, scroll_offset - max(1, tx_height - 1))
            elif ch == curses.KEY_UP:
                scroll_offset = min(max_scroll, scroll_offset + 1)
            elif ch == curses.KEY_DOWN:
                scroll_offset = max(0, scroll_offset - 1)
            elif ch == 3:  # Ctrl+C
                controller.running = False
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                focus_pane = "input"
                if input_buf:
                    input_buf.pop()
            elif 32 <= ch <= 126:
                focus_pane = "input"
                input_buf.append(chr(ch))
    except KeyboardInterrupt:
        controller.running = False
    finally:
        stop_event.set()
        controller._on_change = orig_on_change
        sse_thread.join(timeout=1.0)


def run_chat_tui(controller: ChatCliController, client: Any) -> None:
    """Launch the split-pane curses terminal chat TUI."""
    if curses is None:  # pragma: no cover
        raise RuntimeError("curses is unavailable; pass --plain")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(_curses_chat_main, controller, client)
    finally:
        try:
            if not curses.isendwin():
                curses.endwin()
        except Exception:
            pass


def run_chat_plain(
    controller: ChatCliController,
    client: Any,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    getpass_fn: Callable[[str], str] | None = None,
    start_sse: bool = True,
) -> None:
    """Run line-oriented `--plain` chat fallback for non-TTY or piped sessions."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    out_lock = threading.Lock()
    stop_event = threading.Event()

    def _emit_entry(entry: ChatEntry) -> None:
        ts = _fmt_hhmmss(entry.ts_ms)
        if entry.direction == "sys":
            text = f"[{ts}] * {entry.text}"
        elif entry.direction == "tx":
            peer = entry.peer_label or f"#{entry.contact_id}"
            st = f" [{entry.status}]" if entry.status else ""
            text = f"[{ts}] me -> {peer}{st}: {entry.text}"
        else:
            peer = entry.peer_label or f"#{entry.contact_id}"
            text = f"[{ts}] {peer} -> me: {entry.text}"
        with out_lock:
            out_stream.write(text + "\n")
            out_stream.flush()

    orig_on_output = controller._on_output
    controller._on_output = _emit_entry

    sse_thread: threading.Thread | None = None
    if start_sse:
        sse_thread = _start_sse_thread(controller, client, stop_event)

    def _read_hidden_pin(prompt: str) -> str:
        if getpass_fn is not None:
            return getpass_fn(prompt)
        if in_stream is sys.stdin or getpass.getpass is not _ORIG_GETPASS:
            return getpass.getpass(prompt)
        with out_lock:
            out_stream.write(prompt)
            out_stream.flush()
        raw = in_stream.readline()
        if raw == "":
            return ""
        return raw.rstrip("\r\n")

    try:
        with out_lock:
            out_stream.write(
                f"AEGIS-LoRa Chat (--plain) | Board: {controller.board_display_name()} | Type /help for commands\n"
            )
            out_stream.flush()

        while controller.running:
            raw_line = in_stream.readline()
            if raw_line == "":
                break
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            controller.execute_line(line)
            while controller.running and controller.pin_prompt_mode is not None:
                try:
                    pin = _read_hidden_pin(controller.pin_prompt_label)
                except (EOFError, KeyboardInterrupt):
                    controller.cancel_pin_prompt()
                    break
                controller.submit_pin(pin)
    except KeyboardInterrupt:
        controller.running = False
    finally:
        stop_event.set()
        controller._on_output = orig_on_output
        if sse_thread is not None:
            sse_thread.join(timeout=1.0)


def build_chat_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aegis chat",
        description="AEGIS-LoRa API-backed terminal chat room & split-pane TUI",
    )
    parser.add_argument("--socket", default=str(DEFAULT_SOCKET_PATH), help="Unix socket path")
    parser.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Bearer token path")
    parser.add_argument("--tcp", default=None, help="Loopback TCP HOST:PORT if starting daemon")
    parser.add_argument("--url", default=None, help="Explicit API base URL (e.g. http://127.0.0.1:8765)")
    parser.add_argument("--board", default=None, help="Initial board reference (id, index, or label)")
    parser.add_argument("--plain", action="store_true", help="Use line-mode plain chat instead of curses TUI")
    parser.add_argument("--no-auto-start", action="store_true", help="Do not auto-spawn `aegis serve`")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_chat_parser()
    args = parser.parse_args(argv)
    if not args.no_auto_start and args.url is None:
        ensure_daemon_running(
            socket_path=args.socket,
            token_file=args.token_file,
            tcp_bind=args.tcp,
        )

    if args.url:
        client = AegisApiClient(socket_path=None, base_url=args.url, token_file=args.token_file)
    else:
        client = AegisApiClient(socket_path=args.socket, token_file=args.token_file)

    controller = ChatCliController(client, initial_board=args.board)
    controller.bootstrap()

    use_plain = bool(args.plain or not sys.stdin.isatty() or not sys.stdout.isatty())
    if use_plain:
        run_chat_plain(controller, client)
    else:
        run_chat_tui(controller, client)
    return 0


__all__ = [
    "ChatCliController",
    "ChatEntry",
    "build_chat_parser",
    "ensure_daemon_running",
    "iter_sse_events",
    "main",
    "run_chat_plain",
    "run_chat_tui",
]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
