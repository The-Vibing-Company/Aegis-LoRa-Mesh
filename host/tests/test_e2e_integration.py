"""End-to-end integration tests for normal-user workflows, resilience, and contracts."""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.api import AegisApiClient
from aegis_host.api_server import AegisApiServer, BoardRegistry
from aegis_host.chat_cli import ChatCliController, run_chat_plain
from aegis_host.pairing import encode_aegis1_record
from aegis_host.qr_term import encode_qr_matrix, render_qr_terminal
from aegis_host.serial_link import (
    DiscoveredPort,
    PortBusyError,
    SerialLink,
    default_state_dir,
    discover_ports,
)


def _mock_aegis_board(
    board_name: str,
    *,
    provisioned: bool = False,
    unlocked: bool = False,
) -> tuple[SerialLink, threading.Thread, list[dict]]:
    h2d_r, h2d_w = os.pipe()
    d2h_r, d2h_w = os.pipe()
    seen: list[dict] = []
    state: dict = {
        "provisioned": provisioned,
        "unlocked": unlocked,
        "label": board_name,
        "rf_enabled": False,
        "tx_power_dbm": 2,
        "rf_mode": "fixed",
        "preset": "fast",
        "contacts": [
            {"contact_id": 1, "pubkey_fp": "deadbeef00112233", "blocked": False, "ns": 0, "nr": 0},
        ],
    }

    def responder() -> None:
        with os.fdopen(h2d_r, "rb") as rx, os.fdopen(d2h_w, "wb") as tx:
            while True:
                line = rx.readline()
                if not line:
                    break
                req = json.loads(line.decode("utf-8"))
                seen.append(req)
                cmd = req["cmd"]
                resp: dict = {"id": req["id"], "ok": True, "result": {}}

                if cmd == "status":
                    resp["result"] = {
                        "board": "pico2w-rfm95w",
                        "firmware_version": "0.1.0",
                        "label": state["label"],
                        "provisioned": state["provisioned"],
                        "unlocked": state["unlocked"],
                        "radio_available": True,
                        "radio_version": 18,
                        "radio_dio0_ok": True,
                        "rf_enabled": state["rf_enabled"],
                        "tx_power_dbm": state["tx_power_dbm"],
                        "rf_mode": state["rf_mode"],
                        "preset": state["preset"],
                        "contacts_count": len(state["contacts"]) if state["unlocked"] else 0,
                    }
                elif cmd == "provision":
                    state["provisioned"] = True
                    state["unlocked"] = True
                    state["label"] = req.get("label", state["label"])
                    resp["result"] = {"provisioned": True, "unlocked": True, "label": state["label"]}
                elif cmd == "lock":
                    state["unlocked"] = False
                    resp["result"] = {"unlocked": False}
                elif cmd == "unlock":
                    state["unlocked"] = True
                    resp["result"] = {"unlocked": True, "contacts_count": len(state["contacts"])}
                elif cmd == "contacts":
                    resp["result"] = {"contacts": list(state["contacts"])}
                elif cmd == "rf_enable":
                    state["rf_enabled"] = bool(req.get("enabled", False))
                    resp["result"] = {"rf_enabled": state["rf_enabled"]}
                elif cmd == "time_sync":
                    resp["result"] = {"time_valid": True, "unix_seconds": int(req.get("unix_ms", 0)) // 1000}
                elif cmd == "pair_offer":
                    resp["result"] = {"record": "AEGIS1:" + ("A" * 100)}
                elif cmd == "pair_respond":
                    resp["result"] = {
                        "response": "AEGIS1:" + ("R" * 100),
                        "confirm": "AEGIS1:" + ("B" * 100),
                        "fingerprint": "cafebabe01020304",
                        "sas_words": ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"],
                    }
                elif cmd == "pair_import_response":
                    resp["result"] = {
                        "confirm": "AEGIS1:" + ("C" * 100),
                        "fingerprint": "cafebabe01020304",
                        "sas_words": ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"],
                    }
                elif cmd == "pair_confirm":
                    if not any(c["contact_id"] == 2 for c in state["contacts"]):
                        state["contacts"].append(
                            {"contact_id": 2, "pubkey_fp": "cafebabe01020304", "blocked": False, "ns": 0, "nr": 0}
                        )
                    resp["result"] = {
                        "contact_id": 2,
                        "fingerprint": "cafebabe01020304",
                        "sas_words": ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"],
                    }
                elif cmd == "send":
                    cid = int(req.get("contact_id", 1))
                    tx.write(
                        json.dumps(
                            {
                                "event": "received",
                                "contact_id": cid,
                                "n": 1,
                                "epoch": 0,
                                "text": f"echo:{req.get('text', '')}",
                            }
                        ).encode("utf-8")
                        + b"\n"
                    )
                    tx.flush()
                    resp["result"] = {"status": "ACKNOWLEDGED"}

                tx.write(json.dumps(resp).encode("utf-8") + b"\n")
                tx.flush()

    thr = threading.Thread(target=responder, daemon=True)
    thr.start()
    rx_s = os.fdopen(d2h_r, "rb", buffering=0)
    tx_s = os.fdopen(h2d_w, "wb", buffering=0)
    link = SerialLink.from_streams(rx_s, tx_s, default_timeout_s=5.0, close_streams=True)
    return link, thr, seen


class TestEndToEndIntegration(unittest.TestCase):
    def test_state_dir_and_darwin_usbmodem_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom-state"
            with mock.patch.dict(os.environ, {"AEGIS_STATE_DIR": str(custom)}, clear=False):
                self.assertEqual(default_state_dir(), custom)

            rt = Path(tmp) / "xdg"
            rt.mkdir()
            with mock.patch.dict(os.environ, {"AEGIS_STATE_DIR": "", "XDG_RUNTIME_DIR": str(rt)}, clear=False):
                self.assertEqual(default_state_dir(), rt / "aegis-lora")

            dev_dir = Path(tmp) / "dev"
            dev_dir.mkdir()
            (dev_dir / "cu.usbmodem14101").write_text("", encoding="utf-8")
            (dev_dir / "tty.usbmodem14101").write_text("", encoding="utf-8")
            with mock.patch("aegis_host.serial_link.platform.system", return_value="Darwin"):
                ports = discover_ports(by_id_dir=Path(tmp) / "missing_by_id", dev_dir=dev_dir)
            self.assertEqual([Path(p.path).name for p in ports], ["cu.usbmodem14101"])

    def test_open_ports_resilience_and_port_errors_over_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_ok, thr_ok, _ = _mock_aegis_board("alice", provisioned=True, unlocked=False)
            fake_ports = [
                DiscoveredPort(path="/dev/ttyACM0", realpath="/dev/ttyACM0", by_id=None),
                DiscoveredPort(path="/dev/ttyACM1", realpath="/dev/ttyACM1", by_id=None),
                DiscoveredPort(path="/dev/ttyACM2", realpath="/dev/ttyACM2", by_id=None),
                DiscoveredPort(path="/dev/ttyACM3", realpath="/dev/ttyACM3", by_id="usb-RPi_e0c91234-if00"),
            ]

            class _BadProbeLink:
                def request(self, cmd: str, **_kwargs: object) -> dict:
                    raise TimeoutError("not an aegis device")

                def close(self) -> None:
                    pass

            def _fake_open_serial(port: str, **_kwargs: object) -> SerialLink:
                if port == "/dev/ttyACM0":
                    raise PermissionError(errno.EACCES, "Permission denied", port)
                if port == "/dev/ttyACM1":
                    raise PortBusyError(f"PORT_BUSY: {port}")
                if port == "/dev/ttyACM2":
                    return _BadProbeLink()  # type: ignore[return-value]
                return link_ok

            registry = BoardRegistry()
            with (
                mock.patch("aegis_host.api_server.discover_ports", return_value=fake_ports),
                mock.patch("aegis_host.api_server.SerialLink.open_serial", side_effect=_fake_open_serial),
            ):
                boards = registry.open_ports(None)

            self.assertEqual([b["board_id"] for b in boards], ["e0c91234"])
            errs = registry.list_port_errors()
            self.assertEqual(len(errs), 3)
            self.assertIn("dialout", errs[0]["error"])
            self.assertIn("busy", errs[1]["error"].lower())
            self.assertIn("Skipped", errs[2]["error"])

            server = AegisApiServer(
                registry,
                socket_path=sock_path,
                token_file=tok_path,
                explicit_ports=None,
                auto_hotplug=False,
            )
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                listed = client.list_boards()
                self.assertEqual(len(listed["boards"]), 1)
                self.assertEqual(len(listed["port_errors"]), 3)
            finally:
                server.shutdown()
                registry.close_all()
                thr_ok.join(timeout=2.0)

    def test_per_contact_clear_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_a, thr_a, _ = _mock_aegis_board("alice", provisioned=True, unlocked=True)
            registry = BoardRegistry()
            registry.add_board("alice_id", link_a, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")
            server = AegisApiServer(registry, socket_path=sock_path, token_file=tok_path, auto_hotplug=False)
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                client.send("alice_id", 1, "msg-for-1")
                client.send("alice_id", 2, "msg-for-2")
                self.assertEqual(len(client.messages("alice_id", contact_id=1)["messages"]), 2)
                self.assertEqual(len(client.messages("alice_id", contact_id=2)["messages"]), 2)

                client.clear_messages("alice_id", contact_id=1)
                self.assertEqual(client.messages("alice_id", contact_id=1)["messages"], [])
                self.assertEqual(len(client.messages("alice_id", contact_id=2)["messages"]), 2)
            finally:
                server.shutdown()
                registry.close_all()
                thr_a.join(timeout=2.0)

    def test_full_plain_cli_against_real_daemon_and_sse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_a, thr_a, _ = _mock_aegis_board("alice", provisioned=False, unlocked=False)
            link_b, thr_b, _ = _mock_aegis_board("bob", provisioned=True, unlocked=True)

            registry = BoardRegistry()
            registry.add_board("alice_id", link_a, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")
            registry.add_board("bob_id", link_b, port="/dev/ttyACM1", realpath="/dev/ttyACM1", label="bob")

            server = AegisApiServer(
                registry,
                socket_path=sock_path,
                token_file=tok_path,
                auto_hotplug=False,
            )
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                ctrl = ChatCliController(client, initial_board="alice_id")
                ctrl.bootstrap()

                pins = iter(["secret123", "secret123", "", "secret123"])
                script = "\n".join(
                    [
                        "/provision alice",
                        "/lock",
                        "/unlock",
                        "/pair local bob_id",
                        "/to 2",
                        "/alias 2 BobPeer",
                        "/rf on",
                        "hello from integration test",
                        "/time-sync all",
                        "/flash radio --upgrade all --dry-run",
                        "/clear",
                        "/quit",
                    ]
                ) + "\n"

                stdin = io.StringIO(script)
                stdout = io.StringIO()
                with mock.patch("aegis_host.api_server.list_bundled_images", return_value=[]), mock.patch(
                    "aegis_host.api_server.discover_bootsel_devices", return_value=[]
                ), mock.patch(
                    "aegis_host.api_server.flash_all",
                    return_value={
                        "image": "radio",
                        "filename": "aegis-radio.uf2",
                        "sha256": "aa" * 32,
                        "dry_run": True,
                        "flashed": [],
                        "failed": [],
                    },
                ):
                    run_chat_plain(
                        ctrl,
                        client,
                        stdin=stdin,
                        stdout=stdout,
                        getpass_fn=lambda _prompt: next(pins),
                        start_sse=True,
                    )

                out = stdout.getvalue()
                self.assertIn("Provisioned alice", out)
                self.assertIn("Locked", out)
                self.assertIn("Unlocked", out)
                self.assertIn("1.ALPHA", out)
                self.assertIn("6.FOXTROT", out)
                self.assertIn("echo:hello from integration test", out)
                self.assertIn("Flash (radio, dry_run=True):", out)
                # /clear cleared contact 2's messages on the daemon too
                self.assertEqual(client.messages("alice_id", contact_id=2)["messages"], [])
            finally:
                server.shutdown()
                registry.close_all()
                thr_a.join(timeout=2.0)
                thr_b.join(timeout=2.0)

    def test_terminal_qr_encoder_and_cli_pair_qr(self) -> None:
        confirm_raw = bytes([0x03, 0x02]) + (b"\x11" * 32) + bytes([0x01]) + (b"\x22" * 32)
        confirm_rec = encode_aegis1_record(confirm_raw)
        mat_small = encode_qr_matrix(confirm_rec)
        self.assertGreaterEqual(len(mat_small), 33)
        rendered = render_qr_terminal(confirm_rec)
        self.assertIn("█", rendered)

        chunk_payload = "AEGIS-CHUNK:1/4:" + ("A" * 440)
        mat_large = encode_qr_matrix(chunk_payload)
        self.assertGreaterEqual(len(mat_large), 69)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"
            link_a, thr_a, _ = _mock_aegis_board("alice", provisioned=True, unlocked=True)
            registry = BoardRegistry()
            registry.add_board("alice_id", link_a, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")
            server = AegisApiServer(registry, socket_path=sock_path, token_file=tok_path, auto_hotplug=False)
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                ctrl = ChatCliController(client, initial_board="alice_id")
                ctrl.bootstrap()
                qr_out = ctrl.execute_line(f"/pair qr {confirm_rec}")
                self.assertIn("AEGIS1 Pairing QR", qr_out)
                self.assertIn("▀", qr_out)
                offer_qr_out = ctrl.execute_line("/pair offer --qr")
                self.assertIn("Pairing Offer QR", offer_qr_out)

                ren_out = ctrl.execute_line("/rename Field Beacon Alpha")
                self.assertIn("Renamed board alice_id to 'Field Beacon Alpha'", ren_out)
                self.assertEqual(ctrl.board_display_name("alice_id"), "Field Beacon Alpha")
                rst_out = ctrl.execute_line("/rename --reset")
                self.assertIn("Renamed board alice_id", rst_out)
                upd_out = ctrl.execute_line("/update status")
                self.assertIn("Self-update:", upd_out)
            finally:
                server.shutdown()
                registry.close_all()
                thr_a.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
