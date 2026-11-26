# AEGIS-LoRa Host, CLI, Solid 2.0 App & Local API Guide

`aegis_host` powers both the **Terminal Chat Room CLI/TUI** (`./aegis-chat`) and the **SolidJS 2.0 App** (`./aegis-app` or the single-file downloadable **`dist/aegis-lora`**) over a single zero-trust local daemon (`aegis serve`).

---

## Quick Launch (Everything Plug-and-Play)

- **Single-File App (download & run anywhere with Python 3):**
  - Launch Solid 2.0 App + auto-start daemon + built-in Pico flasher: `./dist/aegis-lora`
  - Launch split-pane Terminal Chat Room CLI/TUI: `./dist/aegis-lora chat`
  - Flash connected Pico 2 W BOOTSEL boards directly: `./dist/aegis-lora flash`
- **Workspace Launchers:**
  - Terminal Chat Room (curses TUI + auto-daemon): `./aegis-chat` (or `./aegis-chat --plain`)
  - SolidJS 2.0 Web/App Console: `./aegis-app`
  - Rebuild single-file app bundle (`dist/aegis-lora`): `./scripts/build_bundle.sh`

---

## Security Model

- **Zero-key daemon:** Long-term keys, PINs, and Double Ratchet states stay inside RP2350 hardware vaults/RAM. Transcripts and contact aliases stay strictly in daemon/UI RAM (cleared immediately on `lock` or `panic-wipe`, with optional opt-in `--history encrypted`).
- **Private Unix Domain Socket:** `.aegis-local/aegisd.sock` inside a `0700` dir with `0600` socket permissions.
- **256-bit Bearer Authentication:** Required on all `/v1/*` API & SSE endpoints except `GET /v1/health` (`hmac.compare_digest`). Token is generated at `.aegis-local/api.token` (`0600`). Web app reads `#token=...` into RAM and scrubs `window.location.hash` via `history.replaceState`.
- **Loopback-only optional TCP + Strict CSP:** `--tcp` rejects any non-loopback host. Static Solid 2.0 assets are served with `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'`.
- **Hardware Safety Guards:** Setting `tx_power_dbm > 2` requires `"confirm_power": true`, and `panic-wipe` requires `"confirm": true`.

---

## REST v1 & SSE Endpoints

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/v1/health` | None | Returns `{"ok":true,"version":"v1","boards":N,"bootsel_count":M}` |
| `GET` | `/v1/stream` | Bearer or `?token=` | Global SSE stream (`received`, `tx_result`, `vault_locked`, `boards_changed`, `bootsel_changed`, `flash_progress`, `message_recorded`, `alias_updated`) |
| `GET` | `/v1/boards/{id}/stream` | Bearer or `?token=` | Per-board SSE stream |
| `GET` | `/v1/boards` | Bearer | List attached USB CDC boards |
| `POST` | `/v1/boards/rescan` | Bearer | Rescan `/dev/serial/by-id/*` & `/dev/ttyACM*` |
| `POST` | `/v1/time-sync-all` | Bearer | Sync all attached boards to exact same host UTC millisecond timestamp |
| `GET` | `/v1/flash/status` | Bearer | Bundled UF2 SHA-256 metadata + discovered RP2350 BOOTSEL devices |
| `POST` | `/v1/flash` | Bearer | Flash connected BOOTSEL boards (or `upgrade_boards: ["all"]` to auto-BOOTSEL running boards, flash, and re-attach) |
| `POST` | `/v1/pair/local` | Bearer | Run full 4-step ML-KEM-768 + X25519 + Ed25519 pairing between two attached unlocked boards |
| `GET` | `/v1/boards/{id}/status` | Bearer | Lock, RF, `radio_dio0_ok`, `radio_stage`, counters |
| `POST` | `/v1/boards/{id}/provision` | Bearer | `{"label","pin","duress_pin"?,"relay_while_locked"?}` |
| `POST` | `/v1/boards/{id}/unlock` | Bearer | `{"pin"}` |
| `POST` | `/v1/boards/{id}/lock` | Bearer | `{}` (clears buffered events, RAM messages, and aliases) |
| `POST` | `/v1/boards/{id}/panic-wipe` | Bearer | `{"confirm":true}` |
| `POST` | `/v1/boards/{id}/time-sync` | Bearer | `{"unix_ms"?}` |
| `POST` | `/v1/boards/{id}/rf/config` | Bearer | `{"tx_power_dbm"?,"confirm_power"?,"rf_mode"?,"preset"?,"cover_traffic"?,"relay_while_locked"?}` |
| `POST` | `/v1/boards/{id}/rf/enable` | Bearer | `{"enabled":true\|false}` |
| `POST` | `/v1/boards/{id}/mesh-key` | Bearer | `{"generate":true}` or `{"key_hex":"..."}` |
| `GET` | `/v1/boards/{id}/contacts` | Bearer | Returns paired contacts with `contact_id`, `pubkey_fp`, `alias`, `blocked`, `ns`, `nr` |
| `PATCH` / `POST` | `/v1/boards/{id}/contacts/{cid}/alias` | Bearer | `{"alias":"..."}` |
| `POST` | `/v1/boards/{id}/contacts/{cid}/block` | Bearer | Block contact |
| `POST` | `/v1/boards/{id}/contacts/{cid}/unblock` | Bearer | Unblock contact |
| `DELETE` | `/v1/boards/{id}/contacts/{cid}` | Bearer | Delete contact |
| `GET` / `DELETE` | `/v1/boards/{id}/messages` | Bearer | Read (`?contact_id=`) or clear RAM message transcript |
| `POST` | `/v1/boards/{id}/pair/{offer,respond,import-response,confirm,abort}` | Bearer | In-person ML-KEM-768 `AEGIS1:` pairing ceremony |
| `POST` | `/v1/boards/{id}/send` | Bearer | `{"contact_id":1,"text":"...","timeout_s"?:40}` |
| `GET` | `/v1/boards/{id}/events` | Bearer | `?since=0&wait=0..30` catch-up polling |
| `POST` | `/v1/boards/{id}/bootsel` \| `reboot` | Bearer | Lock, enter RP2350 BOOTSEL or reset, and detach board |
