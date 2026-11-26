"""Curses station console for multi-board AEGIS-LoRa monitoring and messaging."""

from __future__ import annotations

import curses
from dataclasses import dataclass, field
import getpass
import shlex
from typing import Any, Callable, Sequence

from .serial_link import SerialLink, SerialLinkError
from .vault_history import EphemeralHistory

ANTENNA_POWER_WARNING = (
    "WARNING: Verify 915 MHz antenna is soldered/attached before transmitting above +2 dBm"
)

MIN_TX_POWER_DBM = 2
MAX_TX_POWER_DBM = 20


def validate_tx_power(dbm: int, *, confirm_power: bool) -> str | None:
    """Validate TX power range and mandatory antenna confirmation above +2 dBm.

    Returns ``None`` if allowed, or an error/warning message if blocked.
    """
    if dbm < MIN_TX_POWER_DBM or dbm > MAX_TX_POWER_DBM:
        return f"TX power must be between +{MIN_TX_POWER_DBM} and +{MAX_TX_POWER_DBM} dBm"
    if dbm > 2 and not confirm_power:
        return f"{ANTENNA_POWER_WARNING}. Re-run with --confirm-power to apply +{dbm} dBm."
    return None


def prompt_hidden_pin(prompt: str = "PIN: ") -> str:
    """Prompt for a board PIN without echoing characters to the terminal."""
    return getpass.getpass(prompt)


@dataclass
class BoardState:
    """Live state snapshot for one connected RP2350 node."""

    label: str
    port: str
    link: SerialLink
    locked: bool = True
    rf_enabled: bool = False
    tx_power_dbm: int = 2
    rf_mode: str = "fixed"
    cover_traffic: bool = False
    modulation: str = "fast"
    contacts: list[str] = field(default_factory=list)
    last_error: str | None = None

    def apply_status(self, reply: dict[str, Any]) -> None:
        data = reply.get("result") if isinstance(reply.get("result"), dict) else reply
        if "label" in data and isinstance(data["label"], str) and data["label"]:
            self.label = data["label"]
        if "locked" in data:
            self.locked = bool(data["locked"])
        elif "unlocked" in data:
            self.locked = not bool(data["unlocked"])
        rf = data.get("rf") if isinstance(data.get("rf"), dict) else data
        if "rf_enabled" in rf:
            self.rf_enabled = bool(rf["rf_enabled"])
        elif "enabled" in rf:
            self.rf_enabled = bool(rf["enabled"])
        if "tx_power_dbm" in rf:
            self.tx_power_dbm = int(rf["tx_power_dbm"])
        if "rf_mode" in rf:
            self.rf_mode = str(rf["rf_mode"])
        elif "mode" in rf and rf["mode"] in ("fixed", "fhss"):
            self.rf_mode = str(rf["mode"])
        if "cover_traffic" in rf:
            self.cover_traffic = bool(rf["cover_traffic"])
        if "preset" in rf:
            self.modulation = str(rf["preset"])
        elif "modulation" in rf:
            self.modulation = str(rf["modulation"])
        if isinstance(data.get("contacts"), list):
            self.contacts = [str(c) for c in data["contacts"]]
        self.last_error = None

    def status_badge(self) -> str:
        lock_txt = "LOCKED" if self.locked else "UNLOCKED"
        rf_txt = "RF:ON" if self.rf_enabled else "RF:OFF"
        cov_txt = "COVER:ON" if self.cover_traffic else "COVER:OFF"
        return (
            f"{self.label} [{lock_txt}] {rf_txt} "
            f"+{self.tx_power_dbm}dBm {self.rf_mode.upper()} {cov_txt}"
        )


class StationController:
    """Testable station state & command handler behind the curses TUI."""

    def __init__(
        self,
        boards: Sequence[BoardState],
        *,
        history: EphemeralHistory | None = None,
    ) -> None:
        if not boards:
            raise ValueError("StationController requires at least one connected board")
        self.boards: list[BoardState] = list(boards)
        self.active_idx = 0
        self.active_peer: str | None = None
        self.history: EphemeralHistory = history if history is not None else EphemeralHistory()
        self.running = True
        self.pin_prompt_pending = False

    @property
    def active_board(self) -> BoardState:
        return self.boards[self.active_idx]

    def _log_sys(self, text: str, *, board: str | None = None, peer: str = "*") -> None:
        self.history.add_message(
            board=board or self.active_board.label,
            peer=peer,
            direction="sys",
            text=text,
        )

    def refresh_all(self) -> None:
        for idx in range(len(self.boards)):
            self.refresh_board(idx)

    def refresh_board(self, idx: int) -> None:
        board = self.boards[idx]
        try:
            reply = board.link.request("status")
            board.apply_status(reply)
        except (SerialLinkError, TimeoutError) as exc:
            board.last_error = str(exc)

    def drain_events(self) -> int:
        processed = 0
        for board in self.boards:
            try:
                events = board.link.poll_events(0.0)
            except (SerialLinkError, TimeoutError) as exc:
                board.last_error = str(exc)
                continue
            for ev in events:
                processed += 1
                self._handle_event(board, ev)
        return processed

    def _handle_event(self, board: BoardState, ev: dict[str, Any]) -> None:
        ev_name = str(ev.get("event", "unknown"))
        if ev_name in ("received", "msg_rx", "message"):
            peer = str(ev.get("contact_id", ev.get("from", ev.get("peer", "unknown"))))
            text = str(ev.get("text", ""))
            self.history.add_message(
                board=board.label,
                peer=peer,
                direction="rx",
                text=text,
                status="Authenticated",
            )
        elif ev_name in ("tx_result", "ack", "msg_ack"):
            peer = str(ev.get("contact_id", ev.get("peer", self.active_peer or "*")))
            st = str(ev.get("status", "Authenticated ACK"))
            self.history.add_message(
                board=board.label,
                peer=peer,
                direction="sys",
                text=f"{st} (peer {peer})",
                status=st,
            )
        elif ev_name in ("vault_locked", "status", "rf_status", "lock_changed"):
            if ev_name == "vault_locked":
                board.locked = True
            else:
                board.apply_status(ev)
            self._log_sys(f"Event {ev_name}: {board.status_badge()}", board=board.label)
        else:
            self._log_sys(f"Event {ev_name}: {ev}", board=board.label)

    def unlock_active_with_pin(self, pin: str) -> str:
        board = self.active_board
        self.pin_prompt_pending = False
        if not pin:
            msg = "Unlock cancelled (empty PIN)"
            self._log_sys(msg)
            return msg
        try:
            reply = board.link.request("unlock", pin=pin)
        except (SerialLinkError, TimeoutError) as exc:
            msg = f"Unlock error on {board.label}: {exc}"
            self._log_sys(msg)
            return msg
        if reply.get("ok") is False:
            msg = f"Unlock failed on {board.label}: {reply.get('error', 'UNLOCK_FAILED')}"
            self._log_sys(msg)
            return msg
        board.locked = False
        board.apply_status(reply)
        msg = f"Unlocked {board.label}"
        self._log_sys(msg)
        return msg

    def execute_command(self, raw_line: str) -> str:
        line = raw_line.strip()
        if not line:
            return ""
        if not line.startswith("/"):
            return self._cmd_send(line)

        try:
            parts = shlex.split(line)
        except ValueError as exc:
            msg = f"Command parse error: {exc}"
            self._log_sys(msg)
            return msg

        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("/quit", "/exit"):
            self.running = False
            return "Exiting station console"
        if cmd == "/help":
            msg = (
                "Commands: /to <peer> | /send <msg> | /board <idx|label> | "
                "/unlock | /lock | /bootsel | /reboot | /panic-wipe CONFIRM | "
                "/rf [status|on|off|power <dBm> [--confirm-power]|mode <fixed|fhss>|cover <on|off>] | /quit"
            )
            self._log_sys(msg)
            return msg
        if cmd == "/to":
            if len(args) != 1:
                msg = "Usage: /to <peer>"
                self._log_sys(msg)
                return msg
            self.active_peer = args[0]
            msg = f"Active peer set to {self.active_peer}"
            self._log_sys(msg)
            return msg
        if cmd == "/send":
            if not args:
                msg = "Usage: /send <message>"
                self._log_sys(msg)
                return msg
            return self._cmd_send(" ".join(args))
        if cmd == "/board":
            if len(args) != 1:
                msg = "Usage: /board <index|label>"
                self._log_sys(msg)
                return msg
            return self._cmd_board(args[0])
        if cmd == "/status":
            self.refresh_all()
            msg = " | ".join(b.status_badge() for b in self.boards)
            self._log_sys(msg)
            return msg
        if cmd == "/unlock":
            self.pin_prompt_pending = True
            return "Enter PIN (hidden)"
        if cmd == "/lock":
            return self._cmd_lock()
        if cmd == "/bootsel":
            return self._cmd_reboot(bootsel=True)
        if cmd == "/reboot":
            return self._cmd_reboot(bootsel=("--bootsel" in args))
        if cmd == "/panic-wipe":
            return self._cmd_panic_wipe(args)
        if cmd == "/rf":
            return self._cmd_rf(args)

        msg = f"Unknown command: {cmd} (try /help)"
        self._log_sys(msg)
        return msg

    def _cmd_board(self, target: str) -> str:
        if target.isdigit():
            idx = int(target)
            if 0 <= idx < len(self.boards):
                self.active_idx = idx
                msg = f"Switched to board [{idx}] {self.active_board.label}"
                self._log_sys(msg)
                return msg
        for idx, b in enumerate(self.boards):
            if b.label == target or b.port == target:
                self.active_idx = idx
                msg = f"Switched to board [{idx}] {b.label}"
                self._log_sys(msg)
                return msg
        msg = f"Board {target!r} not found"
        self._log_sys(msg)
        return msg

    def _cmd_send(self, text: str) -> str:
        if not self.active_peer:
            msg = "No peer selected. Use /to <peer> first."
            self._log_sys(msg)
            return msg
        board = self.active_board
        send_kwargs: dict[str, Any] = {"text": text}
        if self.active_peer.isdigit():
            send_kwargs["contact_id"] = int(self.active_peer)
        else:
            send_kwargs["peer"] = self.active_peer
        try:
            reply = board.link.request("send", **send_kwargs)
        except (SerialLinkError, TimeoutError) as exc:
            msg = f"Send error: {exc}"
            self._log_sys(msg)
            return msg
        if reply.get("ok") is False:
            msg = f"Send failed: {reply.get('error', 'SEND_FAILED')}"
            self._log_sys(msg)
            return msg
        res = reply.get("result") if isinstance(reply.get("result"), dict) else reply
        status = str(res.get("status", "Sending..."))
        self.history.add_message(
            board=board.label,
            peer=self.active_peer,
            direction="tx",
            text=text,
            status=status,
        )
        return status

    def _cmd_lock(self) -> str:
        board = self.active_board
        try:
            reply = board.link.request("lock")
        except (SerialLinkError, TimeoutError) as exc:
            msg = f"Lock error: {exc}"
            self._log_sys(msg)
            return msg
        if reply.get("ok") is False:
            msg = f"Lock failed: {reply.get('error', 'LOCK_FAILED')}"
            self._log_sys(msg)
            return msg
        board.locked = True
        msg = f"Locked {board.label}"
        self._log_sys(msg)
        return msg

    def _cmd_reboot(self, *, bootsel: bool) -> str:
        board = self.active_board
        op = "reboot_bootsel" if bootsel else "reboot"
        try:
            reply = board.link.request(op)
        except (SerialLinkError, TimeoutError) as exc:
            msg = f"Reboot error: {exc}"
            self._log_sys(msg)
            return msg
        if reply.get("ok") is False:
            msg = f"Reboot failed: {reply.get('error', 'REBOOT_FAILED')}"
            self._log_sys(msg)
            return msg
        board.locked = True
        board.rf_enabled = False
        mode = "BOOTSEL" if bootsel else "normal"
        msg = f"Rebooting {board.label} into {mode}"
        self._log_sys(msg)
        return msg

    def _cmd_panic_wipe(self, args: list[str]) -> str:
        if args != ["CONFIRM"]:
            msg = "Safety guard: run `/panic-wipe CONFIRM` to zeroize flash vault and RAM"
            self._log_sys(msg)
            return msg
        board = self.active_board
        try:
            reply = board.link.request("panic_wipe", confirm=True)
        except (SerialLinkError, TimeoutError) as exc:
            msg = f"Panic-wipe error: {exc}"
            self._log_sys(msg)
            return msg
        if reply.get("ok") is False:
            msg = f"Panic-wipe failed: {reply.get('error', 'WIPE_FAILED')}"
            self._log_sys(msg)
            return msg
        board.locked = True
        board.contacts.clear()
        msg = f"PANIC WIPE executed on {board.label}"
        self._log_sys(msg)
        return msg

    def _cmd_rf(self, args: list[str]) -> str:
        board = self.active_board
        if not args or args == ["status"]:
            msg = board.status_badge()
            self._log_sys(msg)
            return msg

        sub = args[0].lower()
        try:
            if sub == "on":
                reply = board.link.request("rf_enable", enabled=True)
            elif sub == "off":
                reply = board.link.request("rf_enable", enabled=False)
            elif sub == "power":
                if len(args) < 2:
                    msg = "Usage: /rf power <2..20> [--confirm-power]"
                    self._log_sys(msg)
                    return msg
                dbm = int(args[1].lstrip("+"))
                confirm = "--confirm-power" in args[2:]
                err = validate_tx_power(dbm, confirm_power=confirm)
                if err is not None:
                    self._log_sys(err)
                    return err
                reply = board.link.request(
                    "rf_config_set",
                    tx_power_dbm=dbm,
                    confirm_power=confirm,
                )
            elif sub == "mode":
                if len(args) != 2 or args[1] not in ("fixed", "fhss"):
                    msg = "Usage: /rf mode <fixed|fhss>"
                    self._log_sys(msg)
                    return msg
                reply = board.link.request("rf_config_set", rf_mode=args[1])
            elif sub == "cover":
                if len(args) != 2 or args[1] not in ("on", "off"):
                    msg = "Usage: /rf cover <on|off>"
                    self._log_sys(msg)
                    return msg
                reply = board.link.request("rf_config_set", cover_traffic=(args[1] == "on"))
            else:
                msg = "Usage: /rf [status|on|off|power <dBm> [--confirm-power]|mode <fixed|fhss>|cover <on|off>]"
                self._log_sys(msg)
                return msg
        except ValueError:
            msg = "Invalid numeric value in /rf command"
            self._log_sys(msg)
            return msg
        except (SerialLinkError, TimeoutError) as exc:
            msg = f"RF command error: {exc}"
            self._log_sys(msg)
            return msg

        if reply.get("ok") is False:
            msg = f"RF command failed: {reply.get('error', 'RF_ERROR')}"
            self._log_sys(msg)
            return msg
        board.apply_status(reply)
        msg = f"RF updated: {board.status_badge()}"
        self._log_sys(msg)
        return msg


def _curses_main(stdscr: Any, controller: StationController) -> None:
    curses.curs_set(1)
    curses.noecho()
    stdscr.nodelay(True)
    stdscr.timeout(100)

    input_buf: list[str] = []
    pin_buf: list[str] = []
    controller.refresh_all()

    while controller.running:
        controller.drain_events()
        max_y, max_x = stdscr.getmaxyx()
        stdscr.erase()

        # Header
        header = (
            f" AEGIS-LoRa Station | History: {controller.history.mode.upper()} | "
            f"Boards: {len(controller.boards)} | /help for commands "
        )
        stdscr.addnstr(0, 0, header.ljust(max_x - 1), max_x - 1, curses.A_REVERSE)

        # Board strip
        row = 1
        for idx, b in enumerate(controller.boards):
            if row >= max_y - 3:
                break
            prefix = ">" if idx == controller.active_idx else " "
            line = f"{prefix}[{idx}] {b.status_badge()}"
            if b.last_error:
                line += f" ERR:{b.last_error}"
            attr = curses.A_BOLD if idx == controller.active_idx else curses.A_NORMAL
            stdscr.addnstr(row, 0, line, max_x - 1, attr)
            row += 1

        # Separator
        if row < max_y - 3:
            stdscr.addnstr(row, 0, "-" * max(1, max_x - 1), max_x - 1)
            row += 1

        # Message log area
        log_bottom = max_y - 2
        log_height = max(0, log_bottom - row)
        msgs = controller.history.list_messages()
        visible = msgs[-log_height:] if log_height > 0 else []
        for idx, m in enumerate(visible):
            arrow = "->" if m.direction == "tx" else ("<-" if m.direction == "rx" else "**")
            status_suffix = f" [{m.status}]" if m.status else ""
            text_line = f"[{m.board}] {arrow} {m.peer}: {m.text}{status_suffix}"
            stdscr.addnstr(row + idx, 0, text_line, max_x - 1)

        # Status bar
        peer_txt = controller.active_peer or "(none)"
        status_bar = (
            f" Active: {controller.active_board.label} ({controller.active_board.port}) | "
            f"To: {peer_txt} "
        )
        if max_y >= 2:
            stdscr.addnstr(max_y - 2, 0, status_bar.ljust(max_x - 1), max_x - 1, curses.A_REVERSE)

        # Prompt line
        if controller.pin_prompt_pending:
            prompt = f"PIN (hidden): {'*' * len(pin_buf)}"
        else:
            prompt = f"> {''.join(input_buf)}"
        if max_y >= 1:
            stdscr.addnstr(max_y - 1, 0, prompt, max_x - 1)
            stdscr.move(max_y - 1, min(len(prompt), max_x - 1))

        stdscr.refresh()
        ch = stdscr.getch()
        if ch == -1:
            continue

        if controller.pin_prompt_pending:
            if ch in (10, 13):  # Enter
                pin_str = "".join(pin_buf)
                pin_buf.clear()
                controller.unlock_active_with_pin(pin_str)
            elif ch == 27:  # Escape
                pin_buf.clear()
                controller.pin_prompt_pending = False
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                if pin_buf:
                    pin_buf.pop()
            elif 32 <= ch <= 126:
                pin_buf.append(chr(ch))
        else:
            if ch in (10, 13):  # Enter
                cmd_str = "".join(input_buf)
                input_buf.clear()
                controller.execute_command(cmd_str)
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                if input_buf:
                    input_buf.pop()
            elif 32 <= ch <= 126:
                input_buf.append(chr(ch))


def run_tui(controller: StationController) -> None:
    """Launch the interactive curses station console."""
    curses.wrapper(_curses_main, controller)
