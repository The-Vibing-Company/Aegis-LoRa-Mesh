<div align="center">

<img src="assets/aegis-lora-banner.png" alt="AEGIS-LoRa — Post-Quantum Off-Grid LoRa Mesh" width="900" />

<br />

[![Post-Quantum](https://img.shields.io/badge/Crypto-ML--KEM--768_%2B_X25519_%2B_Double_Ratchet-67EA94?style=flat-square&labelColor=111720)](crates/aegis-crypto)
[![Hardware](https://img.shields.io/badge/Hardware-Pico_2_W_%2B_RFM95W_915MHz-67EA94?style=flat-square&labelColor=111720)](#hardware--wiring)
[![Zero-Key Host](https://img.shields.io/badge/Security-Zero--Key_Host_%2B_Argon2id-67EA94?style=flat-square&labelColor=111720)](#security-architecture)
[![Releases](https://img.shields.io/badge/Install-Linux_%7C_macOS_%7C_Windows-67EA94?style=flat-square&labelColor=111720)](https://github.com/fedoragobrowse-design/AEGIS-LoRa/releases/latest)

**Private, off-grid text messaging over LoRa radio — no cell service, no Wi-Fi, no internet, and no servers.**  
Every identity key, contact ratchet, and message cipher lives strictly inside a **$5 Raspberry Pi Pico 2 W**; your computer is just a zero-key display.

[What It Does](#what-does-aegis-lora-do) · [Screenshots](#screenshots) · [5-Minute Quick Start](#get-started-in-5-minutes) · [QR Pairing](#pairing-two-boards-two-way-qr-codes) · [Hardware & Wiring](#hardware--wiring) · [Terminal TUI & CLI](#terminal-tui--cli) · [OTA Updates](#built-in-ota-updates) · [Build from Source](#build-from-source)

</div>

---

## What Does AEGIS-LoRa Do?

AEGIS-LoRa turns a **Raspberry Pi Pico 2 W** wired to an **Adafruit RFM95W LoRa radio (915 MHz)** into a pocket-sized, post-quantum encrypted messenger. Plug a board into USB on Linux, macOS, or Windows and launch either the **modern dark Web/Desktop UI** or the **3-pane Terminal TUI** — the app handles flashing firmware, QR pairing, radio tuning, custom board names, and chat in one self-contained executable.

| What Normal Users Get | How AEGIS-LoRa Handles It |
|---|---|
| **Works Completely Off-Grid** | Communicates peer-to-peer over 915 MHz LoRa radio with **blind 1–2 hop mesh relay** (even while intermediate relay boards stay PIN-locked). |
| **Private Keys Never Leave the Pico** | Even if your laptop is inspected or restarted, all private keys stay inside the RP2350 vault. Locking or panic-wiping immediately scrubs host RAM transcripts. |
| **No Accounts, No Phone Numbers, No Cloud** | Add friends face-to-face by scanning **two-way QR codes** and reading a **6-word SAS** check aloud. |
| **Plug-and-Play Setup + Self-Updater** | Download one file, hold `BOOTSEL` to flash your Pico right inside the app, name each board anything you want, and check for **SHA-256 verified OTA updates** with one click. |
| **Reversible Hardware** | Zero Wi-Fi/BLE code, zero irreversible RP2350 OTP fuse writes, and a cold-boot `+2 dBm` antenna safety cap so you never fry an unconnected radio. |

---

## Screenshots

<p align="center">
  <img src="assets/screenshots/home-dashboard.png" alt="AEGIS-LoRa Home Dashboard" width="100%" />
  <br />
  <sub><b>Home Dashboard</b> — Manage attached Pico 2 W boards, rename nodes inline, toggle RF/EMCON, monitor packet &amp; relay telemetry, and sync UTC clocks for 50-channel FHSS.</sub>
</p>

<br />

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/screenshots/encrypted-chat.png" alt="Encrypted LoRa Messaging" width="100%" />
      <br />
      <sub><b>Encrypted Messaging</b> — Contact list with unread badges, Double Ratchet counters, ACK status glyphs, and one-click clear/wipe controls.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="assets/screenshots/qr-pairing.png" alt="Two-Way Offline QR Code Pairing" width="100%" />
      <br />
      <sub><b>Two-Way Offline QR Pairing</b> — Generate animated or single-frame pairing QRs, scan your peer's QR with a webcam or image file, and verify 6-word voice SAS.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/screenshots/flash-and-ota.png" alt="Built-in RP2350 Flasher and OTA Updater" width="100%" />
      <br />
      <sub><b>Built-In RP2350 Flasher &amp; OTA Updater</b> — Detect BOOTSEL Picos, flash verified UF2 firmware, and apply SHA-256 verified GitHub Release updates on demand.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="assets/screenshots/terminal-tui.png" alt="3-Pane Split Terminal TUI" width="100%" />
      <br />
      <sub><b>3-Pane Terminal TUI (<code>./aegis-lora chat</code>)</b> — Meshtastic <code>contact</code>-style curses UI with Peers, Chat, Boards/Telemetry, <code>Ctrl+K</code> command help, and <code>Ctrl+S</code> single-pane toggle.</sub>
    </td>
  </tr>
</table>

---

## Get Started in 5 Minutes

### 1. Download the App

Grab the bundle for your OS from [**GitHub Releases**](https://github.com/fedoragobrowse-design/AEGIS-LoRa/releases/latest) (every package already contains the Web UI, Terminal TUI, and RP2350 Pico firmware):

| Platform | Download File | How to Run |
|---|---|---|
| **Debian / Ubuntu / RPi OS** | `aegis-lora_<ver>_all.deb` | `sudo apt install ./aegis-lora_<ver>_all.deb` then run `aegis-lora` or `aegis-chat` |
| **Linux (Portable)** | `aegis-lora-<ver>-linux.tar.gz` | Extract and run `./aegis-lora` (or `./install.sh` for desktop icon) |
| **macOS** | `AEGIS-LoRa-<ver>-macOS.zip` | Unzip and open `AEGIS-LoRa.app` (or `AEGIS-Chat.command` for terminal TUI) |
| **Windows** | `AEGIS-LoRa-<ver>-Windows.zip` | Extract and double-click `AEGIS-LoRa.bat` (`Flash-Pico.bat` for flashing) |
| **Universal Single-File** | `aegis-lora` / `aegis-lora.pyz` | `chmod +x aegis-lora && ./aegis-lora` *(requires Python 3.10+)* |
| **RP2350 Firmware Only** | `aegis-radio.uf2` / `aegis-bench-noradio.uf2` | Drag-and-drop onto the `RP2350` USB drive (or flash inside the app) |

> **Linux serial tip:** If `/dev/ttyACM*` reports permission denied, add yourself to `dialout` once and re-login:
> ```bash
> sudo usermod -aG dialout "$USER" && newgrp dialout
> ```

### 2. Flash Your Pico 2 W

1. Hold down the white **BOOTSEL** button on your Raspberry Pi Pico 2 W while plugging it into USB.
2. Release BOOTSEL (a USB drive named `RP2350` appears).
3. Open **AEGIS-LoRa**, go to the **Flash** tab, select **`radio`** (`aegis-radio.uf2`), and click **Flash connected Pico(s)** — or run:
   ```bash
   ./aegis-lora flash --image radio
   ```
   *(Use `--image bench` if you want to test crypto, pairing, and PIN locks on a bare Pico 2 W without an RFM95W soldered yet.)*

### 3. Name Your Board & Create a Vault PIN

1. Reconnect/wait 2 seconds — your flashed board appears automatically.
2. Enter any friendly **Node label** (up to 32 characters), choose an **Argon2id PIN**, and optionally set a **Duress PIN** (entering the Duress PIN silently wipes your real vault and shows an empty decoy).
3. You can rename any board anytime by clicking **Rename** on Home/Nodes or typing `/rename Ridge Relay North` in the TUI. Custom names persist across unlocks and USB replugs.

### 4. Pairing Two Boards (Two-Way QR Codes)

AEGIS-LoRa uses a hybrid **ML-KEM-768 + X25519 + Ed25519** handshake face-to-face:

1. **Person A** opens **Pair Contact → In-Person QR** (or runs `/pair offer --qr` in CLI) and clicks **Generate Offer QR**.
2. **Person B** clicks **Scan Offer QR** with their webcam (or uploads/scans the QR image) → generates their **Response QR** (or `/pair respond <code_or_file> --qr`).
3. **Person A** scans Person B's QR to produce a compact **Confirm QR** → **Person B** scans it once.
4. Both screens display the same **6-word Short Authentication String (SAS)** and fingerprint. Read them aloud to rule out a MITM, click **Confirm & Save Peer**, and give your contact a nickname.

### 5. Fit Antenna, Enable RF & Chat

1. Screw a **915 MHz antenna** onto your RFM95W SMA/u.FL connector **before** turning TX power above `+2 dBm`.
2. In the **Radio** tab (or `/rf on`, `/power 14 --confirm-power`), configure power (`+2..+20 dBm`), modem preset (`fast` / `balanced` / `long`), optional **50-channel FHSS** (click **Sync UTC** first + install a shared **Mesh RF Key**), and start messaging.

---

## Hardware & Wiring

Each node costs roughly **$20–$30** in off-the-shelf parts:
- **Raspberry Pi Pico 2 W** (RP2350)
- **Adafruit RFM95W LoRa Radio Transceiver #3072** (SX1276, 868/915 MHz)
- **915 MHz antenna** + u.FL/SMA pigtail & 8 jumper wires (or PCB/protoboard)

<p align="center">
  <img src="pico2w_rfm95w_wiring.png" alt="Raspberry Pi Pico 2 W to Adafruit RFM95W Wiring Diagram" width="760" />
</p>

| Adafruit RFM95W Pin | Pico 2 W Physical Pin | RP2350 GPIO | Function |
|---|---|---|---|
| `VIN` | Pin 36 (`3V3 OUT`) | 3.3 V | Power supply (do **not** use 5V VBUS) |
| `GND` | Pin 38 / 23 / 28 | GND | Common ground |
| `SCK` | Pin 24 | `GP18` | SPI0 Clock |
| `MOSI` | Pin 25 | `GP19` | SPI0 TX |
| `MISO` | Pin 21 | `GP16` | SPI0 RX |
| `CS` | Pin 22 | `GP17` | Radio Chip Select |
| `RST` | Pin 26 | `GP20` | Hardware Reset |
| `G0` (`DIO0`) | Pin 27 | `GP21` | RX/TX Done Interrupt |

---

## Terminal TUI & CLI

```bash
./aegis-lora              # Launch SolidJS 2.0 Web App + local daemon (default)
./aegis-lora chat         # Launch 3-pane curses Terminal TUI (uses --plain if piped)
./aegis-lora flash --upgrade-all   # Reboot running Picos to BOOTSEL & flash latest UF2
./aegis-lora update       # Check & apply SHA-256 verified OTA update from GitHub Releases
./aegis-lora doctor       # Check Python deps, serial permissions, and discovered ports
```

### TUI Shortcuts & Essential Slash Commands
- **`Ctrl+K`**: Open full command palette | **`Ctrl+S`**: Toggle 1-pane / 3-pane layout | **`Tab`**: Cycle peers/boards | **`F2` / Left / Right**: Move focus between Peers, Chat, Boards, and Composer
- `/provision <name>`, `/unlock`, `/lock`, `/rename <new_name>`
- `/pair offer --qr`, `/pair respond <src> --qr`, `/pair qr <AEGIS1:|path>`, `/pair local <other_board>`
- `/rf on|off`, `/power 14 --confirm-power`, `/mode fhss`, `/preset balanced`, `/mesh-key generate`, `/time-sync all`
- `/update check`, `/update apply`

---

## Built-In OTA Updates

Both the **Web App** (top bar update badge + **Flash / OTA** tab) and the **CLI/TUI** (`./aegis-lora update` or `/update`) include a zero-trust OTA updater:
- **Zero background telemetry:** Never phones home automatically — network checks to GitHub Releases only run inside the local daemon when you explicitly click **Check for Updates** or run `update`.
- **Mandatory SHA-256 verification:** Downloads `SHA256SUMS.txt`, checks the exact SHA-256 digest in memory, runs a `--help` pre-flight check on the staged executable, and atomically replaces `aegis-lora` (`.deb` and git checkouts print exact upgrade commands).

---

## Security Architecture

- **Hybrid Post-Quantum Key Exchange (`crates/aegis-crypto`, `#![forbid(unsafe_code)]`):** ML-KEM-768 + X25519 + Ed25519 transcript authentication.
- **Forward Secrecy & Header Privacy:** ChaCha20-Poly1305 Header-Encrypted Double Ratchet so intermediate relays cannot link packets or read headers.
- **Traffic-Analysis Resistance (`crates/aegis-proto`, `crates/aegis-node`):** Constant **248-byte** air frames, CSPRNG padding, deterministic **50-channel FHSS** (`902.5–927.0 MHz`), managed-flooding 1–2 hop relay (works while locked), and opt-in Poisson cover traffic (`15–120 s`).
- **Vault Protection (`crates/aegis-vault`):** Argon2id PIN derivation, optional silent **Duress PIN** wipe, **5-strike** failed-unlock auto-wipe, and volatile hardware glitch trap.
- **Zero-Key Host API ([API.md](API.md)):** Local Unix Domain Socket (`0600`) + loopback-only HTTP/SSE protected by a 256-bit RAM-only Bearer token (`default-src 'self'`, `connect-src 'self'` CSP).

---

## Build from Source

From a git checkout you can run `./aegis-app` or `./aegis-chat` directly without packaging, or run the full test suites and cross-platform packager:

```bash
# 1. Host-native Rust crypto, protocol, vault & 3-node RF mesh tests
cargo test --workspace --exclude aegis-firmware

# 2. Python host tests (REST/SSE API, TUI, QR codec, OTA updater, UF2 E10, flasher)
PYTHONPATH=host python3 -m unittest discover -s host/tests -v

# 3. Build SolidJS 2.0 UI + single-file zipapp + .deb / Linux / macOS / Windows bundles
./scripts/package_apps.sh

# 4. Optional: build RP2350 UF2 firmware targets (outputs to dist/)
cargo build -p aegis-firmware --target thumbv8m.main-none-eabihf --release --features radio
PYTHONPATH=host python3 -m aegis_host uf2 \
  target/thumbv8m.main-none-eabihf/release/aegis-firmware dist/aegis-radio.uf2
```

To push changes and publish/update the GitHub Release using `gh` CLI:

```bash
./scripts/publish_github.sh --rebuild
```
