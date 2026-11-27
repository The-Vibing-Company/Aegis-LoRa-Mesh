"""Command-line interface (`aegis`) for AEGIS-LoRa host operations."""

from __future__ import annotations

import argparse
import getpass
from importlib import resources
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request
import webbrowser

from .api import DEFAULT_SOCKET_PATH, DEFAULT_TOKEN_PATH, AegisApiClient
from .api_server import AegisApiServer, BoardRegistry
from .chat_cli import (
    ChatCliController,
    ensure_daemon_running,
    run_chat_plain,
    run_chat_tui,
)
from .flasher import discover_bootsel_devices, flash_all
from .pairing import (
    chunk_aegis_string,
    decode_aegis1_record,
    export_aegis_file,
    export_pairing_carrier,
    format_sas_banner,
    import_aegis_file,
    qr_backends_available,
    read_qr_pngs,
)
from .serial_link import (
    DEFAULT_LOCK_DIR,
    DiscoveredPort,
    SerialLink,
    SerialLinkError,
    default_state_dir,
    discover_ports,
    serial as _pyserial_mod,
)
from .tui import (
    ANTENNA_POWER_WARNING,
    BoardState,
    StationController,
    prompt_hidden_pin,
    run_tui,
    validate_tx_power,
)
from .uf2 import Uf2Error, convert_elf_to_uf2, verify_uf2
from .updater import UpdateError, apply_ota_update, check_for_update, detect_install_info
from .vault_history import EncryptedVaultHistory, EphemeralHistory


def _resolve_port(explicit_port: str | None) -> str:
    if explicit_port:
        return explicit_port
    ports = discover_ports()
    if not ports:
        raise SerialLinkError("No serial ports found under /dev/serial/by-id/* or /dev/ttyACM*")
    if len(ports) > 1:
        names = ", ".join(p.path for p in ports)
        raise SerialLinkError(f"Multiple serial ports found ({names}); specify --port")
    return ports[0].path


def _print_result(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
    elif isinstance(data, dict):
        for key, val in data.items():
            print(f"{key}: {val}")
    else:
        print(data)


def _cmd_doctor(args: argparse.Namespace) -> int:
    ports = discover_ports()
    lock_dir = Path(DEFAULT_LOCK_DIR)
    lock_writable = False
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        probe = lock_dir / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        lock_writable = True
    except OSError:
        lock_writable = False

    report = {
        "python": platform.python_version(),
        "pyserial_installed": _pyserial_mod is not None,
        "qr_backends_installed": qr_backends_available(),
        "lock_dir": str(lock_dir),
        "lock_dir_writable": lock_writable,
        "discovered_ports": [p.path for p in ports],
    }
    _print_result(report, as_json=args.json)
    return 0


def _cmd_ports(args: argparse.Namespace) -> int:
    ports: list[DiscoveredPort] = discover_ports()
    if args.json:
        out: list[dict[str, Any]] = []
        for p in ports:
            entry: dict[str, Any] = {"path": p.path, "realpath": p.realpath, "by_id": p.by_id}
            if args.probe:
                try:
                    with SerialLink.open_serial(p.path, timeout_s=args.timeout) as link:
                        entry["status"] = link.request("status")
                except Exception as exc:
                    entry["probe_error"] = str(exc)
            out.append(entry)
        print(json.dumps(out, indent=2))
        return 0

    if not ports:
        print("No serial ports found.")
        return 0
    for p in ports:
        line = f"{p.path} -> {p.realpath}"
        if args.probe:
            try:
                with SerialLink.open_serial(p.path, timeout_s=args.timeout) as link:
                    st = link.request("status")
                    res = st.get("result") if isinstance(st.get("result"), dict) else st
                    locked = res.get("locked", not res["unlocked"] if "unlocked" in res else "?")
                    line += f" | label={res.get('label', '?')} locked={locked}"
            except Exception as exc:
                line += f" | probe_error={exc}"
        print(line)
    return 0


def _cmd_uf2(args: argparse.Namespace) -> int:
    try:
        if args.verify_only:
            raw = Path(args.elf_path).read_bytes()
            info = verify_uf2(raw, require_e10_errata=not args.no_e10)
        else:
            if not args.uf2_path:
                print("uf2_path is required unless --verify-only is set", file=sys.stderr)
                return 2
            info = convert_elf_to_uf2(
                args.elf_path,
                args.uf2_path,
                include_e10_errata=not args.no_e10,
            )
    except (OSError, Uf2Error) as exc:
        print(f"UF2 error: {exc}", file=sys.stderr)
        return 1

    payload = {
        "num_blocks": info.num_blocks,
        "has_e10_errata_block": info.has_e10_errata_block,
        "family_ids": [f"0x{fid:08X}" for fid in info.family_ids],
        "address_range": f"0x{info.min_target_addr:08X}..0x{info.max_target_addr:08X}",
        "payload_bytes": info.payload_bytes,
    }
    _print_result(payload, as_json=args.json)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("status")
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_provision(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    pin = args.pin or prompt_hidden_pin("New Vault PIN: ")
    if not pin:
        print("PIN cannot be empty", file=sys.stderr)
        return 2
    if not args.pin:
        confirm = prompt_hidden_pin("Confirm Vault PIN: ")
        if pin != confirm:
            print("PIN confirmation mismatch", file=sys.stderr)
            return 2

    duress_pin: str | None = args.duress_pin
    if args.ask_duress and duress_pin is None:
        duress_pin = prompt_hidden_pin("Duress PIN (optional, blank to skip): ") or None

    params: dict[str, Any] = {
        "label": args.label or "aegis-node",
        "pin": pin,
        "max_failed_unlocks": args.max_failed_unlocks,
    }
    if duress_pin:
        params["duress_pin"] = duress_pin
    if args.relay_while_locked:
        params["relay_while_locked"] = True

    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("provision", **params)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_unlock(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    pin = args.pin or prompt_hidden_pin("Vault PIN: ")
    if not pin:
        print("PIN cannot be empty", file=sys.stderr)
        return 2
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("unlock", pin=pin)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_lock(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("lock")
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_bootsel(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("reboot_bootsel")
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_reboot(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    op = "reboot_bootsel" if args.bootsel else "reboot"
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request(op)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_panic_wipe(args: argparse.Namespace) -> int:
    if not args.yes:
        ans = input("Type WIPE to permanently erase flash vault & zeroize RAM: ").strip()
        if ans != "WIPE":
            print("Aborted.")
            return 1
    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("panic_wipe", confirm=True)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_time_sync(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    unix_ms = args.unix_ms if args.unix_ms is not None else int(time.time() * 1000)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("time_sync", unix_ms=unix_ms)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_rf(args: argparse.Namespace) -> int:
    if args.power is not None:
        err = validate_tx_power(args.power, confirm_power=args.confirm_power)
        if err is not None:
            print(err, file=sys.stderr)
            return 2
        if args.power > 2:
            print(ANTENNA_POWER_WARNING, file=sys.stderr)

    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        results: dict[str, Any] = {}
        config_params: dict[str, Any] = {}
        if args.power is not None:
            config_params["tx_power_dbm"] = args.power
            if args.confirm_power:
                config_params["confirm_power"] = True
        if args.mode is not None:
            config_params["rf_mode"] = args.mode
        if args.preset is not None:
            config_params["modulation"] = args.preset
        if args.cover is not None:
            config_params["cover_traffic"] = args.cover == "on"

        if config_params:
            results["rf_config_set"] = link.request("rf_config_set", **config_params)

        if args.enable is not None:
            results["rf_enable"] = link.request("rf_enable", enabled=(args.enable == "on"))

        if not config_params and args.enable is None:
            results["status"] = link.request("status")

    _print_result(results, as_json=args.json)
    return 0


def _load_aegis_input(value: str) -> str:
    candidate = Path(value)
    if candidate.is_file():
        if candidate.suffix.lower() == ".png":
            return read_qr_pngs([candidate])
        return import_aegis_file(candidate)
    decode_aegis1_record(value)
    return value.strip()


def _cmd_pair(args: argparse.Namespace) -> int:
    action = args.pair_action
    if action == "inspect":
        aegis_str = _load_aegis_input(args.source)
        rec = decode_aegis1_record(aegis_str)
        info: dict[str, Any] = {
            "kind": rec.kind,
            "record_type": f"0x{rec.record_type:02x}",
            "version": rec.version,
            "byte_len": len(rec.raw),
            "text_len": len(aegis_str),
        }
        for k, v in rec.fields.items():
            if isinstance(v, bytes):
                info[k] = v[:16].hex() + ("..." if len(v) > 16 else "")
            else:
                info[k] = v
        _print_result(info, as_json=args.json)
        return 0

    if action == "chunks":
        aegis_str = _load_aegis_input(args.source)
        chunks = chunk_aegis_string(aegis_str, max_chunk_chars=args.max_chars)
        for ch in chunks:
            print(ch)
        return 0

    if action == "sas":
        banner = format_sas_banner(
            args.words,
            fingerprint_hex=args.fp,
            peer_label=args.peer,
        )
        print(banner)
        return 0

    if action == "import-qr":
        aegis_str = read_qr_pngs(args.png_paths)
        print(aegis_str)
        return 0

    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        if action == "offer":
            reply = link.request("pair_offer", peer=args.peer)
            res = reply.get("result") if isinstance(reply.get("result"), dict) else reply
            payload = res.get("record") or res.get("offer") or res.get("aegis")
            if isinstance(payload, str) and args.out:
                carrier = export_pairing_carrier(payload, args.out, prefer_qr=args.qr)
                reply["carrier"] = carrier
            _print_result(reply, as_json=args.json)
            return 0 if reply.get("ok", True) else 1

        if action == "respond":
            offer_str = _load_aegis_input(args.source)
            reply = link.request("pair_respond", record=offer_str, peer=args.peer)
            res = reply.get("result") if isinstance(reply.get("result"), dict) else reply
            if isinstance(res.get("sas_words"), list):
                print(
                    format_sas_banner(
                        res["sas_words"],
                        fingerprint_hex=res.get("fingerprint") or res.get("fingerprint_hex"),
                        peer_label=args.peer,
                    )
                )
            payload = res.get("response") or res.get("aegis")
            if isinstance(payload, str) and args.out:
                carrier = export_pairing_carrier(payload, args.out, prefer_qr=args.qr)
                reply["carrier"] = carrier
            _print_result(reply, as_json=args.json)
            return 0 if reply.get("ok", True) else 1

        if action == "confirm":
            record_str = _load_aegis_input(args.source)
            rec = decode_aegis1_record(record_str)
            rpc_op = "pair_import_response" if rec.kind == "response" else "pair_confirm"
            reply = link.request(rpc_op, record=record_str, peer=args.peer)
            res = reply.get("result") if isinstance(reply.get("result"), dict) else reply
            if isinstance(res.get("sas_words"), list):
                print(
                    format_sas_banner(
                        res["sas_words"],
                        fingerprint_hex=res.get("fingerprint") or res.get("fingerprint_hex"),
                        peer_label=args.peer,
                    )
                )
            payload = res.get("confirm") or res.get("aegis")
            if isinstance(payload, str) and args.out:
                carrier = export_pairing_carrier(payload, args.out, prefer_qr=args.qr)
                reply["carrier"] = carrier
            _print_result(reply, as_json=args.json)
            return 0 if reply.get("ok", True) else 1

    return 2


def _cmd_contacts(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("contacts")
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_mesh_key(args: argparse.Namespace) -> int:
    if not args.generate and not args.key_hex:
        print("Specify --generate or --key-hex <64-hex>", file=sys.stderr)
        return 2
    if args.generate and args.key_hex:
        print("Specify either --generate or --key-hex, not both", file=sys.stderr)
        return 2
    port = _resolve_port(args.port)
    key_val = "generate" if args.generate else args.key_hex
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        reply = link.request("mesh_rf_key_set", key_hex=key_val)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_send(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    send_kwargs: dict[str, Any] = {"text": args.text}
    if str(args.to).isdigit():
        send_kwargs["contact_id"] = int(args.to)
    else:
        send_kwargs["peer"] = args.to
    timeout_s = max(args.timeout, 15.0) if args.sub_timeout is None else args.timeout
    with SerialLink.open_serial(port, timeout_s=timeout_s) as link:
        reply = link.request("send", **send_kwargs)
    _print_result(reply, as_json=args.json)
    return 0 if reply.get("ok", True) else 1


def _cmd_listen(args: argparse.Namespace) -> int:
    port = _resolve_port(args.port)
    with SerialLink.open_serial(port, timeout_s=args.timeout) as link:
        try:
            while True:
                for ev in link.poll_events(0.25):
                    print(json.dumps(ev))
        except KeyboardInterrupt:
            return 0


def _default_web_config() -> tuple[str | None, bool]:
    parents = Path(__file__).resolve().parents
    if len(parents) > 2:
        repo_dist = parents[2] / "web" / "dist"
        if repo_dist.is_dir() and (repo_dist / "index.html").is_file():
            return str(repo_dist), False
    try:
        bundled = resources.files("aegis_host").joinpath("web_assets")
        if bundled.joinpath("index.html").is_file():
            return None, True
    except Exception:
        pass
    return None, False


def _open_app_window(url: str) -> bool:
    for browser in (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "brave-browser",
        "microsoft-edge",
    ):
        exe = shutil.which(browser)
        if exe:
            try:
                subprocess.Popen(
                    [exe, f"--app={url}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except OSError:
                continue
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def _cmd_serve(args: argparse.Namespace) -> int:
    tcp_bind: tuple[str, int] | None = None
    if args.tcp:
        if ":" not in args.tcp:
            print("--tcp must be HOST:PORT (e.g. 127.0.0.1:8765)", file=sys.stderr)
            return 2
        host, port_str = args.tcp.rsplit(":", 1)
        tcp_bind = (host, int(port_str))

    web_dir = getattr(args, "web_dir", None)
    serve_bundled = bool(getattr(args, "serve_bundled_web", False))
    if web_dir is None and not serve_bundled and tcp_bind is not None:
        web_dir, serve_bundled = _default_web_config()

    explicit_ports = list(args.ports) if args.ports is not None else None
    registry = BoardRegistry(timeout_s=max(args.timeout, 15.0))
    boards = registry.open_ports(explicit_ports)
    server = AegisApiServer(
        registry,
        socket_path=args.socket,
        tcp_bind=tcp_bind,
        token_file=args.token_file,
        explicit_ports=explicit_ports,
        web_dir=web_dir,
        serve_bundled_web=serve_bundled,
        auto_hotplug=not getattr(args, "no_hotplug", False),
    )
    server.start()
    print(f"AEGIS API listening on unix://{server.socket_path}")
    if server.tcp_bind is not None:
        print(f"Loopback TCP listener on http://{server.tcp_bind[0]}:{server.tcp_port}")
    print(f"Bearer token file: {server.token_file} (0600)")
    print(f"Attached boards ({len(boards)}): {[b['board_id'] for b in boards]}")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nShutting down AEGIS API server...")
    finally:
        server.shutdown()
        registry.close_all()
    return 0


def _cmd_chat(args: argparse.Namespace) -> int:
    web_dir, serve_bundled = _default_web_config()
    tcp_bind = getattr(args, "tcp", None)
    if tcp_bind is None and (web_dir is not None or serve_bundled):
        tcp_bind = "127.0.0.1:8765"

    if not getattr(args, "no_auto_start", False) and getattr(args, "url", None) is None:
        ensure_daemon_running(
            socket_path=args.socket,
            token_file=args.token_file,
            tcp_bind=tcp_bind,
            web_dir=web_dir,
            serve_bundled_web=serve_bundled,
        )

    if getattr(args, "url", None):
        client = AegisApiClient(socket_path=None, base_url=args.url, token_file=args.token_file)
    else:
        client = AegisApiClient(socket_path=args.socket, token_file=args.token_file)

    controller = ChatCliController(client, initial_board=getattr(args, "board", None))
    controller.bootstrap()
    use_plain = bool(getattr(args, "plain", False) or not sys.stdin.isatty() or not sys.stdout.isatty())
    if use_plain:
        run_chat_plain(controller, client)
    else:
        run_chat_tui(controller, client)
    return 0


def _cmd_app(args: argparse.Namespace) -> int:
    web_dir, serve_bundled = _default_web_config()
    if web_dir is None and not serve_bundled:
        print(
            "Solid 2.0 web bundle not found (build with ./scripts/build_bundle.sh or `cd web && npm run build`).",
            file=sys.stderr,
        )
        return 1

    tcp_bind = f"127.0.0.1:{args.app_port}"
    base_url = f"http://{tcp_bind}"

    tcp_healthy = False
    port_occupied = False
    try:
        with urllib.request.urlopen(f"{base_url}/v1/health", timeout=0.4) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                if isinstance(payload, dict) and payload.get("ok") is True and "boards" in payload:
                    tcp_healthy = True
                else:
                    port_occupied = True
            else:
                port_occupied = True
    except urllib.error.HTTPError:
        port_occupied = True
    except Exception:
        tcp_healthy = False

    if not tcp_healthy:
        if port_occupied:
            print(
                f"Port {args.app_port} on 127.0.0.1 is already in use by another application.\n"
                f"Re-run with a different port, e.g.: `--port {args.app_port + 1}`.",
                file=sys.stderr,
            )
            return 1
        # Check whether Unix socket daemon is already alive without TCP.
        uds_alive = False
        try:
            AegisApiClient(socket_path=args.socket, token_file=args.token_file, timeout_s=0.3).health()
            uds_alive = True
        except Exception:
            uds_alive = False

        if uds_alive:
            print(
                f"Existing `aegis serve` daemon is running on {args.socket} without HTTP on {tcp_bind}.\n"
                f"Restart `aegis serve` with `--tcp {tcp_bind}` (or stop it first and re-run `./aegis-app`).",
                file=sys.stderr,
            )
            return 1

        if args.foreground:
            srv_args = argparse.Namespace(
                socket=args.socket,
                token_file=args.token_file,
                tcp=tcp_bind,
                ports=None,
                web_dir=web_dir,
                serve_bundled_web=serve_bundled,
                no_hotplug=False,
                timeout=max(args.timeout, 15.0),
            )
            return _cmd_serve(srv_args)

        ensure_daemon_running(
            socket_path=args.socket,
            token_file=args.token_file,
            tcp_bind=tcp_bind,
            web_dir=web_dir,
            serve_bundled_web=serve_bundled,
        )

    tok_path = Path(args.token_file)
    token = tok_path.read_text(encoding="utf-8").strip() if tok_path.is_file() else ""
    url = f"{base_url}/#token={token}" if token else f"{base_url}/"
    print(f"AEGIS-LoRa Solid 2.0 App: {url}")
    if not args.no_open:
        _open_app_window(url)
    return 0


def _cmd_flash(args: argparse.Namespace) -> int:
    use_api = bool(args.via_api)
    if not use_api:
        try:
            AegisApiClient(socket_path=args.socket, token_file=args.token_file, timeout_s=0.4).health()
            use_api = True
        except Exception:
            use_api = False

    if use_api:
        client = AegisApiClient(socket_path=args.socket, token_file=args.token_file, timeout_s=45.0)
        result = client.flash(
            image=args.image,
            devices=args.device,
            upgrade_boards=(["all"] if args.upgrade_all else None),
            dry_run=args.dry_run,
        )
        _print_result(result, as_json=args.json)
        return 0 if not result.get("failed") else 1

    if args.upgrade_all and not args.dry_run:
        ports = discover_ports()
        for p in ports:
            try:
                with SerialLink.open_serial(p.path, timeout_s=5.0) as link:
                    link.request("reboot_bootsel")
            except Exception as exc:
                print(f"Warning: reboot_bootsel failed on {p.path}: {exc}", file=sys.stderr)
        if ports:
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if len(discover_bootsel_devices()) >= len(ports):
                    break
                time.sleep(0.25)

    def _cli_progress(serial: str, stage: str, detail: str) -> None:
        if not args.json:
            print(f"  [{serial}] {stage}: {detail}")

    result = flash_all(
        args.image,
        devices=args.device,
        dry_run=args.dry_run,
        on_progress=_cli_progress,
    )
    _print_result(result, as_json=args.json)
    if not result["flashed"] and not result["failed"]:
        if not args.json:
            print("No RP2350 BOOTSEL devices found. Hold BOOTSEL while plugging in a board.", file=sys.stderr)
        return 1
    return 0 if not result["failed"] else 1


def _cmd_update(args: argparse.Namespace) -> int:
    try:
        if args.check:
            report = check_for_update(repo=args.repo)
            _print_result(report, as_json=args.json)
            if not args.json:
                if report["update_available"]:
                    print(
                        f"\nUpdate available: v{report['current_version']} -> {report['tag']} ({report['release_url']})"
                    )
                else:
                    print(f"\nAlready on latest version (v{report['current_version']}).")
            return 0

        if not args.yes and not args.json and sys.stdin.isatty():
            preview = check_for_update(repo=args.repo)
            if not preview["update_available"] and not args.force:
                print(f"AEGIS-LoRa v{preview['current_version']} is already up to date (latest: {preview['tag']}).")
                return 0
            if not args.target and not preview["can_self_update"]:
                print(preview["update_hint"], file=sys.stderr)
                return 1
            ans = input(
                f"Download, verify SHA-256, and install {preview['tag']} to {args.target or preview['executable_path']}? [y/N]: "
            ).strip().lower()
            if ans not in ("y", "yes"):
                print("Update cancelled.")
                return 0

        def _cli_upd(stage: str, detail: str) -> None:
            if not args.json:
                print(f"  [{stage}] {detail}")

        result = apply_ota_update(
            repo=args.repo,
            target_path=args.target,
            force=bool(args.force),
            on_progress=_cli_upd,
        )
        _print_result(result, as_json=args.json)
        return 0
    except UpdateError as exc:
        if args.json:
            _print_result({"ok": False, "error": "UPDATE_ERROR", "detail": str(exc)}, as_json=True)
        else:
            print(f"Update error: {exc}", file=sys.stderr)
        return 1


def _cmd_tui(args: argparse.Namespace) -> int:
    if not args.direct and not args.ports and args.history == "ram":
        return _cmd_chat(args)

    port_paths = list(args.ports) if args.ports else [p.path for p in discover_ports()]
    if not port_paths:
        print("No serial ports found for TUI.", file=sys.stderr)
        return 1

    history: EphemeralHistory
    if args.history == "encrypted":
        passphrase = getpass.getpass("Encrypted history vault passphrase: ")
        history = EncryptedVaultHistory(args.history_file, passphrase)
    else:
        history = EphemeralHistory()

    links: list[SerialLink] = []
    boards: list[BoardState] = []
    try:
        for idx, path in enumerate(port_paths):
            link = SerialLink.open_serial(path, timeout_s=args.timeout)
            links.append(link)
            boards.append(BoardState(label=f"node-{idx}", port=path, link=link))
        controller = StationController(boards, history=history)
        run_tui(controller)
    finally:
        for link in links:
            link.close()
        history.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--port",
        dest="sub_port",
        default=None,
        help="Serial port path (/dev/serial/by-id/... or /dev/ttyACM*)",
    )
    sub_common.add_argument(
        "--timeout",
        dest="sub_timeout",
        type=float,
        default=None,
        help="Serial RPC timeout in seconds",
    )
    sub_common.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        help="Emit JSON output",
    )

    parser = argparse.ArgumentParser(
        prog="aegis",
        description="AEGIS-LoRa zero-key thin host CLI & station console",
    )
    from . import __version__

    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"aegis-lora {__version__}",
    )
    parser.add_argument(
        "--port",
        dest="top_port",
        default=None,
        help="Serial port path (/dev/serial/by-id/... or /dev/ttyACM*)",
    )
    parser.add_argument(
        "--timeout",
        dest="top_timeout",
        type=float,
        default=5.0,
        help="Serial RPC timeout in seconds",
    )
    parser.add_argument(
        "--json",
        dest="top_json",
        action="store_true",
        help="Emit JSON output",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", parents=[sub_common], help="Check Python environment, optional deps, and serial ports")

    p_ports = sub.add_parser("ports", parents=[sub_common], help="List discovered USB CDC serial ports")
    p_ports.add_argument("--probe", action="store_true", help="Query status on each port")

    p_uf2 = sub.add_parser("uf2", parents=[sub_common], help="Convert ELF32 ARM to RP2350 UF2 (with E10 errata block)")
    p_uf2.add_argument("elf_path", help="Input ELF32 ARM path (or UF2 path with --verify-only)")
    p_uf2.add_argument("uf2_path", nargs="?", help="Output UF2 path")
    p_uf2.add_argument("--verify-only", action="store_true", help="Verify an existing UF2 file")
    p_uf2.add_argument("--no-e10", action="store_true", help="Do not require/prepend E10 block")

    sub.add_parser("status", parents=[sub_common], help="Query board lock, RF, and contact status")

    p_prov = sub.add_parser("provision", parents=[sub_common], help="Initialize board vault PIN and identity")
    p_prov.add_argument("--pin", help="Vault PIN (omit to prompt securely)")
    p_prov.add_argument("--duress-pin", help="Optional duress wipe PIN")
    p_prov.add_argument("--ask-duress", action="store_true", help="Prompt interactively for duress PIN")
    p_prov.add_argument("--max-failed-unlocks", type=int, default=5)
    p_prov.add_argument("--label", help="Human-readable board label")
    p_prov.add_argument("--relay-while-locked", action="store_true")

    p_unlock = sub.add_parser("unlock", parents=[sub_common], help="Unlock board vault via hidden PIN prompt")
    p_unlock.add_argument("--pin", help="Vault PIN (omit to prompt securely)")

    sub.add_parser("lock", parents=[sub_common], help="Lock board vault and zeroize RAM keys")

    sub.add_parser("bootsel", parents=[sub_common], help="Lock board and reboot into RP2350 BOOTSEL USB drive")

    p_reboot = sub.add_parser("reboot", parents=[sub_common], help="Lock board and reset (optionally into BOOTSEL)")
    p_reboot.add_argument("--bootsel", action="store_true", help="Reboot into RP2350 BOOTSEL mode")

    p_wipe = sub.add_parser("panic-wipe", parents=[sub_common], help="Immediately wipe flash vault and zeroize RAM")
    p_wipe.add_argument("--yes", action="store_true", help="Skip interactive confirmation")

    p_ts = sub.add_parser("time-sync", parents=[sub_common], help="Sync board UTC clock for FHSS")
    p_ts.add_argument("--unix-ms", type=int, help="Explicit UTC milliseconds (default: host clock)")

    p_rf = sub.add_parser("rf", parents=[sub_common], help="Configure RF power (+2..+20 dBm), mode, preset, and cover traffic")
    p_rf.add_argument("--enable", choices=["on", "off"], help="Enable or disable radio TX/RX")
    p_rf.add_argument("--power", type=int, help="TX power in dBm (+2..+20)")
    p_rf.add_argument(
        "--confirm-power",
        action="store_true",
        help="Required confirmation that 915 MHz antenna is attached before setting > +2 dBm",
    )
    p_rf.add_argument("--mode", choices=["fixed", "fhss"], help="RF channel mode")
    p_rf.add_argument("--preset", choices=["fast", "balanced", "long"], help="LoRa modulation preset")
    p_rf.add_argument("--cover", choices=["on", "off"], help="Opt-in cover traffic")

    p_pair = sub.add_parser("pair", parents=[sub_common], help="In-person pairing carrier & SAS helpers")
    pair_sub = p_pair.add_subparsers(dest="pair_action", required=True)

    p_pair_offer = pair_sub.add_parser("offer", parents=[sub_common], help="Request pairing offer from board")
    p_pair_offer.add_argument("--peer", help="Local peer label")
    p_pair_offer.add_argument("--out", help="Export carrier path (.aegis or QR dir)")
    p_pair_offer.add_argument("--qr", action="store_true", help="Prefer QR PNGs if installed")

    p_pair_resp = pair_sub.add_parser("respond", parents=[sub_common], help="Feed offer to board and generate response")
    p_pair_resp.add_argument("source", help="AEGIS1:... string, .aegis file, or QR PNG")
    p_pair_resp.add_argument("--peer", help="Local peer label")
    p_pair_resp.add_argument("--out", help="Export carrier path")
    p_pair_resp.add_argument("--qr", action="store_true", help="Prefer QR PNGs if installed")

    p_pair_conf = pair_sub.add_parser("confirm", parents=[sub_common], help="Feed peer response/confirm to board")
    p_pair_conf.add_argument("source", help="AEGIS1:... string, .aegis file, or QR PNG")
    p_pair_conf.add_argument("--peer", help="Local peer label")
    p_pair_conf.add_argument("--out", help="Export carrier path")
    p_pair_conf.add_argument("--qr", action="store_true", help="Prefer QR PNGs if installed")

    p_pair_insp = pair_sub.add_parser("inspect", parents=[sub_common], help="Validate and inspect an AEGIS1 record")
    p_pair_insp.add_argument("source", help="AEGIS1:... string, .aegis file, or QR PNG")

    p_pair_chk = pair_sub.add_parser("chunks", parents=[sub_common], help="Split an AEGIS1 record into AEGIS-CHUNK frames")
    p_pair_chk.add_argument("source", help="AEGIS1:... string or .aegis file")
    p_pair_chk.add_argument("--max-chars", type=int, default=600)

    p_pair_sas = pair_sub.add_parser("sas", parents=[sub_common], help="Render a prominent 6-word SAS banner")
    p_pair_sas.add_argument("words", nargs=6, help="Six SAS words")
    p_pair_sas.add_argument("--fp", help="16-hex transcript fingerprint")
    p_pair_sas.add_argument("--peer", help="Peer label")

    p_pair_iqr = pair_sub.add_parser("import-qr", parents=[sub_common], help="Decode multi-part QR PNGs to AEGIS1 string")
    p_pair_iqr.add_argument("png_paths", nargs="+", help="QR PNG image path(s)")

    p_send = sub.add_parser("send", parents=[sub_common], help="Send an encrypted message to a paired peer")
    p_send.add_argument("--to", required=True, help="Peer label or ID")
    p_send.add_argument("--text", required=True, help="Message text")

    sub.add_parser("contacts", parents=[sub_common], help="List paired contacts on the unlocked board")

    p_mesh = sub.add_parser("mesh-key", parents=[sub_common], help="Generate or install 256-bit FHSS mesh RF key")
    p_mesh.add_argument("--generate", action="store_true", help="Generate a random key using board TRNG")
    p_mesh.add_argument("--key-hex", help="Install an explicit 64-hex-character mesh RF key")

    sub.add_parser("listen", parents=[sub_common], help="Stream live events from the connected board")

    p_tui = sub.add_parser("tui", parents=[sub_common], help="Launch multi-board split-pane TUI / chat room")
    p_tui.add_argument("--ports", nargs="*", help="Explicit serial ports (implies direct mode)")
    p_tui.add_argument("--history", choices=["ram", "encrypted"], default="ram")
    p_tui.add_argument("--history-file", default=str(default_state_dir() / "history.aegis-history"))
    p_tui.add_argument("--direct", action="store_true", help="Use legacy direct serial TUI instead of API daemon")
    p_tui.add_argument("--socket", default=str(DEFAULT_SOCKET_PATH), help="Unix socket path")
    p_tui.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Bearer token path")
    p_tui.add_argument("--plain", action="store_true", help="Plain line-mode chat instead of curses")

    p_chat = sub.add_parser("chat", parents=[sub_common], help="Open fast API-backed terminal chat room")
    p_chat.add_argument("--socket", default=str(DEFAULT_SOCKET_PATH), help="Unix socket path")
    p_chat.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Bearer token path")
    p_chat.add_argument("--tcp", default=None, help="Loopback TCP HOST:PORT if starting daemon")
    p_chat.add_argument("--url", default=None, help="Explicit API base URL")
    p_chat.add_argument("--board", default=None, help="Initial board reference")
    p_chat.add_argument("--plain", action="store_true", help="Use line-mode fallback instead of curses")
    p_chat.add_argument("--no-auto-start", action="store_true", help="Do not auto-spawn daemon")

    p_app = sub.add_parser("app", help="Launch Solid 2.0 desktop/web app via local daemon")
    p_app.add_argument("--port", "--http-port", dest="app_port", type=int, default=8765, help="Loopback HTTP port (default: 8765)")
    p_app.add_argument("--socket", default=str(DEFAULT_SOCKET_PATH), help="Unix socket path")
    p_app.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Bearer token path")
    p_app.add_argument("--timeout", dest="sub_timeout", type=float, default=None, help="Startup timeout in seconds")
    p_app.add_argument("--json", dest="sub_json", action="store_true", help="Emit JSON output")
    p_app.add_argument("--no-open", action="store_true", help="Print URL without opening browser window")
    p_app.add_argument("--foreground", action="store_true", help="Run daemon in foreground instead of detaching")

    p_flash = sub.add_parser("flash", parents=[sub_common], help="Flash connected Pico 2 W boards with bundled UF2 firmware")
    p_flash.add_argument("--image", choices=["radio", "bench"], default="radio", help="Bundled firmware image")
    p_flash.add_argument("--device", action="append", default=None, help="Specific BOOTSEL device/mountpoint")
    p_flash.add_argument("--upgrade-all", action="store_true", help="Reboot running boards to BOOTSEL and flash")
    p_flash.add_argument("--dry-run", action="store_true", help="Verify bundled UF2 & list targets without writing")
    p_flash.add_argument("--via-api", action="store_true", help="Route flash command through running daemon")
    p_flash.add_argument("--socket", default=str(DEFAULT_SOCKET_PATH), help="Unix socket path")
    p_flash.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Bearer token path")

    p_upd = sub.add_parser("update", parents=[sub_common], help="Check for or install SHA-256 verified OTA updates from GitHub Releases")
    p_upd.add_argument("--check", action="store_true", help="Only check latest release without modifying files")
    p_upd.add_argument("--repo", default=None, help="GitHub OWNER/REPO (default: fedoragobrowse-design/AEGIS-LoRa)")
    p_upd.add_argument("--force", action="store_true", help="Reinstall even if already on latest version")
    p_upd.add_argument("--target", default=None, help="Explicit executable output path to install/replace")
    p_upd.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")

    p_srv = sub.add_parser(
        "serve",
        parents=[sub_common],
        help="Run zero-trust local REST/SSE API daemon (Unix socket + Bearer token)",
    )
    p_srv.add_argument("--socket", default=str(DEFAULT_SOCKET_PATH), help="Unix socket path")
    p_srv.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Bearer token path")
    p_srv.add_argument("--tcp", help="Optional loopback-only HOST:PORT (e.g. 127.0.0.1:8765)")
    p_srv.add_argument("--ports", nargs="*", help="Explicit serial ports to attach")
    p_srv.add_argument("--web-dir", default=None, help="Static web assets directory to serve")
    p_srv.add_argument("--serve-bundled-web", action="store_true", help="Serve bundled Solid 2.0 web_assets")
    p_srv.add_argument("--no-hotplug", action="store_true", help="Disable background BOOTSEL hotplug watcher")

    return parser


def main(argv: list[str] | None = None) -> int:
    if argv is None and len(sys.argv) <= 1:
        argv = ["app"]
    parser = build_parser()
    args = parser.parse_args(argv)
    args.port = args.sub_port if getattr(args, "sub_port", None) is not None else args.top_port
    args.timeout = args.sub_timeout if getattr(args, "sub_timeout", None) is not None else args.top_timeout
    args.json = bool(getattr(args, "top_json", False) or getattr(args, "sub_json", False))

    handlers = {
        "doctor": _cmd_doctor,
        "ports": _cmd_ports,
        "uf2": _cmd_uf2,
        "status": _cmd_status,
        "provision": _cmd_provision,
        "unlock": _cmd_unlock,
        "lock": _cmd_lock,
        "bootsel": _cmd_bootsel,
        "reboot": _cmd_reboot,
        "panic-wipe": _cmd_panic_wipe,
        "time-sync": _cmd_time_sync,
        "rf": _cmd_rf,
        "pair": _cmd_pair,
        "send": _cmd_send,
        "contacts": _cmd_contacts,
        "mesh-key": _cmd_mesh_key,
        "listen": _cmd_listen,
        "serve": _cmd_serve,
        "tui": _cmd_tui,
        "chat": _cmd_chat,
        "app": _cmd_app,
        "flash": _cmd_flash,
        "update": _cmd_update,
    }
    try:
        return handlers[args.command](args)
    except SerialLinkError as exc:
        print(f"Serial error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
