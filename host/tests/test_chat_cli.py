"""Unit tests for AEGIS-LoRa chat_cli controller, daemon auto-start, SSE, and `--plain`."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.api import AegisApiError
from aegis_host.chat_cli import (
    ChatCliController,
    _curses_chat_main,
    ensure_daemon_running,
    iter_sse_events,
    run_chat_plain,
)
from aegis_host.pairing import (
    CONFIRM_LEN,
    OFFER_LEN,
    PAIRING_VERSION,
    RECORD_CONFIRM,
    RECORD_OFFER,
    RECORD_RESPONSE,
    RESPONSE_LEN,
    encode_aegis1_record,
    export_aegis_file,
)
from aegis_host.tui import ANTENNA_POWER_WARNING

_SAMPLE_SAS = ["acorn", "beacon", "canyon", "delta", "ember", "falcon"]


def _make_aegis_record(record_type: int) -> str:
    lengths = {
        RECORD_OFFER: OFFER_LEN,
        RECORD_RESPONSE: RESPONSE_LEN,
        RECORD_CONFIRM: CONFIRM_LEN,
    }
    raw = bytearray(lengths[record_type])
    raw[0] = record_type
    raw[1] = PAIRING_VERSION
    if record_type == RECORD_CONFIRM:
        raw[34] = 1
    return encode_aegis1_record(bytes(raw))


class FakeChatApiClient:
    """In-memory mock implementing the full AegisApiClient + HTTP request contract."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.boards: list[dict] = [
            {"board_id": "b1", "port": "/dev/ttyACM0", "realpath": "/dev/ttyACM0", "label": "alice"},
            {"board_id": "b2", "port": "/dev/ttyACM1", "realpath": "/dev/ttyACM1", "label": "bob"},
        ]
        self.statuses: dict[str, dict] = {
            "b1": {
                "label": "alice",
                "provisioned": True,
                "unlocked": True,
                "radio_available": True,
                "radio_version": 18,
                "radio_dio0_ok": True,
                "radio_stage": "ready",
                "rf_enabled": False,
                "tx_power_dbm": 2,
                "preset": "balanced",
                "rf_mode": "fixed",
                "cover_traffic": False,
                "cover_mean_secs": 30,
                "relay_while_locked": False,
                "has_mesh_rf_key": False,
                "time_valid": True,
                "unix_seconds": 1700000000,
                "contacts_count": 2,
                "counters": {"tx": 1, "rx": 2},
            },
            "b2": {
                "label": "bob",
                "provisioned": False,
                "unlocked": False,
                "radio_available": True,
                "radio_version": 18,
                "radio_dio0_ok": True,
                "radio_stage": "ready",
                "rf_enabled": False,
                "tx_power_dbm": 2,
                "preset": "fast",
                "rf_mode": "fixed",
                "cover_traffic": False,
                "cover_mean_secs": 30,
                "relay_while_locked": False,
                "has_mesh_rf_key": False,
                "time_valid": False,
                "unix_seconds": 0,
                "contacts_count": 0,
                "counters": {"tx": 0, "rx": 0},
            },
        }
        self.board_contacts: dict[str, list[dict]] = {
            "b1": [
                {"contact_id": 1, "pubkey_fp": "deadbeef00112233", "alias": "bob", "blocked": False, "ns": 3, "nr": 4},
                {"contact_id": 2, "pubkey_fp": "cafebabe44556677", "alias": "carol", "blocked": False, "ns": 0, "nr": 0},
            ],
            "b2": [],
        }
        self.board_messages: dict[str, list[dict]] = {"b1": [], "b2": []}
        self.bootsel_devices: list[dict] = []
        self.sse_events: list[dict] = []

    def health(self) -> dict:
        self.calls.append(("health", None))
        return {"ok": True, "boards": len(self.boards), "bootsel_count": len(self.bootsel_devices)}

    def list_boards(self) -> dict:
        self.calls.append(("list_boards", None))
        return {"ok": True, "boards": [dict(b) for b in self.boards]}

    def rescan_boards(self) -> dict:
        self.calls.append(("rescan_boards", None))
        return {"ok": True, "boards": [dict(b) for b in self.boards]}

    def status(self, board: str) -> dict:
        self.calls.append(("status", board))
        return dict(self.statuses[board])

    def provision(
        self,
        board: str,
        *,
        label: str,
        pin: str,
        duress_pin: str | None = None,
        relay_while_locked: bool = False,
    ) -> dict:
        self.calls.append(("provision", (board, label, pin, duress_pin, relay_while_locked)))
        self.statuses[board].update(
            {
                "label": label,
                "provisioned": True,
                "unlocked": True,
                "relay_while_locked": relay_while_locked,
            }
        )
        for b in self.boards:
            if b["board_id"] == board:
                b["label"] = label
        return {"provisioned": True, "unlocked": True, "label": label}

    def unlock(self, board: str, pin: str) -> dict:
        self.calls.append(("unlock", (board, pin)))
        if pin != "123456":
            raise AegisApiError(403, "UNLOCK_FAILED", "Wrong PIN")
        self.statuses[board]["unlocked"] = True
        return {"unlocked": True, "contacts_count": len(self.board_contacts.get(board, []))}

    def lock(self, board: str) -> dict:
        self.calls.append(("lock", board))
        self.statuses[board]["unlocked"] = False
        return {"unlocked": False}

    def panic_wipe(self, board: str, *, confirm: bool = False) -> dict:
        self.calls.append(("panic_wipe", (board, confirm)))
        if not confirm:
            raise AegisApiError(400, "CONFIRM_REQUIRED", "confirm required")
        self.statuses[board]["provisioned"] = False
        self.statuses[board]["unlocked"] = False
        self.board_contacts[board] = []
        return {"wiped": True}

    def contacts(self, board: str) -> dict:
        self.calls.append(("contacts", board))
        return {"contacts": [dict(c) for c in self.board_contacts.get(board, [])]}

    def block_contact(self, board: str, cid: int) -> dict:
        self.calls.append(("block_contact", (board, cid)))
        for c in self.board_contacts.get(board, []):
            if c["contact_id"] == cid:
                c["blocked"] = True
        return {"contact_id": cid, "blocked": True}

    def unblock_contact(self, board: str, cid: int) -> dict:
        self.calls.append(("unblock_contact", (board, cid)))
        for c in self.board_contacts.get(board, []):
            if c["contact_id"] == cid:
                c["blocked"] = False
        return {"contact_id": cid, "blocked": False}

    def delete_contact(self, board: str, cid: int) -> dict:
        self.calls.append(("delete_contact", (board, cid)))
        self.board_contacts[board] = [
            c for c in self.board_contacts.get(board, []) if c["contact_id"] != cid
        ]
        return {"deleted": cid}

    def pair_offer(self, board: str) -> dict:
        self.calls.append(("pair_offer", board))
        return {"record": _make_aegis_record(RECORD_OFFER)}

    def pair_respond(self, board: str, record: str) -> dict:
        self.calls.append(("pair_respond", (board, record)))
        return {
            "record": _make_aegis_record(RECORD_RESPONSE),
            "sas_words": list(_SAMPLE_SAS),
            "fingerprint_hex": "0123456789abcdef",
        }

    def pair_import_response(self, board: str, record: str) -> dict:
        self.calls.append(("pair_import_response", (board, record)))
        return {
            "record": _make_aegis_record(RECORD_CONFIRM),
            "sas_words": list(_SAMPLE_SAS),
            "fingerprint_hex": "0123456789abcdef",
        }

    def pair_confirm(self, board: str, record: str, *, replace: bool = False) -> dict:
        self.calls.append(("pair_confirm", (board, record, replace)))
        return {
            "confirmed": True,
            "sas_words": list(_SAMPLE_SAS),
            "fingerprint_hex": "0123456789abcdef",
        }

    def pair_abort(self, board: str) -> dict:
        self.calls.append(("pair_abort", board))
        return {"aborted": True}

    def rf_enable(self, board: str, enabled: bool) -> dict:
        self.calls.append(("rf_enable", (board, enabled)))
        self.statuses[board]["rf_enabled"] = enabled
        return {"rf_enabled": enabled}

    def rf_config(self, board: str, **kwargs: object) -> dict:
        self.calls.append(("rf_config", (board, kwargs)))
        for k, v in kwargs.items():
            if v is not None and k != "confirm_power":
                self.statuses[board][k] = v
        return dict(self.statuses[board])

    def mesh_key(self, board: str, *, generate: bool = False, key_hex: str | None = None) -> dict:
        self.calls.append(("mesh_key", (board, generate, key_hex)))
        self.statuses[board]["has_mesh_rf_key"] = True
        return {"has_mesh_rf_key": True, "key_hex": "ab" * 32 if generate else key_hex}

    def time_sync(self, board: str) -> dict:
        self.calls.append(("time_sync", board))
        self.statuses[board]["time_valid"] = True
        return {"time_valid": True, "unix_seconds": 1700000100}

    def bootsel(self, board: str) -> dict:
        self.calls.append(("bootsel", board))
        self.statuses[board]["unlocked"] = False
        return {"bootsel": True}

    def reboot(self, board: str) -> dict:
        self.calls.append(("reboot", board))
        self.statuses[board]["unlocked"] = False
        return {"reboot": True}

    def stream_events(self, *, since: int = 0):
        for ev in list(self.sse_events):
            if ev.get("seq", 0) > since:
                yield ev

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict:
        self.calls.append(("request", (method, path, body, timeout_s)))
        if method == "PATCH" and path.endswith("/alias"):
            parts = path.strip("/").split("/")
            board, cid = parts[2], int(parts[4])
            alias = str((body or {}).get("alias", ""))
            for c in self.board_contacts.get(board, []):
                if c["contact_id"] == cid:
                    c["alias"] = alias
            return {"ok": True, "result": {"contact_id": cid, "alias": alias}}
        if method == "GET" and path.endswith("/messages"):
            board = path.strip("/").split("/")[2]
            return {"ok": True, "messages": list(self.board_messages.get(board, []))}
        if method == "POST" and path == "/v1/pair/local":
            return {
                "ok": True,
                "result": {
                    "paired": True,
                    "sas_words": list(_SAMPLE_SAS),
                    "fingerprint_hex": "fedcba9876543210",
                },
            }
        if method == "POST" and path == "/v1/time-sync-all":
            return {"ok": True, "result": {"synced": ["b1"]}}
        if method == "GET" and path == "/v1/flash/status":
            return {"ok": True, "result": {"bootsel_devices": list(self.bootsel_devices)}}
        if method == "POST" and path == "/v1/flash":
            return {"ok": True, "result": {"flashed": 1, "body": body}}
        if method == "POST" and path.endswith("/send"):
            board = path.strip("/").split("/")[2]
            cid = int((body or {})["contact_id"])
            text = str((body or {})["text"])
            msg = {"msg_id": "m-1", "contact_id": cid, "direction": "tx", "text": text, "status": "Delivered"}
            self.board_messages.setdefault(board, []).append(msg)
            return {"ok": True, "result": {"status": "Delivered", "msg_id": "m-1"}}
        raise AssertionError(f"Unhandled request: {method} {path}")


class TestEnsureDaemonRunning(unittest.TestCase):
    def test_already_healthy_returns_false_without_spawn(self) -> None:
        with mock.patch("aegis_host.chat_cli.AegisApiClient") as mock_cls, mock.patch(
            "aegis_host.chat_cli.subprocess.Popen"
        ) as mock_popen:
            mock_cls.return_value.health.return_value = {"ok": True, "boards": 1}
            spawned = ensure_daemon_running(socket_path="/tmp/test.sock", token_file="/tmp/tok")
            self.assertFalse(spawned)
            mock_popen.assert_not_called()

    def test_spawns_daemon_and_polls_until_healthy(self) -> None:
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = None
        probe = mock.Mock()
        probe.health.side_effect = [
            FileNotFoundError("no socket yet"),
            FileNotFoundError("still starting"),
            {"ok": True, "boards": 0},
        ]
        with mock.patch("aegis_host.chat_cli.AegisApiClient", return_value=probe), mock.patch(
            "aegis_host.chat_cli.subprocess.Popen", return_value=fake_proc
        ) as mock_popen, mock.patch("aegis_host.chat_cli.time.sleep"):
            spawned = ensure_daemon_running(
                socket_path="/tmp/aegisd.sock",
                token_file="/tmp/api.token",
                tcp_bind="127.0.0.1:8765",
                serve_bundled_web=True,
                timeout_s=2.0,
            )
        self.assertTrue(spawned)
        args, kwargs = mock_popen.call_args
        cmd = args[0]
        self.assertEqual(cmd[:3], [sys.executable, "-m", "aegis_host"])
        self.assertIn("serve", cmd)
        self.assertIn("--serve-bundled-web", cmd)
        self.assertTrue(kwargs["start_new_session"])
        self.assertIn("PYTHONPATH", kwargs["env"])

    def test_early_exit_raises_runtime_error(self) -> None:
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = 2
        probe = mock.Mock()
        probe.health.side_effect = ConnectionRefusedError()
        with mock.patch("aegis_host.chat_cli.AegisApiClient", return_value=probe), mock.patch(
            "aegis_host.chat_cli.subprocess.Popen", return_value=fake_proc
        ):
            with self.assertRaises(RuntimeError):
                ensure_daemon_running(socket_path="/tmp/aegisd.sock", timeout_s=1.0)


class TestChatCliController(unittest.TestCase):
    def setUp(self) -> None:
        self.client = FakeChatApiClient()
        self.ctrl = ChatCliController(self.client)
        self.ctrl.bootstrap()

    def test_board_rescan_and_status(self) -> None:
        self.assertEqual(self.ctrl.active_board_id, "b1")
        out_list = self.ctrl.execute_line("/board")
        self.assertIn("alice", out_list)
        self.assertIn("bob", out_list)

        out_sw = self.ctrl.execute_line("/board 1")
        self.assertIn("bob", out_sw)
        self.assertEqual(self.ctrl.active_board_id, "b2")

        out_lbl = self.ctrl.execute_line("/board alice")
        self.assertEqual(self.ctrl.active_board_id, "b1")
        self.assertIn("alice", out_lbl)

        out_rescan = self.ctrl.execute_line("/rescan")
        self.assertIn("Rescanned boards (2)", out_rescan)

        out_status = self.ctrl.execute_line("/status")
        self.assertIn("dio0_ok=True", out_status)
        self.assertIn("version=18", out_status)
        self.assertIn("counters=", out_status)

    def test_provision_hidden_pin_flow_and_mismatch_guard(self) -> None:
        self.ctrl.execute_line("/board b2")
        msg = self.ctrl.execute_line("/provision node-beta relay-locked")
        self.assertIn("PIN", msg)
        self.assertEqual(self.ctrl.pin_prompt_mode, "provision")

        # Mismatch aborts safely
        self.ctrl.submit_pin("654321")
        mismatch = self.ctrl.submit_pin("000000")
        self.assertIn("mismatch", mismatch.lower())
        self.assertIsNone(self.ctrl.pin_prompt_mode)

        # Successful 3-step PIN + Confirm + Duress PIN
        self.ctrl.execute_line("/provision node-beta relay-locked")
        self.ctrl.submit_pin("654321")
        self.ctrl.submit_pin("654321")
        done = self.ctrl.submit_pin("999999")
        self.assertIn("Provisioned node-beta", done)
        self.assertIsNone(self.ctrl.pin_prompt_mode)
        self.assertIn(("provision", ("b2", "node-beta", "654321", "999999", True)), self.client.calls)

    def test_unlock_lock_and_panic_wipe_guards(self) -> None:
        # Inline PIN refused
        refused = self.ctrl.execute_line("/unlock 123456")
        self.assertIn("Security guard", refused)
        self.assertIsNone(self.ctrl.pin_prompt_mode)

        # Lock clears contacts & transcript
        self.ctrl.execute_line("/to bob")
        self.ctrl.execute_line("secret-msg")
        self.assertTrue(len(self.ctrl.transcript[("b1", 1)]) == 1)

        lock_out = self.ctrl.execute_line("/lock")
        self.assertIn("Locked alice", lock_out)
        self.assertEqual(self.ctrl.contacts, [])
        self.assertIsNone(self.ctrl.active_contact_id)
        self.assertEqual([k for k in self.ctrl.transcript if k[0] == "b1"], [])

        # Hidden unlock prompt
        self.ctrl.execute_line("/unlock")
        self.assertEqual(self.ctrl.pin_prompt_mode, "unlock")
        res = self.ctrl.submit_pin("123456")
        self.assertIn("Unlocked alice", res)
        self.assertTrue(self.ctrl.status["unlocked"])
        self.assertEqual(len(self.ctrl.contacts), 2)

        # Panic wipe guard
        bad_wipe = self.ctrl.execute_line("/panic-wipe yes")
        self.assertIn("CONFIRM", bad_wipe)
        self.assertTrue(self.client.statuses["b1"]["provisioned"])

        good_wipe = self.ctrl.execute_line("/panic-wipe CONFIRM")
        self.assertIn("PANIC WIPE executed", good_wipe)
        self.assertFalse(self.client.statuses["b1"]["provisioned"])

    def test_contacts_to_alias_block_unblock_delete(self) -> None:
        clist = self.ctrl.execute_line("/contacts")
        self.assertIn("deadbeef00112233", clist)

        to_out = self.ctrl.execute_line("/to bob")
        self.assertIn("#1", to_out)
        self.assertEqual(self.ctrl.active_contact_id, 1)

        alias_out = self.ctrl.execute_line("/alias 1 bobby")
        self.assertIn("bobby", alias_out)
        self.assertEqual(self.client.board_contacts["b1"][0]["alias"], "bobby")

        blk = self.ctrl.execute_line("/block 1")
        self.assertIn("Blocked contact #1", blk)
        self.assertTrue(self.client.board_contacts["b1"][0]["blocked"])

        unblk = self.ctrl.execute_line("/unblock 1")
        self.assertIn("Unblocked contact #1", unblk)
        self.assertFalse(self.client.board_contacts["b1"][0]["blocked"])

        dele = self.ctrl.execute_line("/delete-contact 1")
        self.assertIn("Deleted contact #1", dele)
        self.assertIsNone(self.ctrl.active_contact_id)
        self.assertEqual([c["contact_id"] for c in self.ctrl.contacts], [2])

    def test_pairing_flows_and_sas_banner(self) -> None:
        offer_out = self.ctrl.execute_line("/pair offer")
        self.assertIn("AEGIS1:", offer_out)

        offer_rec = _make_aegis_record(RECORD_OFFER)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "offer.aegis"
            export_aegis_file(p, offer_rec)
            resp_out = self.ctrl.execute_line(f"/pair respond {p}")
            self.assertIn("IN-PERSON SPOKEN SAS VERIFICATION", resp_out)
            self.assertIn("1.ACORN", resp_out)
            self.assertIsNotNone(self.ctrl.last_sas_banner)

        resp_rec = _make_aegis_record(RECORD_RESPONSE)
        imp_out = self.ctrl.execute_line(f"/pair import {resp_rec}")
        self.assertIn("1.ACORN", imp_out)
        self.assertIn("6.FALCON", imp_out)

        conf_rec = _make_aegis_record(RECORD_CONFIRM)
        conf_out = self.ctrl.execute_line(f"/pair confirm {conf_rec} replace")
        self.assertIn("Pairing confirmed", conf_out)
        self.assertIn(("pair_confirm", ("b1", conf_rec, True)), self.client.calls)

        local_out = self.ctrl.execute_line("/pair local b2")
        self.assertIn("Local pairing complete", local_out)
        self.assertIn("1.ACORN", local_out)

        abort_out = self.ctrl.execute_line("/pair-abort")
        self.assertIn("Aborted", abort_out)

    def test_rf_power_antenna_guard_mode_preset_cover_relay_mesh(self) -> None:
        self.assertIn("RF enabled", self.ctrl.execute_line("/rf on"))
        self.assertTrue(self.client.statuses["b1"]["rf_enabled"])
        self.assertIn("RF disabled", self.ctrl.execute_line("/rf off"))

        # Antenna warning guard above +2 dBm
        blocked = self.ctrl.execute_line("/power 14")
        self.assertIn(ANTENNA_POWER_WARNING, blocked)
        self.assertEqual(self.client.statuses["b1"]["tx_power_dbm"], 2)

        ok_pwr = self.ctrl.execute_line("/power 14 --confirm-power")
        self.assertIn("+14 dBm", ok_pwr)
        self.assertEqual(self.client.statuses["b1"]["tx_power_dbm"], 14)

        self.assertIn("FHSS", self.ctrl.execute_line("/mode fhss"))
        self.assertEqual(self.client.statuses["b1"]["rf_mode"], "fhss")

        self.assertIn("long", self.ctrl.execute_line("/preset long"))
        self.assertEqual(self.client.statuses["b1"]["preset"], "long")

        cov = self.ctrl.execute_line("/cover on 45")
        self.assertIn("45s", cov)
        self.assertTrue(self.client.statuses["b1"]["cover_traffic"])
        self.assertEqual(self.client.statuses["b1"]["cover_mean_secs"], 45)

        rel = self.ctrl.execute_line("/relay-locked on")
        self.assertIn("enabled", rel)
        self.assertTrue(self.client.statuses["b1"]["relay_while_locked"])

        bad_mk = self.ctrl.execute_line("/mesh-key deadbeef")
        self.assertIn("Usage:", bad_mk)
        gen_mk = self.ctrl.execute_line("/mesh-key generate")
        self.assertIn("Generated", gen_mk)
        hex_mk = self.ctrl.execute_line("/mesh-key " + ("0f" * 32))
        self.assertIn("Installed", hex_mk)

    def test_time_sync_flash_bootsel_reboot_clear_help_quit(self) -> None:
        self.assertIn("Synced UTC clock", self.ctrl.execute_line("/time-sync"))
        self.assertIn("Synced UTC time across all", self.ctrl.execute_line("/time-sync all"))

        fl_st = self.ctrl.execute_line("/flash status")
        self.assertIn("Flash status", fl_st)
        fl = self.ctrl.execute_line("/flash bench --upgrade all --dry-run")
        self.assertIn("bench", fl)
        self.assertIn(
            ("request", ("POST", "/v1/flash", {"image": "bench", "dry_run": True, "upgrade_boards": ["all"]}, 120.0)),
            self.client.calls,
        )

        self.assertIn("BOOTSEL", self.ctrl.execute_line("/bootsel"))
        self.assertIn("normal", self.ctrl.execute_line("/reboot"))

        self.ctrl.execute_line("/help")
        self.assertTrue(any("/panic-wipe CONFIRM" in n.text for n in self.ctrl.notices))

        self.ctrl.execute_line("/clear")
        self.assertEqual(self.ctrl.visible_entries(), [])

        self.ctrl.execute_line("/quit")
        self.assertFalse(self.ctrl.running)

    def test_plain_send_and_sse_events_and_unread_counters(self) -> None:
        # Guard when no peer selected
        no_peer = self.ctrl.execute_line("hello?")
        self.assertIn("No peer selected", no_peer)

        self.ctrl.execute_line("/to bob")
        status = self.ctrl.execute_line("hello over lora")
        self.assertEqual(status, "Delivered")
        self.assertEqual(self.ctrl.transcript[("b1", 1)][0].text, "hello over lora")

        # Asynchronous send path
        done_ev = []
        thr = self.ctrl.execute_line_async("async msg", on_done=done_ev.append)
        assert thr is not None
        thr.join(timeout=2.0)
        self.assertEqual(done_ev, ["Delivered"])

        # Incoming message for inactive peer #2 increments unread
        self.ctrl.handle_sse_event(
            {
                "seq": 10,
                "type": "received",
                "board_id": "b1",
                "ts_ms": 1700000200000,
                "data": {"contact_id": 2, "text": "hi from carol"},
            }
        )
        self.assertEqual(self.ctrl.unread[("b1", 2)], 1)
        self.assertEqual(self.ctrl.transcript[("b1", 2)][0].text, "hi from carol")

        # Duplicate message_recorded does not double-append
        self.ctrl.handle_sse_event(
            {
                "seq": 11,
                "type": "message_recorded",
                "board_id": "b1",
                "ts_ms": 1700000200500,
                "data": {"contact_id": 2, "direction": "rx", "text": "hi from carol", "status": "Authenticated"},
            }
        )
        self.assertEqual(len(self.ctrl.transcript[("b1", 2)]), 1)

        # Switching to carol via Tab clears unread
        self.ctrl.cycle_active()
        self.assertEqual(self.ctrl.active_contact_id, 2)
        self.assertNotIn(("b1", 2), self.ctrl.unread)

        # tx_result updates pending tx entry
        from aegis_host.chat_cli import ChatEntry

        pending = ChatEntry(ts_ms=1000, direction="tx", text="pending", board_id="b1", contact_id=1, status="Sending...", msg_id="m-99")
        self.ctrl.transcript[("b1", 1)].append(pending)
        self.ctrl.handle_sse_event(
            {
                "seq": 12,
                "type": "tx_result",
                "board_id": "b1",
                "ts_ms": 2000,
                "data": {"contact_id": 1, "msg_id": "m-99", "status": "Acknowledged"},
            }
        )
        self.assertEqual(pending.status, "Acknowledged")

        # alias_updated, bootsel_changed, flash_progress, boards_changed
        self.ctrl.handle_sse_event(
            {
                "seq": 13,
                "type": "alias_updated",
                "board_id": "b1",
                "ts_ms": 2100,
                "data": {"contact_id": 2, "alias": "caroline"},
            }
        )
        self.assertEqual(self.ctrl.contacts[1]["alias"], "caroline")

        self.ctrl.handle_sse_event(
            {
                "seq": 14,
                "type": "bootsel_changed",
                "board_id": None,
                "ts_ms": 2200,
                "data": {"devices": [{"path": "/dev/sda1"}]},
            }
        )
        self.assertEqual(len(self.ctrl.bootsel_devices), 1)

        self.ctrl.handle_sse_event(
            {
                "seq": 15,
                "type": "flash_progress",
                "board_id": None,
                "ts_ms": 2300,
                "data": {"progress": 50, "message": "Writing UF2"},
            }
        )
        self.assertTrue(any("50%" in n.text and "Writing UF2" in n.text for n in self.ctrl.notices))

        # vault_locked clears contacts and transcript for b1
        self.ctrl.handle_sse_event(
            {
                "seq": 16,
                "type": "vault_locked",
                "board_id": "b1",
                "ts_ms": 2400,
                "data": {},
            }
        )
        self.assertEqual(self.ctrl.contacts, [])
        self.assertEqual([k for k in self.ctrl.transcript if k[0] == "b1"], [])
        self.assertFalse(self.ctrl.status["unlocked"])


class TestPlainModeAndSseStream(unittest.TestCase):
    def test_run_chat_plain_end_to_end(self) -> None:
        client = FakeChatApiClient()
        client.sse_events = [
            {
                "seq": 1,
                "type": "received",
                "board_id": "b1",
                "ts_ms": 1700000300000,
                "data": {"contact_id": 1, "text": "incoming sse hello"},
            }
        ]
        ctrl = ChatCliController(client)
        ctrl.bootstrap()

        stdin = io.StringIO(
            "/lock\n"
            "/unlock\n"
            "/to bob\n"
            "plaintext message\n"
            "/power 14 --confirm-power\n"
            "/quit\n"
        )
        stdout = io.StringIO()
        pins = iter(["123456"])
        run_chat_plain(
            ctrl,
            client,
            stdin=stdin,
            stdout=stdout,
            getpass_fn=lambda _prompt: next(pins),
            start_sse=True,
        )
        output = stdout.getvalue()
        self.assertIn("AEGIS-LoRa Chat (--plain)", output)
        self.assertIn("Locked alice", output)
        self.assertIn("Unlocked alice", output)
        self.assertIn("me -> bob [Delivered]: plaintext message", output)
        self.assertIn("TX power set to +14 dBm", output)
        self.assertIn("bob -> me: incoming sse hello", output)

    def test_iter_sse_events_parses_chunked_sse_frames(self) -> None:
        raw_stream = io.BytesIO(
            b": keepalive\n\n"
            b"id: 7\n"
            b"event: received\n"
            b'data: {"seq":7,"type":"received","board_id":"b1","data":{"contact_id":1,"text":"sse-raw"}}\n\n'
        )

        class _FakeResp:
            status = 200
            reason = "OK"

            def readline(self) -> bytes:
                return raw_stream.readline()

        class _FakeConn:
            def request(self, *_a, **_kw) -> None:
                pass

            def getresponse(self) -> _FakeResp:
                return _FakeResp()

            def close(self) -> None:
                pass

        class _FakeClient:
            _base_prefix = ""
            _token = "tok"

            def _open_conn(self, timeout_s: float = 15.0) -> _FakeConn:
                return _FakeConn()

        events = list(iter_sse_events(_FakeClient(), since=0))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["seq"], 7)
        self.assertEqual(events[0]["data"]["text"], "sse-raw")

    def test_curses_tui_split_pane_and_hidden_pin_masking(self) -> None:
        client = FakeChatApiClient()
        ctrl = ChatCliController(client)
        ctrl.bootstrap()
        ctrl.bootsel_devices = [{"path": "/dev/sda1"}]

        # Key sequence: Tab (select peer), "/unlock\n", "123456\n", "/quit\n"
        key_codes: list[int] = [9]
        for ch in "/unlock\n123456\n/quit\n":
            key_codes.append(ord(ch))
        key_iter = iter(key_codes)
        drawn_lines: list[tuple[int, int, str]] = []

        class _FakeStdscr:
            def keypad(self, _flag: bool) -> None:
                pass

            def timeout(self, _ms: int) -> None:
                pass

            def getmaxyx(self) -> tuple[int, int]:
                return (24, 100)

            def erase(self) -> None:
                pass

            def addch(self, _y: int, _x: int, _ch: int) -> None:
                pass

            def addnstr(self, y: int, x: int, text: str, _n: int, _attr: int = 0) -> None:
                drawn_lines.append((y, x, text))

            def move(self, _y: int, _x: int) -> None:
                pass

            def refresh(self) -> None:
                pass

            def getch(self) -> int:
                return next(key_iter, 3)

        fake_curses = mock.MagicMock()
        fake_curses.has_colors.return_value = False
        fake_curses.ACS_VLINE = ord("|")
        fake_curses.A_REVERSE = 1
        fake_curses.A_BOLD = 2
        fake_curses.A_DIM = 4
        fake_curses.A_NORMAL = 0
        fake_curses.KEY_ENTER = 343
        fake_curses.KEY_PPAGE = 339
        fake_curses.KEY_NPAGE = 338
        fake_curses.KEY_UP = 259
        fake_curses.KEY_DOWN = 258
        fake_curses.KEY_BACKSPACE = 263
        fake_curses.error = RuntimeError

        with mock.patch("aegis_host.chat_cli.curses", fake_curses):
            _curses_chat_main(_FakeStdscr(), ctrl, client)

        self.assertFalse(ctrl.running)
        self.assertEqual(ctrl.active_contact_id, 1)
        # Ensure hidden PIN asterisks were drawn and raw PIN was never drawn to screen
        all_drawn = "\n".join(t for _y, _x, t in drawn_lines)
        self.assertIn("Vault PIN: ******", all_drawn)
        self.assertNotIn("123456", all_drawn)
        self.assertIn("BOARDS", all_drawn)
        self.assertIn("PEERS", all_drawn)
        self.assertIn("USB BOOTSEL", all_drawn)

    def test_curses_tui_contact_3pane_help_modal_and_single_pane_toggle(self) -> None:
        client = FakeChatApiClient()
        ctrl = ChatCliController(client)
        ctrl.bootstrap()

        # Sequence: Ctrl+K (help overlay), Esc (close overlay), Ctrl+S (single-pane), "/quit\n"
        key_codes: list[int] = [11, 27, 19]
        for ch in "/quit\n":
            key_codes.append(ord(ch))
        key_iter = iter(key_codes)
        drawn_lines: list[tuple[int, int, str]] = []

        class _FakeStdscr:
            def keypad(self, _flag: bool) -> None:
                pass

            def timeout(self, _ms: int) -> None:
                pass

            def getmaxyx(self) -> tuple[int, int]:
                return (30, 120)

            def erase(self) -> None:
                pass

            def addch(self, _y: int, _x: int, _ch: int) -> None:
                pass

            def addnstr(self, y: int, x: int, text: str, _n: int, _attr: int = 0) -> None:
                drawn_lines.append((y, x, text))

            def move(self, _y: int, _x: int) -> None:
                pass

            def refresh(self) -> None:
                pass

            def getch(self) -> int:
                return next(key_iter, 3)

        fake_curses = mock.MagicMock()
        fake_curses.has_colors.return_value = False
        fake_curses.A_REVERSE = 1
        fake_curses.A_BOLD = 2
        fake_curses.A_DIM = 4
        fake_curses.A_NORMAL = 0
        fake_curses.KEY_ENTER = 343
        fake_curses.KEY_PPAGE = 339
        fake_curses.KEY_NPAGE = 338
        fake_curses.KEY_UP = 259
        fake_curses.KEY_DOWN = 258
        fake_curses.KEY_LEFT = 260
        fake_curses.KEY_RIGHT = 261
        fake_curses.KEY_F2 = 266
        fake_curses.KEY_BACKSPACE = 263
        fake_curses.error = RuntimeError

        with mock.patch("aegis_host.chat_cli.curses", fake_curses):
            _curses_chat_main(_FakeStdscr(), ctrl, client)

        self.assertFalse(ctrl.running)
        all_drawn = "\n".join(t for _y, _x, t in drawn_lines)
        self.assertIn("AEGIS 3P", all_drawn)
        self.assertIn("AEGIS Commands & TUI Keys", all_drawn)
        self.assertIn("AEGIS 1P", all_drawn)
        self.assertIn("TELEMETRY", all_drawn)


if __name__ == "__main__":
    unittest.main()
