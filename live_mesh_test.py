#!/usr/bin/env python3
"""End-to-end live 3-node symmetric peer & blind-relay RF test for AEGIS-LoRa.

Verifies all 3 Raspberry Pi Pico 2 W + Adafruit RFM95W (SX1276) boards can act
identically as both endpoints AND blind relays:
  1. Radio probe on all 3 boards (SX1276 RegVersion == 0x12)
  2. Vault provision on all 3 boards (relay_while_locked=True) + lock/unlock test
  3. Full-mesh PQ pairing (ML-KEM-768 + X25519 + Ed25519): alice<->bob, bob<->charlie, alice<->charlie
  4. Fixed 915.0 MHz encrypted Double Ratchet TX/RX across all 6 directed paths + unlocked relay
  5. 50-channel Mesh-Keyed FHSS rotating every board as a locked blind relay (forwards >= 1 on all 3)
  6. Safe RF-off + lock shutdown summary
"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
HOST_DIR = REPO_ROOT / "host"
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

from aegis_host.pairing import decode_aegis1_record, format_sas_banner
from aegis_host.serial_link import CommandError, SerialLink, discover_ports
from aegis_host.tui import ANTENNA_POWER_WARNING, validate_tx_power

NODES = ("alice", "bob", "charlie")
PAIRS = (("alice", "bob"), ("bob", "charlie"), ("alice", "charlie"))


def _step(msg: str) -> None:
    print(f"\n==> {msg}")


def _pass(msg: str) -> None:
    print(f"  [PASS] {msg}")


def _res(reply: dict[str, Any]) -> dict[str, Any]:
    val = reply.get("result")
    return val if isinstance(val, dict) else reply


def _pubkey_fp_from_ed25519(ed25519_pub: bytes) -> str:
    return hashlib.sha256(b"AEGIS-ID-FP-v2" + ed25519_pub).hexdigest()[:16]


def _wait_received(
    link: SerialLink,
    expected_text: str,
    *,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    seen: list[dict[str, Any]] = []
    while True:
        while link.events:
            ev = link.events.popleft()
            seen.append(ev)
            if ev.get("event") == "received" and ev.get("text") == expected_text:
                return ev
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out waiting for received text {expected_text!r}; events={seen!r}"
            )
        for ev in link.poll_events(min(0.25, remaining)):
            seen.append(ev)
            if ev.get("event") == "received" and ev.get("text") == expected_text:
                return ev


def _drain_events(links: dict[str, SerialLink]) -> None:
    for link in links.values():
        while link.events:
            link.events.popleft()
        link.poll_events(0.02)
        while link.events:
            link.events.popleft()


def _pick_ports(explicit: list[str] | None) -> list[str]:
    if explicit:
        return explicit
    acm_ports = sorted(str(p) for p in Path("/dev").glob("ttyACM*"))
    if len(acm_ports) >= 3:
        return acm_ports[:3]
    discovered = [p.realpath for p in discover_ports()]
    if len(discovered) < 3:
        raise RuntimeError(
            f"Need 3 connected AEGIS boards, found {len(discovered)}: {discovered}"
        )
    return discovered[:3]


def _provision_or_unlock(
    link: SerialLink,
    *,
    name: str,
    pin: str,
    duress_pin: str,
    wipe_first: bool,
) -> None:
    st = _res(link.request("status", check_ok=True))
    if wipe_first and st.get("provisioned"):
        link.request("panic_wipe", confirm=True, check_ok=True, timeout_s=10.0)
        st = _res(link.request("status", check_ok=True))

    if st.get("provisioned"):
        if not st.get("unlocked"):
            try:
                link.request("unlock", pin=pin, check_ok=True, timeout_s=15.0)
            except CommandError as exc:
                raise RuntimeError(
                    f"Board {name} is already provisioned with a different PIN ({exc}); "
                    "re-run with --wipe-first to reset test vaults"
                ) from exc
        if not st.get("relay_while_locked"):
            link.request(
                "rf_config_set",
                relay_while_locked=True,
                check_ok=True,
                timeout_s=10.0,
            )
        _pass(f"{name}: existing vault unlocked cleanly (relay_while_locked=True)")
        return

    link.request(
        "provision",
        label=name,
        pin=pin,
        duress_pin=duress_pin,
        relay_while_locked=True,
        check_ok=True,
        timeout_s=15.0,
    )
    _pass(f"{name}: provisioned Argon2id + ChaCha20 vault (relay_while_locked=True)")


def _find_contact_id(link: SerialLink, peer_fp: str) -> int | None:
    contacts = _res(link.request("contacts", check_ok=True)).get("contacts", [])
    for entry in contacts:
        if entry.get("pubkey_fp") == peer_fp:
            return int(entry["contact_id"])
    return None


def _ensure_full_mesh_pairing(links: dict[str, SerialLink]) -> dict[tuple[str, str], int]:
    own_fp: dict[str, str] = {}
    for name in NODES:
        offer_res = _res(links[name].request("pair_offer", check_ok=True, timeout_s=15.0))
        rec = decode_aegis1_record(offer_res["record"])
        own_fp[name] = _pubkey_fp_from_ed25519(rec.fields["ed25519_pub"])
        links[name].request("pair_abort", check_ok=True)
    _pass(
        "identity fingerprints: "
        + ", ".join(f"{n}={own_fp[n]}" for n in NODES)
    )

    contact_ids: dict[tuple[str, str], int] = {}
    for a, b in PAIRS:
        cid_ab = _find_contact_id(links[a], own_fp[b])
        cid_ba = _find_contact_id(links[b], own_fp[a])
        if cid_ab is not None and cid_ba is not None:
            contact_ids[(a, b)] = cid_ab
            contact_ids[(b, a)] = cid_ba
            _pass(f"reused existing pair {a} (id={cid_ab}) <-> {b} (id={cid_ba})")
            continue

        replace_a = cid_ab is not None
        replace_b = cid_ba is not None
        offer_rec = _res(links[a].request("pair_offer", check_ok=True, timeout_s=15.0))["record"]
        resp_res = _res(
            links[b].request("pair_respond", record=offer_rec, check_ok=True, timeout_s=15.0)
        )
        imp_res = _res(
            links[a].request(
                "pair_import_response",
                record=resp_res["response"],
                check_ok=True,
                timeout_s=15.0,
            )
        )
        if (
            resp_res["fingerprint"] != imp_res["fingerprint"]
            or resp_res["sas_words"] != imp_res["sas_words"]
        ):
            raise AssertionError(f"SAS/fingerprint mismatch for {a} <-> {b}!")

        print(
            format_sas_banner(
                imp_res["sas_words"],
                fingerprint_hex=imp_res["fingerprint"],
                peer_label=f"{a} <-> {b}",
            )
        )
        a_done = _res(
            links[a].request(
                "pair_confirm",
                record=resp_res["confirm"],
                replace=replace_a,
                check_ok=True,
                timeout_s=15.0,
            )
        )
        b_done = _res(
            links[b].request(
                "pair_confirm",
                record=imp_res["confirm"],
                replace=replace_b,
                check_ok=True,
                timeout_s=15.0,
            )
        )
        contact_ids[(a, b)] = int(a_done["contact_id"])
        contact_ids[(b, a)] = int(b_done["contact_id"])
        _pass(
            f"paired {a} (id={contact_ids[(a, b)]}) <-> {b} (id={contact_ids[(b, a)]}) "
            f"fp={imp_res['fingerprint']}"
        )

    return contact_ids


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live 3-node symmetric peer + blind-relay AEGIS-LoRa hardware test"
    )
    parser.add_argument("--ports", nargs=3, metavar=("ALICE", "BOB", "CHARLIE"), help="Explicit serial ports")
    parser.add_argument("--power", type=int, default=2, help="TX power in dBm (+2..+20, default: 2)")
    parser.add_argument(
        "--confirm-power",
        action="store_true",
        help="Required confirmation that 915 MHz antennas are attached before > +2 dBm",
    )
    parser.add_argument("--preset", choices=["fast", "balanced", "long"], default="fast")
    parser.add_argument("--pin", default="123456", help="Test PIN (default: 123456)")
    parser.add_argument("--duress-pin", default="999999", help="Test duress PIN (default: 999999)")
    parser.add_argument(
        "--wipe-first",
        action="store_true",
        help="Run panic_wipe on already-provisioned boards before testing",
    )
    parser.add_argument(
        "--keep-unlocked",
        action="store_true",
        help="Leave boards unlocked at end (RF is still turned off)",
    )
    args = parser.parse_args(argv)

    power_err = validate_tx_power(args.power, confirm_power=args.confirm_power)
    if power_err is not None:
        print(f"Error: {power_err}", file=sys.stderr)
        return 2
    if args.power > 2:
        print(ANTENNA_POWER_WARNING)

    ports = _pick_ports(args.ports)
    links = {
        name: SerialLink.open_serial(port, timeout_s=15.0)
        for name, port in zip(NODES, ports, strict=True)
    }
    print("Using boards: " + ", ".join(f"{n}={p}" for n, p in zip(NODES, ports, strict=True)))

    try:
        _step("1/6 Probing firmware and SX1276 radios on all 3 boards")
        for name in NODES:
            link = links[name]
            st = _res(link.request("status", check_ok=True))
            if not st.get("radio_available") or st.get("radio_version") != 0x12:
                raise AssertionError(f"{name} radio probe failed: {st}")
            if st.get("rf_enabled"):
                link.request("rf_enable", enabled=False, check_ok=True)
            _pass(
                f"{name}: image={st['image']} radio=SX1276 (0x{st['radio_version']:02x}) "
                "rf_enabled=False"
            )

        _step("2/6 Provisioning all 3 vaults with symmetric relay_while_locked=True")
        for name in NODES:
            _provision_or_unlock(
                links[name],
                name=name,
                pin=args.pin,
                duress_pin=args.duress_pin,
                wipe_first=args.wipe_first,
            )

        links["alice"].request("lock", check_ok=True)
        try:
            links["alice"].request("contacts", check_ok=True)
        except CommandError as exc:
            if exc.error != "LOCKED":
                raise AssertionError(f"Expected LOCKED while locked, got {exc.error}") from exc
        else:
            raise AssertionError("contacts succeeded while vault was locked")
        links["alice"].request("unlock", pin=args.pin, check_ok=True, timeout_s=15.0)
        _pass("lock rejected privileged command (LOCKED) and unlock restored vault")

        _step("3/6 Full-mesh PQ pairing (alice <-> bob <-> charlie <-> alice)")
        contact_ids = _ensure_full_mesh_pairing(links)

        _step(f"4/6 Fixed 915.0 MHz full-mesh bidirectional test (+{args.power} dBm, {args.preset})")
        sync_ms = int(time.time() * 1000)
        for name in NODES:
            links[name].request("time_sync", unix_ms=sync_ms, check_ok=True)
            links[name].request(
                "rf_config_set",
                tx_power_dbm=args.power,
                preset=args.preset,
                rf_mode="fixed",
                cover_traffic=False,
                relay_while_locked=True,
                check_ok=True,
            )
            links[name].request("rf_enable", enabled=True, check_ok=True)
        _drain_events(links)

        tag_ts = int(time.time())
        for a, b in PAIRS:
            for sender, receiver in ((a, b), (b, a)):
                msg = f"AEGIS-MESH-{sender[0].upper()}2{receiver[0].upper()}-{tag_ts}"
                tx = _res(
                    links[sender].request(
                        "send",
                        contact_id=contact_ids[(sender, receiver)],
                        text=msg,
                        check_ok=True,
                        timeout_s=15.0,
                    )
                )
                rx = _wait_received(links[receiver], msg, timeout_s=12.0)
                _pass(f"{sender} -> {receiver} (Fixed): status={tx['status']} n={rx['n']}")
            time.sleep(0.45)

        _step("5/6 Rotating every board as a locked blind relay over 50-channel FHSS")
        for name in NODES:
            links[name].request("rf_enable", enabled=False, check_ok=True)

        mesh_key_hex = _res(links["alice"].request("mesh_rf_key_set", key_hex="generate", check_ok=True))[
            "key_hex"
        ]
        for name in ("bob", "charlie"):
            links[name].request("mesh_rf_key_set", key_hex=mesh_key_hex, check_ok=True)

        now_unix_ms = int(time.time() * 1000)
        for name in NODES:
            links[name].request("time_sync", unix_ms=now_unix_ms, check_ok=True)
            links[name].request(
                "rf_config_set",
                tx_power_dbm=args.power,
                preset=args.preset,
                rf_mode="fhss",
                cover_traffic=False,
                relay_while_locked=True,
                check_ok=True,
            )
            links[name].request("rf_enable", enabled=True, check_ok=True)
        _drain_events(links)

        rotations = [
            ("charlie", "alice", "bob"),
            ("alice", "bob", "charlie"),
            ("bob", "alice", "charlie"),
        ]
        for idx, (relay_name, sender, receiver) in enumerate(rotations, start=1):
            before_fwd = int(_res(links[relay_name].request("status", check_ok=True))["counters"]["forwards"])
            links[relay_name].request("lock", check_ok=True)
            locked_st = _res(links[relay_name].request("status", check_ok=True))
            if (
                locked_st["unlocked"]
                or not locked_st["rf_enabled"]
                or not locked_st["has_mesh_rf_key"]
                or locked_st["rf_mode"] != "fhss"
            ):
                raise AssertionError(f"Unexpected locked FHSS state on {relay_name}: {locked_st}")

            msg = f"AEGIS-FHSS-RELAY-{idx}-{int(time.time())}"
            tx = _res(
                links[sender].request(
                    "send",
                    contact_id=contact_ids[(sender, receiver)],
                    text=msg,
                    check_ok=True,
                    timeout_s=15.0,
                )
            )
            rx = _wait_received(links[receiver], msg, timeout_s=12.0)
            time.sleep(0.6)

            after_st = _res(links[relay_name].request("status", check_ok=True))
            after_fwd = int(after_st["counters"]["forwards"])
            delta_fwd = after_fwd - before_fwd
            if delta_fwd < 1:
                raise AssertionError(
                    f"Locked relay {relay_name} did not forward frames (before={before_fwd}, after={after_fwd})"
                )
            _pass(
                f"locked relay [{relay_name}] forwarded +{delta_fwd} frame(s) during "
                f"{sender} -> {receiver} FHSS (status={tx['status']}, n={rx['n']})"
            )

            links[relay_name].request("unlock", pin=args.pin, check_ok=True, timeout_s=15.0)
            links[relay_name].request("time_sync", unix_ms=int(time.time() * 1000), check_ok=True)
            _drain_events(links)

        _step("6/6 Safe shutdown & counter summary")
        for name in NODES:
            link = links[name]
            link.request("rf_enable", enabled=False, check_ok=True)
            if not args.keep_unlocked:
                link.request("lock", check_ok=True)
            st = _res(link.request("status", check_ok=True))
            print(f"  {name}: unlocked={st['unlocked']} rf_enabled={st['rf_enabled']} counters={st['counters']}")

        print("\nALL 3 BOARDS PASSED AS SYMMETRIC PEERS (ALICE/BOB/CHARLIE) AND BLIND LOCKED RELAYS.")
        return 0
    finally:
        for link in links.values():
            try:
                link.close()
            except Exception:
                pass


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
