"""Tests for CLI safety guards and TUI StationController commands."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.__main__ import main as cli_main
from aegis_host.serial_link import SerialLink
from aegis_host.tui import (
    ANTENNA_POWER_WARNING,
    BoardState,
    StationController,
    validate_tx_power,
)


def _pipe_board(label: str) -> tuple[BoardState, threading.Thread, list[dict]]:
    h2d_r, h2d_w = os.pipe()
    d2h_r, d2h_w = os.pipe()
    seen_cmds: list[dict] = []

    def responder() -> None:
        with os.fdopen(h2d_r, "rb") as rx, os.fdopen(d2h_w, "wb") as tx:
            while True:
                line = rx.readline()
                if not line:
                    break
                req = json.loads(line.decode("utf-8"))
                seen_cmds.append(req)
                cmd = req["cmd"]
                resp: dict = {"id": req["id"], "ok": True, "label": label}
                if cmd == "status":
                    resp.update(
                        {
                            "locked": True,
                            "rf_enabled": False,
                            "tx_power_dbm": 2,
                            "rf_mode": "fixed",
                            "cover_traffic": False,
                        }
                    )
                elif cmd == "unlock":
                    resp["locked"] = False
                elif cmd == "lock":
                    resp["locked"] = True
                elif cmd == "rf_config_set":
                    for k in ("tx_power_dbm", "rf_mode", "cover_traffic"):
                        if k in req:
                            resp[k] = req[k]
                elif cmd == "rf_enable":
                    resp["rf_enabled"] = req.get("enabled", False)
                elif cmd == "send":
                    resp["status"] = "Sending..."
                elif cmd == "reboot_bootsel":
                    resp["rebooting"] = "bootsel"
                elif cmd == "reboot":
                    resp["rebooting"] = "normal"
                tx.write((json.dumps(resp) + "\n").encode("utf-8"))
                tx.flush()

    t = threading.Thread(target=responder, daemon=True)
    t.start()
    link = SerialLink.from_streams(
        os.fdopen(d2h_r, "rb", buffering=0),
        os.fdopen(h2d_w, "wb", buffering=0),
        close_streams=True,
    )
    return BoardState(label=label, port=f"/dev/{label}", link=link), t, seen_cmds


class TestCliAndTui(unittest.TestCase):
    def test_tx_power_guard_requires_confirm_above_2_dbm(self) -> None:
        self.assertIsNone(validate_tx_power(2, confirm_power=False))
        warn = validate_tx_power(10, confirm_power=False)
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertIn("Verify 915 MHz antenna is soldered/attached", warn)
        self.assertIsNone(validate_tx_power(10, confirm_power=True))
        self.assertIsNotNone(validate_tx_power(21, confirm_power=True))

    def test_cli_rf_rejects_high_power_without_confirm_power(self) -> None:
        stderr = io.StringIO()
        with unittest.mock.patch("sys.stderr", stderr):
            rc = cli_main(["rf", "--power", "14"])
        self.assertEqual(rc, 2)
        self.assertIn(ANTENNA_POWER_WARNING, stderr.getvalue())

    def test_cli_uf2_convert_and_verify(self) -> None:
        payload = b"AEGIS-UF2-CLI"
        data_off = 52 + 32
        ehdr = struct.pack(
            "<16sHHIIIIIHHHHHH",
            b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
            2,
            40,
            1,
            0x10000000,
            52,
            0,
            0x05000000,
            52,
            32,
            1,
            0,
            0,
            0,
        )
        phdr = struct.pack(
            "<IIIIIIII",
            1,
            data_off,
            0x10000000,
            0x10000000,
            len(payload),
            len(payload),
            5,
            4,
        )
        elf = ehdr + phdr + payload
        with tempfile.TemporaryDirectory() as tmp:
            elf_path = Path(tmp) / "app.elf"
            uf2_path = Path(tmp) / "app.uf2"
            elf_path.write_bytes(elf)
            stdout = io.StringIO()
            with unittest.mock.patch("sys.stdout", stdout):
                rc = cli_main(["--json", "uf2", str(elf_path), str(uf2_path)])
            self.assertEqual(rc, 0)
            info = json.loads(stdout.getvalue())
            self.assertEqual(info["num_blocks"], 2)
            self.assertTrue(info["has_e10_errata_block"])

            stdout2 = io.StringIO()
            with unittest.mock.patch("sys.stdout", stdout2):
                rc2 = cli_main(["--json", "uf2", "--verify-only", str(uf2_path)])
            self.assertEqual(rc2, 0)
            info2 = json.loads(stdout2.getvalue())
            self.assertEqual(info2["num_blocks"], 2)

    def test_cli_doctor_and_pair_sas(self) -> None:
        stdout = io.StringIO()
        with unittest.mock.patch("sys.stdout", stdout):
            rc = cli_main(["--json", "doctor"])
        self.assertEqual(rc, 0)
        report = json.loads(stdout.getvalue())
        self.assertIn("python", report)
        self.assertIn("pyserial_installed", report)

        stdout2 = io.StringIO()
        with unittest.mock.patch("sys.stdout", stdout2):
            rc2 = cli_main(
                ["pair", "sas", "acorn", "adobe", "agate", "alder", "amber", "anchor"]
            )
        self.assertEqual(rc2, 0)
        self.assertIn("1.ACORN", stdout2.getvalue())

    def test_tui_station_controller_commands(self) -> None:
        b0, t0, cmds0 = _pipe_board("alpha")
        b1, t1, _cmds1 = _pipe_board("bravo")
        ctrl = StationController([b0, b1])
        try:
            ctrl.refresh_all()
            self.assertTrue(b0.locked)

            # Unlock via hidden prompt state
            ctrl.execute_command("/unlock")
            self.assertTrue(ctrl.pin_prompt_pending)
            ctrl.unlock_active_with_pin("123456")
            self.assertFalse(b0.locked)
            self.assertFalse(ctrl.pin_prompt_pending)

            # /rf power > 2 blocked without --confirm-power
            out_blocked = ctrl.execute_command("/rf power 14")
            self.assertIn("Verify 915 MHz antenna", out_blocked)
            self.assertFalse(any(c["cmd"] == "rf_config_set" for c in cmds0))

            # /rf power 14 --confirm-power succeeds
            ctrl.execute_command("/rf power 14 --confirm-power")
            self.assertEqual(b0.tx_power_dbm, 14)

            ctrl.execute_command("/rf mode fhss")
            ctrl.execute_command("/rf cover on")
            self.assertEqual(b0.rf_mode, "fhss")
            self.assertTrue(b0.cover_traffic)

            # /to and /send
            ctrl.execute_command("/to bob")
            ctrl.execute_command("/send hello mesh")
            msgs = ctrl.history.list_messages(peer="bob")
            self.assertTrue(any(m.direction == "tx" and m.text == "hello mesh" for m in msgs))

            # /board switch, /lock, /panic-wipe, /quit
            ctrl.execute_command("/board 1")
            self.assertEqual(ctrl.active_board.label, "bravo")
            ctrl.execute_command("/board alpha")
            ctrl.execute_command("/lock")
            self.assertTrue(b0.locked)

            guard_msg = ctrl.execute_command("/panic-wipe")
            self.assertIn("CONFIRM", guard_msg)
            ctrl.execute_command("/panic-wipe CONFIRM")
            self.assertTrue(any(c["cmd"] == "panic_wipe" for c in cmds0))

            bootsel_msg = ctrl.execute_command("/bootsel")
            self.assertIn("BOOTSEL", bootsel_msg)
            self.assertTrue(any(c["cmd"] == "reboot_bootsel" for c in cmds0))

            reboot_msg = ctrl.execute_command("/reboot")
            self.assertIn("normal", reboot_msg)
            self.assertTrue(any(c["cmd"] == "reboot" for c in cmds0))

            ctrl.execute_command("/quit")
            self.assertFalse(ctrl.running)
        finally:
            b0.link.close()
            b1.link.close()
            t0.join(timeout=2.0)
            t1.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
