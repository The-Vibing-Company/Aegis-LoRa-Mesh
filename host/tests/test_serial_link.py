"""Tests for serial port discovery, lock contention, JSON RPC, and missing pyserial."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host import serial_link
from aegis_host.serial_link import (
    MAX_REPLY_BYTES,
    MAX_REQUEST_BYTES,
    FrameTooLargeError,
    PortBusyError,
    PortLock,
    ProtocolError,
    SerialDependencyError,
    SerialLink,
    discover_ports,
)


class TestSerialLink(unittest.TestCase):
    def test_discover_ports_prefers_by_id_and_deduplicates_ttyacm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "dev"
            by_id_dir = dev_dir / "serial" / "by-id"
            dev_dir.mkdir()
            by_id_dir.mkdir(parents=True)

            acm0 = dev_dir / "ttyACM0"
            acm1 = dev_dir / "ttyACM1"
            acm0.write_text("", encoding="utf-8")
            acm1.write_text("", encoding="utf-8")
            (by_id_dir / "usb-Raspberry_Pi_Pico_2_W_AAA-if00").symlink_to(acm0)

            ports = discover_ports(by_id_dir=by_id_dir, dev_dir=dev_dir)
            self.assertEqual(len(ports), 2)
            self.assertEqual(ports[0].by_id, "usb-Raspberry_Pi_Pico_2_W_AAA-if00")
            self.assertEqual(ports[0].realpath, os.path.realpath(acm0))
            self.assertIsNone(ports[1].by_id)
            self.assertEqual(ports[1].path, str(acm1))

    def test_exclusive_port_lock_raises_port_busy_until_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock1 = PortLock("/dev/ttyACM0", lock_dir=lock_dir).acquire()
            try:
                with self.assertRaises(PortBusyError) as ctx:
                    PortLock("/dev/ttyACM0", lock_dir=lock_dir).acquire()
                self.assertEqual(ctx.exception.code, "PORT_BUSY")
            finally:
                lock1.release()

            # Re-acquiring after release succeeds
            with PortLock("/dev/ttyACM0", lock_dir=lock_dir) as lock2:
                self.assertTrue(lock2.lock_path.exists())

    def test_interleaved_events_and_monotonic_ids_over_pipe(self) -> None:
        # Host -> Device pipe, Device -> Host pipe
        h2d_r, h2d_w = os.pipe()
        d2h_r, d2h_w = os.pipe()
        received_callbacks: list[dict] = []

        def fake_device() -> None:
            with os.fdopen(h2d_r, "rb") as rx, os.fdopen(d2h_w, "wb") as tx:
                req1 = json.loads(rx.readline().decode("utf-8"))
                # Send interleaved unsolicited events before replying to req1
                tx.write(b'{"event":"rf_status","tx_power_dbm":2}\n')
                tx.write(b'{"event":"msg_rx","from":"bob","text":"hello"}\n')
                tx.write(
                    json.dumps({"id": req1["id"], "ok": True, "locked": True}).encode("utf-8")
                    + b"\n"
                )
                tx.flush()

                req2 = json.loads(rx.readline().decode("utf-8"))
                tx.write(
                    json.dumps({"id": req2["id"], "ok": True, "cmd": req2["cmd"]}).encode("utf-8")
                    + b"\n"
                )
                tx.flush()

        thread = threading.Thread(target=fake_device, daemon=True)
        thread.start()

        with (
            os.fdopen(d2h_r, "rb", buffering=0) as host_rx,
            os.fdopen(h2d_w, "wb", buffering=0) as host_tx,
            SerialLink.from_streams(
                host_rx,
                host_tx,
                default_timeout_s=2.0,
                on_event=received_callbacks.append,
            ) as link,
        ):
            r1 = link.request("status")
            self.assertEqual(r1["id"], 1)
            self.assertTrue(r1["locked"])
            self.assertEqual(len(link.events), 2)
            self.assertEqual(len(received_callbacks), 2)
            self.assertEqual(link.events[0]["event"], "rf_status")
            self.assertEqual(link.events[1]["text"], "hello")

            r2 = link.request("lock")
            self.assertEqual(r2["id"], 2)
            self.assertEqual(r2["cmd"], "lock")

        thread.join(timeout=2.0)

    def test_enforces_request_and_reply_frame_limits(self) -> None:
        rx = io.BytesIO(b"")
        tx = io.BytesIO()
        with SerialLink.from_streams(rx, tx) as link:
            with self.assertRaises(FrameTooLargeError):
                link.request("send", text="A" * MAX_REQUEST_BYTES)

        oversized_reply = (
            json.dumps({"id": 1, "ok": True, "pad": "B" * (MAX_REPLY_BYTES + 10)}).encode("utf-8")
            + b"\n"
        )
        rx2 = io.BytesIO(oversized_reply)
        tx2 = io.BytesIO()
        with SerialLink.from_streams(rx2, tx2) as link2:
            with self.assertRaises(FrameTooLargeError):
                link2.request("status")

    def test_stale_late_reply_is_discarded_after_host_timeout(self) -> None:
        # Simulate: request id=1 timed out host-side; its late reply arrives before id=2's reply.
        rx = io.BytesIO(
            b'{"id":1,"ok":true,"result":{"status":"UNCONFIRMED"}}\n'
            b'{"id":2,"ok":true,"result":{"unlocked":true}}\n'
        )
        tx = io.BytesIO()
        with SerialLink.from_streams(rx, tx) as link:
            link.next_request_id()  # consume id=1 (the timed-out request)
            reply = link.request("status")
            self.assertEqual(reply["id"], 2)
            self.assertTrue(reply["result"]["unlocked"])

        rx2 = io.BytesIO(b'{"id":7,"ok":true}\n')
        with SerialLink.from_streams(rx2, io.BytesIO()) as link2:
            with self.assertRaises(ProtocolError):
                link2.request("status")

    def test_invalid_json_raises_protocol_error(self) -> None:
        rx = io.BytesIO(b"{not-valid-json\n")
        tx = io.BytesIO()
        with SerialLink.from_streams(rx, tx) as link:
            with self.assertRaises(ProtocolError):
                link.request("status")

    def test_missing_pyserial_and_termios_only_errors_when_opening_real_serial_port(self) -> None:
        with (
            mock.patch.object(serial_link, "serial", None),
            mock.patch.object(serial_link, "termios", None),
        ):
            with self.assertRaises(SerialDependencyError):
                SerialLink.open_serial("/dev/ttyACM0")

    def test_posix_serial_transport_pty_roundtrip(self) -> None:
        if serial_link.termios is None:
            self.skipTest("termios unavailable")
        master_fd, slave_fd = os.openpty()
        slave_path = os.ttyname(slave_fd)
        done = threading.Event()

        def fake_pty_device() -> None:
            with os.fdopen(master_fd, "r+b", buffering=0) as pty_stream:
                raw_req = pty_stream.readline()
                req = json.loads(raw_req.decode("utf-8"))
                pty_stream.write(b'{"event":"rf_status","tx_power_dbm":2}\n')
                pty_stream.write(
                    json.dumps({"id": req["id"], "ok": True, "fw_version": "0.2.0"}).encode(
                        "utf-8"
                    )
                    + b"\n"
                )
                pty_stream.flush()
                done.wait(timeout=2.0)

        thread = threading.Thread(target=fake_pty_device, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with (
                    mock.patch.object(serial_link, "serial", None),
                    SerialLink.open_serial(
                        slave_path,
                        lock_dir=Path(tmp) / "locks",
                        timeout_s=2.0,
                    ) as link,
                ):
                    reply = link.request("status")
                    self.assertTrue(reply["ok"])
                    self.assertEqual(reply["fw_version"], "0.2.0")
                    self.assertEqual(len(link.events), 1)
                    self.assertEqual(link.events[0]["event"], "rf_status")
        finally:
            done.set()
            os.close(slave_fd)
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
