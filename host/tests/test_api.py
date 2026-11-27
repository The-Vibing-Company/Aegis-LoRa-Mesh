"""Tests for AegisNode, AegisApiServer (Unix Domain Socket + Bearer auth), and AegisApiClient."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote
from unittest import mock

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.api import AegisApiClient, AegisApiError, AegisNode
from aegis_host.api_server import AegisApiServer, BoardRegistry
from aegis_host.flasher import BootselDevice, BundledImage
from aegis_host.serial_link import SerialLink


def _pipe_mock_board(
    board_name: str,
    *,
    emit_rx_on_send: bool = False,
) -> tuple[SerialLink, threading.Thread, list[dict]]:
    h2d_r, h2d_w = os.pipe()
    d2h_r, d2h_w = os.pipe()
    seen: list[dict] = []
    state = {
        "provisioned": False,
        "unlocked": False,
        "label": board_name,
        "rf_enabled": False,
        "tx_power_dbm": 2,
        "rf_mode": "fixed",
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
                        "label": state["label"],
                        "provisioned": state["provisioned"],
                        "unlocked": state["unlocked"],
                        "radio_available": True,
                        "radio_version": 18,
                        "rf_enabled": state["rf_enabled"],
                        "tx_power_dbm": state["tx_power_dbm"],
                        "rf_mode": state["rf_mode"],
                    }
                elif cmd == "provision":
                    state["provisioned"] = True
                    state["unlocked"] = True
                    state["label"] = req.get("label", state["label"])
                    resp["result"] = {"provisioned": True, "unlocked": True}
                elif cmd == "lock":
                    state["unlocked"] = False
                    resp["result"] = {"unlocked": False}
                elif cmd == "unlock":
                    state["unlocked"] = True
                    resp["result"] = {"unlocked": True, "contacts_count": 1}
                elif cmd == "panic_wipe":
                    state["provisioned"] = False
                    state["unlocked"] = False
                    resp["result"] = {"wiped": True}
                elif cmd == "rf_config_set":
                    if "tx_power_dbm" in req:
                        state["tx_power_dbm"] = req["tx_power_dbm"]
                    if "rf_mode" in req:
                        state["rf_mode"] = req["rf_mode"]
                    resp["result"] = {
                        "tx_power_dbm": state["tx_power_dbm"],
                        "rf_mode": state["rf_mode"],
                    }
                elif cmd == "rf_enable":
                    state["rf_enabled"] = bool(req.get("enabled", False))
                    resp["result"] = {"rf_enabled": state["rf_enabled"]}
                elif cmd == "pair_offer":
                    resp["result"] = {"record": "AEGIS1:" + ("A" * 1710)}
                elif cmd == "pair_respond":
                    resp["result"] = {
                        "response": "AEGIS1:" + ("R" * 100),
                        "confirm": "AEGIS1:" + ("B" * 100),
                        "fingerprint": "feedface",
                        "sas_words": ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"],
                    }
                elif cmd == "pair_import_response":
                    resp["result"] = {
                        "confirm": "AEGIS1:" + ("C" * 100),
                        "fingerprint": "feedface",
                        "sas_words": ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"],
                    }
                elif cmd == "pair_confirm":
                    resp["result"] = {
                        "contact_id": 2,
                        "fingerprint": "feedface",
                        "sas_words": ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"],
                    }
                elif cmd == "pair_abort":
                    resp["result"] = {"aborted": True}
                elif cmd == "time_sync":
                    resp["result"] = {"unix_ms": req.get("unix_ms", 0)}
                elif cmd == "reboot_bootsel":
                    resp["result"] = {"rebooting": "bootsel"}
                elif cmd == "send":
                    if emit_rx_on_send:
                        ev = {"event": "received", "contact_id": 1, "n": 1, "epoch": 0, "text": req["text"]}
                        tx.write((json.dumps(ev) + "\n").encode("utf-8"))
                    resp["result"] = {"status": "ACKNOWLEDGED", "n": 1, "epoch": 0}
                elif cmd == "contacts":
                    resp["result"] = {"contacts": [{"contact_id": 1, "pubkey_fp": "deadbeef"}]}

                tx.write((json.dumps(resp) + "\n").encode("utf-8"))
                tx.flush()

    t = threading.Thread(target=responder, daemon=True)
    t.start()
    link = SerialLink.from_streams(
        os.fdopen(d2h_r, "rb", buffering=0),
        os.fdopen(h2d_w, "wb", buffering=0),
        close_streams=True,
    )
    return link, t, seen


class TestApiAndServer(unittest.TestCase):
    def test_aegis_node_direct_wrapper_and_guards(self) -> None:
        link, thr, _seen = _pipe_mock_board("direct", emit_rx_on_send=True)
        node = AegisNode(link)
        try:
            st = node.status()
            self.assertEqual(st["label"], "direct")
            self.assertFalse(st["unlocked"])

            node.provision("direct", "123456")
            self.assertTrue(node.status()["unlocked"])

            with self.assertRaises(AegisApiError) as ctx_pwr:
                node.rf_config(tx_power_dbm=14, confirm_power=False)
            self.assertEqual(ctx_pwr.exception.code, "ANTENNA_POWER_WARNING")

            node.rf_config(tx_power_dbm=14, confirm_power=True, rf_mode="fhss")
            self.assertEqual(node.status()["tx_power_dbm"], 14)

            with self.assertRaises(AegisApiError) as ctx_wipe:
                node.panic_wipe(confirm=False)
            self.assertEqual(ctx_wipe.exception.code, "CONFIRM_REQUIRED")

            tx = node.send(1, "hello-direct")
            self.assertEqual(tx["status"], "ACKNOWLEDGED")
            ev = node.poll_events(timeout_s=0.1)
            self.assertEqual(ev[0]["text"], "hello-direct")
        finally:
            node.close()
            thr.join(timeout=2.0)

    def test_uds_api_server_auth_guards_events_and_tcp_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_alice, thr_alice, _ = _pipe_mock_board("alice", emit_rx_on_send=True)
            link_bob, thr_bob, _ = _pipe_mock_board("bob", emit_rx_on_send=False)

            registry = BoardRegistry()
            registry.add_board("alice_id", link_alice, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")
            registry.add_board("bob_id", link_bob, port="/dev/ttyACM2", realpath="/dev/ttyACM2", label="bob")

            # Non-loopback TCP bind must be refused outright.
            with self.assertRaises(ValueError):
                AegisApiServer(
                    registry,
                    socket_path=None,
                    tcp_bind=("0.0.0.0", 0),
                    token_file=tok_path,
                )

            server = AegisApiServer(
                registry,
                socket_path=sock_path,
                token_file=tok_path,
            )
            server.start()
            try:
                sock_mode = stat.S_IMODE(os.stat(sock_path).st_mode)
                tok_mode = stat.S_IMODE(os.stat(tok_path).st_mode)
                self.assertEqual(sock_mode, 0o600)
                self.assertEqual(tok_mode, 0o600)

                unauth = AegisApiClient(socket_path=sock_path, token="wrong-token", token_file=None)
                health = unauth.health()
                self.assertTrue(health["ok"])
                self.assertEqual(health["boards"], 2)

                with self.assertRaises(AegisApiError) as ctx_unauth:
                    unauth.list_boards()
                self.assertEqual(ctx_unauth.exception.status_code, 401)
                self.assertEqual(ctx_unauth.exception.code, "UNAUTHORIZED")

                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                boards = client.list_boards()["boards"]
                self.assertEqual([b["board_id"] for b in boards], ["alice_id", "bob_id"])

                # Address by board_id, label, or 0-based index.
                self.assertEqual(client.status("alice")["radio_version"], 18)
                self.assertEqual(client.status("1")["label"], "bob")

                prov = client.provision("alice_id", label="alice", pin="123456")
                self.assertTrue(prov["provisioned"])

                offer = client.pair_offer("alice_id")
                self.assertTrue(offer["record"].startswith("AEGIS1:"))

                # TX power guard and panic-wipe confirmation enforced server-side.
                with self.assertRaises(AegisApiError) as ctx_power:
                    client.rf_config("alice_id", tx_power_dbm=14, confirm_power=False)
                self.assertEqual(ctx_power.exception.status_code, 400)
                self.assertEqual(ctx_power.exception.code, "ANTENNA_POWER_WARNING")

                cfg = client.rf_config("alice_id", tx_power_dbm=14, confirm_power=True)
                self.assertEqual(cfg["tx_power_dbm"], 14)

                with self.assertRaises(AegisApiError) as ctx_wipe:
                    client.panic_wipe("alice_id", confirm=False)
                self.assertEqual(ctx_wipe.exception.status_code, 400)

                # Send triggers interleaved event captured into RAM ring buffer.
                send_res = client.send("alice_id", 1, "mesh-over-api")
                self.assertEqual(send_res["status"], "ACKNOWLEDGED")

                evs = client.events("alice_id", since=0, wait=1.0)
                self.assertEqual(len(evs["events"]), 1)
                self.assertEqual(evs["events"][0]["text"], "mesh-over-api")

                # Locking a board clears its buffered plaintext events from daemon RAM.
                client.lock("alice_id")
                evs_after_lock = client.events("alice_id", since=0, wait=0.0)
                self.assertEqual(evs_after_lock["events"], [])

                client.unlock("alice_id", "123456")
                self.assertTrue(client.status("alice_id")["unlocked"])
            finally:
                server.shutdown()
                registry.close_all()
                thr_alice.join(timeout=2.0)
                thr_bob.join(timeout=2.0)

            self.assertFalse(sock_path.exists())

    def test_messages_aliases_and_clear_on_lock_and_panic_wipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_alice, thr_alice, _ = _pipe_mock_board("alice", emit_rx_on_send=True)
            registry = BoardRegistry()
            registry.add_board("alice_id", link_alice, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")

            server = AegisApiServer(
                registry,
                socket_path=sock_path,
                token_file=tok_path,
                auto_hotplug=False,
            )
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                client.provision("alice_id", label="alice", pin="123456")

                res = client.send("alice_id", 1, "secret-msg")
                self.assertEqual(res["status"], "ACKNOWLEDGED")

                msgs = client.messages("alice_id")["messages"]
                self.assertEqual(len(msgs), 2)
                tx_msgs = [m for m in msgs if m["direction"] == "tx"]
                rx_msgs = [m for m in msgs if m["direction"] == "rx"]
                self.assertEqual(len(tx_msgs), 1)
                self.assertEqual(tx_msgs[0]["status"], "ACKNOWLEDGED")
                self.assertEqual(tx_msgs[0]["text"], "secret-msg")
                self.assertEqual(len(rx_msgs), 1)
                self.assertEqual(rx_msgs[0]["status"], "received")

                # Contact filter
                self.assertEqual(len(client.messages("alice_id", contact_id=1)["messages"]), 2)
                self.assertEqual(client.messages("alice_id", contact_id=99)["messages"], [])

                # Alias via PATCH SDK + POST route
                alias_res = client.set_contact_alias("alice_id", 1, "BobField")
                self.assertEqual(alias_res, {"contact_id": 1, "alias": "BobField"})
                contacts = client.contacts("alice_id")["contacts"]
                self.assertEqual(contacts[0]["alias"], "BobField")

                post_alias = client.request("POST", "/v1/boards/alice_id/contacts/1/alias", {"alias": "BobPost"})
                self.assertEqual(post_alias["result"]["alias"], "BobPost")
                self.assertEqual(client.contacts("alice_id")["contacts"][0]["alias"], "BobPost")

                # DELETE messages clears transcript while preserving alias
                cleared = client.clear_messages("alice_id")
                self.assertTrue(cleared["cleared"])
                self.assertEqual(client.messages("alice_id")["messages"], [])
                self.assertEqual(client.contacts("alice_id")["contacts"][0]["alias"], "BobPost")

                # Lock clears BOTH messages AND aliases (plus events)
                client.send("alice_id", 1, "before-lock")
                self.assertTrue(len(client.messages("alice_id")["messages"]) > 0)
                client.lock("alice_id")
                self.assertEqual(client.messages("alice_id")["messages"], [])
                self.assertEqual(client.contacts("alice_id")["contacts"][0]["alias"], "")
                self.assertEqual(client.events("alice_id", since=0, wait=0.0)["events"], [])

                # Panic-wipe also clears messages and aliases
                client.unlock("alice_id", "123456")
                client.set_contact_alias("alice_id", 1, "TempAlias")
                client.send("alice_id", 1, "before-wipe")
                client.panic_wipe("alice_id", confirm=True)
                self.assertEqual(client.messages("alice_id")["messages"], [])
                self.assertEqual(client.contacts("alice_id")["contacts"][0]["alias"], "")
            finally:
                server.shutdown()
                registry.close_all()
                thr_alice.join(timeout=2.0)

    def test_pair_local_and_time_sync_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_a, thr_a, seen_a = _pipe_mock_board("alice")
            link_b, thr_b, seen_b = _pipe_mock_board("bob")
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
                sync_res = client.time_sync_all(unix_ms=1700000000123)
                self.assertTrue(sync_res["ok"])
                self.assertEqual(sync_res["unix_ms"], 1700000000123)
                self.assertEqual(sync_res["synced"], ["alice_id", "bob_id"])
                self.assertEqual(sync_res["errors"], {})
                self.assertTrue(any(r["cmd"] == "time_sync" and r["unix_ms"] == 1700000000123 for r in seen_a))
                self.assertTrue(any(r["cmd"] == "time_sync" and r["unix_ms"] == 1700000000123 for r in seen_b))

                pair_res = client.pair_local(
                    "alice_id",
                    "bob_id",
                    alias_a="BobNode",
                    alias_b="AliceNode",
                )
                self.assertTrue(pair_res["ok"])
                self.assertEqual(pair_res["board_a"], "alice_id")
                self.assertEqual(pair_res["board_b"], "bob_id")
                self.assertEqual(pair_res["contact_id_a"], 2)
                self.assertEqual(pair_res["contact_id_b"], 2)
                self.assertEqual(pair_res["fingerprint"], "feedface")
                self.assertEqual(len(pair_res["sas_words"]), 6)
                self.assertEqual(registry.resolve("alice_id").get_alias(2), "BobNode")
                self.assertEqual(registry.resolve("bob_id").get_alias(2), "AliceNode")
            finally:
                server.shutdown()
                registry.close_all()
                thr_a.join(timeout=2.0)
                thr_b.join(timeout=2.0)

    def test_sse_stream_auth_replay_live_and_clean_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_a, thr_a, _ = _pipe_mock_board("alice", emit_rx_on_send=True)
            link_b, thr_b, _ = _pipe_mock_board("bob", emit_rx_on_send=False)
            registry = BoardRegistry()
            registry.add_board("alice_id", link_a, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")
            registry.add_board("bob_id", link_b, port="/dev/ttyACM1", realpath="/dev/ttyACM1", label="bob")

            server = AegisApiServer(
                registry,
                socket_path=sock_path,
                tcp_bind=("127.0.0.1", 0),
                token_file=tok_path,
                auto_hotplug=False,
            )
            server.start()
            try:
                assert server.tcp_port is not None
                base_url = f"http://127.0.0.1:{server.tcp_port}"
                uds_client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                tcp_client = AegisApiClient(base_url=base_url, socket_path=None, token_file=tok_path)

                # Unauthorized stream fails with 401
                bad_client = AegisApiClient(base_url=base_url, socket_path=None, token="bad", token_file=None)
                with self.assertRaises(AegisApiError) as ctx_unauth:
                    next(bad_client.iter_stream())
                self.assertEqual(ctx_unauth.exception.status_code, 401)

                # Pre-publish an event before connecting -> replay via ?since=0
                uds_client.set_contact_alias("alice_id", 1, "PreAlias")
                uds_client.set_contact_alias("bob_id", 1, "BobAlias")

                # Stream filtered to alice_id using ?token= query param over TCP
                conn = http.client.HTTPConnection("127.0.0.1", server.tcp_port, timeout=5.0)
                conn.request("GET", f"/v1/boards/alice_id/stream?since=0&token={server.token}")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.getheader("Content-Type", "").startswith("text/event-stream"))
                line_id = resp.readline().decode("utf-8").strip()
                line_ev = resp.readline().decode("utf-8").strip()
                line_data = resp.readline().decode("utf-8").strip()
                _blank = resp.readline()
                self.assertTrue(line_id.startswith("id: "))
                self.assertEqual(line_ev, "event: alias_updated")
                ev_payload = json.loads(line_data.removeprefix("data: "))
                self.assertEqual(ev_payload["board_id"], "alice_id")
                conn.close()

                # iter_stream() over UDS receives replay + live events
                received_events: list[dict] = []
                stream_ready = threading.Event()

                def _consume_uds_stream() -> None:
                    stream = uds_client.iter_stream(since=0)
                    try:
                        stream_ready.set()
                        for ev in stream:
                            received_events.append(ev)
                            if any(
                                e.get("type") == "message_recorded"
                                and e.get("data", {}).get("text") == "sse-live"
                                and e.get("data", {}).get("status") == "ACKNOWLEDGED"
                                for e in received_events
                            ):
                                break
                    finally:
                        stream.close()

                reader = threading.Thread(target=_consume_uds_stream, daemon=True)
                reader.start()
                stream_ready.wait(timeout=2.0)
                time.sleep(0.05)
                tcp_client.send("alice_id", 1, "sse-live")
                reader.join(timeout=3.0)
                self.assertFalse(reader.is_alive())
                self.assertTrue(
                    any(e["type"] == "message_recorded" and e["data"].get("text") == "sse-live" for e in received_events)
                )

                # Active blocking SSE connection must NOT hang server.shutdown()
                active_stream = tcp_client.iter_stream(since=1000)
                stuck_thr = threading.Thread(target=lambda: list(active_stream), daemon=True)
                stuck_thr.start()
                time.sleep(0.05)

                t0 = time.monotonic()
                server.shutdown()
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.0)
                stuck_thr.join(timeout=2.0)
                self.assertFalse(stuck_thr.is_alive())
            finally:
                server.shutdown()
                registry.close_all()
                thr_a.join(timeout=2.0)
                thr_b.join(timeout=2.0)

    def test_flash_status_and_mocked_flash_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"

            link_a, thr_a, seen_a = _pipe_mock_board("alice")
            registry = BoardRegistry()
            registry.add_board("alice_id", link_a, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="alice")

            server = AegisApiServer(
                registry,
                socket_path=sock_path,
                token_file=tok_path,
                auto_hotplug=False,
            )
            server._post_flash_wait_s = 0.01
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                fake_img = BundledImage(name="radio", filename="aegis-radio.uf2", sha256="aa" * 32, size_bytes=1024)
                fake_dev = BootselDevice(
                    serial="E0C90001",
                    device_path="/dev/sdb1",
                    mountpoint="/media/u/RP2350",
                    platform="Linux",
                )

                with (
                    mock.patch("aegis_host.api_server.list_bundled_images", return_value=[fake_img]),
                    mock.patch("aegis_host.api_server.discover_bootsel_devices", return_value=[fake_dev]),
                ):
                    st = client.flash_status()
                    self.assertTrue(st["ok"])
                    self.assertEqual(st["images"][0]["name"], "radio")
                    self.assertEqual(st["bootsel_devices"][0]["serial"], "E0C90001")
                    self.assertEqual(client.health()["bootsel_count"], 1)

                def _fake_flash_all(image: str = "radio", **kwargs: object) -> dict:
                    cb = kwargs.get("on_progress")
                    if callable(cb):
                        cb("E0C90001", "writing", "Writing UF2")
                        cb("E0C90001", "done", "Flashed")
                    return {
                        "image": image,
                        "filename": "aegis-radio.uf2",
                        "sha256": "aa" * 32,
                        "dry_run": False,
                        "flashed": [{"serial": "E0C90001", "flashed": True, "rebooted": True}],
                        "failed": [],
                    }

                with (
                    mock.patch("aegis_host.api_server.discover_bootsel_devices", return_value=[fake_dev]),
                    mock.patch("aegis_host.api_server.flash_all", side_effect=_fake_flash_all),
                    mock.patch.object(registry, "open_ports", return_value=[]),
                ):
                    res = client.flash(image="radio", upgrade_boards=["alice_id"])

                self.assertTrue(res["ok"])
                self.assertEqual(res["image"], "radio")
                self.assertEqual(len(res["flashed"]), 1)
                self.assertTrue(any(r["cmd"] == "reboot_bootsel" for r in seen_a))
                bus_events, _ = server.event_bus.events_since(0)
                self.assertTrue(any(ev["type"] == "flash_progress" for ev in bus_events))
                self.assertTrue(any(ev["type"] == "boards_changed" for ev in bus_events))
            finally:
                server.shutdown()
                registry.close_all()
                thr_a.join(timeout=2.0)

    def test_static_web_serving_csp_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tok_path = tmp_dir / "api.token"
            web_dir = tmp_dir / "web"
            web_dir.mkdir()
            (web_dir / "index.html").write_text("<html><body>AEGIS</body></html>", encoding="utf-8")
            (web_dir / "app.js").write_text("console.log('aegis');", encoding="utf-8")
            (web_dir / "styles.css").write_text("body { color: #0f0; }", encoding="utf-8")
            (web_dir / "logo.svg").write_text("<svg></svg>", encoding="utf-8")

            registry = BoardRegistry()
            server = AegisApiServer(
                registry,
                socket_path=None,
                tcp_bind=("127.0.0.1", 0),
                token_file=tok_path,
                web_dir=web_dir,
                auto_hotplug=False,
            )
            server.start()
            try:
                assert server.tcp_port is not None
                conn = http.client.HTTPConnection("127.0.0.1", server.tcp_port, timeout=5.0)

                for req_path, expected_ctype in [
                    ("/", "text/html"),
                    ("/boards/alice", "text/html"),  # SPA fallback
                    ("/app.js", "application/javascript"),
                    ("/styles.css", "text/css"),
                    ("/logo.svg", "image/svg+xml"),
                ]:
                    conn.request("GET", req_path)
                    resp = conn.getresponse()
                    _ = resp.read()
                    self.assertEqual(resp.status, 200, msg=req_path)
                    self.assertIn(expected_ctype, resp.getheader("Content-Type", ""))
                    self.assertIn("default-src 'self'", resp.getheader("Content-Security-Policy", ""))
                    self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")

                # Missing file with extension returns 404
                conn.request("GET", "/missing.js")
                resp_missing = conn.getresponse()
                _ = resp_missing.read()
                self.assertEqual(resp_missing.status, 404)

                # Directory traversal attempts rejected
                for bad_path in ("/../../etc/passwd", "/" + quote("../secret")):
                    conn.request("GET", bad_path)
                    resp_bad = conn.getresponse()
                    _ = resp_bad.read()
                    self.assertEqual(resp_bad.status, 403, msg=bad_path)

                # /v1/* still protected by Bearer auth
                conn.request("GET", "/v1/boards")
                resp_api = conn.getresponse()
                _ = resp_api.read()
                self.assertEqual(resp_api.status, 401)
                conn.close()
            finally:
                server.shutdown()
                registry.close_all()

    def test_custom_board_naming_persistence_and_long_provision_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"
            link, thr, seen = _pipe_mock_board("hw-alice")
            registry = BoardRegistry()
            registry.add_board("board_1", link, port="/dev/ttyACM0", realpath="/dev/ttyACM0", label="hw-alice")
            server = AegisApiServer(registry, socket_path=sock_path, token_file=tok_path, auto_hotplug=False)
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                renamed = client.rename_board("board_1", "Rooftop Relay North")
                self.assertEqual(renamed["label"], "Rooftop Relay North")
                self.assertEqual(renamed["firmware_label"], "hw-alice")

                # Status preserves the custom name even though firmware reports hw-alice
                st = client.status("board_1")
                self.assertEqual(st["label"], "Rooftop Relay North")
                self.assertEqual(st["firmware_label"], "hw-alice")

                # Persisted on disk with 0600 permissions
                names_file = tmp_dir / "board_names.json"
                self.assertTrue(names_file.is_file())
                self.assertEqual(stat.S_IMODE(names_file.stat().st_mode), 0o600)

                # Reject names > 32 chars
                with self.assertRaises(AegisApiError) as ctx:
                    client.rename_board("board_1", "X" * 33)
                self.assertEqual(ctx.exception.status_code, 400)

                # Reset back to firmware label with empty name
                reset = client.rename_board("board_1", "")
                self.assertEqual(reset["label"], "hw-alice")

                # Provisioning with a >16-byte label sends <=16 bytes to firmware and saves full name
                long_name = "Emergency Command Station 01"
                prov = client.provision("board_1", label=long_name, pin="1234")
                self.assertEqual(prov["label"], long_name)
                prov_req = next(r for r in seen if r["cmd"] == "provision")
                self.assertLessEqual(len(prov_req["label"].encode("utf-8")), 16)
            finally:
                server.shutdown()
                registry.close_all()
                thr.join(timeout=2.0)

            # New BoardRegistry loading board_names.json picks up persisted full name automatically
            link2, thr2, _ = _pipe_mock_board("Emergency Comman")
            try:
                reg2 = BoardRegistry(names_path=tmp_dir / "board_names.json")
                board2 = reg2.add_board("board_1", link2, port="/dev/ttyACM3", realpath="/dev/ttyACM3", label="Emergency Comman")
                self.assertEqual(board2.label, "Emergency Command Station 01")
            finally:
                reg2.close_all()
                thr2.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
