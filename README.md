# AEGIS-LoRa

Zero-trust, post-quantum, metadata-resistant off-grid LoRa mesh messaging for **Raspberry Pi Pico 2 W (RP2350)** + **Adafruit RFM95W (SX1276, US 915 MHz)**.

- **Post-Quantum + Signal Security (`crates/aegis-crypto`, `#![forbid(unsafe_code)]`):** Hybrid **ML-KEM-768 + X25519 + Ed25519** in-person pairing (`AEGIS1:` + 6-word SAS), ChaCha20-Poly1305 Header-Encrypted Double Ratchet, Argon2id PIN + optional silent Duress wipe, 5-strike brute-force auto-wipe.
- **Metadata Resistance (`crates/aegis-proto`, `crates/aegis-node`):** Constant **248-byte** encrypted frames, CSPRNG padding, blind 1–2 hop managed-flooding relay (even while locked), deterministic 50-channel `902.5–927.0 MHz` FHSS, and opt-in Poisson cover traffic.
- **100% Reversible RP2350 Hardware (`firmware/`):** Zero WiFi/BLE firmware, zero irreversible OTP writes, volatile runtime glitch detector, passive CAD `DIO0` self-test, and `+2 dBm` cold-boot antenna safety guard.
- **Zero-Key Host:** Private keys, contact tables, and ratchet state stay inside RP2350 flash/SRAM. Host chat transcripts and aliases live in RAM only and clear on lock or panic-wipe.

---

## Plug-and-Play Downloads (GitHub Releases)

Download a ready-to-run app from **Releases** (each bundle includes the **SolidJS 2.0 Web/Desktop UI**, **Terminal Split-Pane Chat TUI**, and **Built-in RP2350 Pico Flasher**):

| Platform | Asset | How to Run |
|---|---|---|
| **Debian / Ubuntu / RPi OS** | `aegis-lora_0.1.0_all.deb` | `sudo apt install ./aegis-lora_0.1.0_all.deb` then run `aegis-lora` or `aegis-chat` |
| **Linux (Portable Desktop)** | `aegis-lora-0.1.0-linux.tar.gz` | Extract and run `./aegis-lora` (or `./install.sh` for app menu shortcut) |
| **macOS** | `AEGIS-LoRa-0.1.0-macOS.zip` | Extract and open `AEGIS-LoRa.app` (or `AEGIS-Chat.command` for TUI) |
| **Windows** | `AEGIS-LoRa-0.1.0-Windows.zip` | Extract and double-click `AEGIS-LoRa.bat` or `Flash-Pico.bat` |
| **Universal Single-File** | `aegis-lora` / `aegis-lora.pyz` | `chmod +x aegis-lora && ./aegis-lora` (requires Python 3.10+) |
| **Zero-Python Standalone** | `aegis-lora-standalone-*` | Self-contained native binaries built by GitHub Actions CI |
| **RP2350 Firmware UF2** | `aegis-radio.uf2` / `aegis-bench-noradio.uf2` | Drag-and-drop to `RP2350` drive or flash inside the app's **Flash Pico** modal |

> **Linux serial access:** If opening `/dev/ttyACM*` reports permission denied, run `sudo usermod -aG dialout $USER && newgrp dialout`.

---

## Hardware Wiring (Pico 2 W ↔ Adafruit RFM95W #3072)

![Raspberry Pi Pico 2 W + Adafruit RFM95W Wiring](pico2w_rfm95w_wiring.png)

| RFM95W Pin | Pico 2 W Pin | RP2350 GPIO | Function |
|---|---|---|---|
| `VIN` | `3V3(OUT)` (Pin 36) | 3.3 V | Power |
| `GND` | `GND` (Pin 38 / 23 / 28) | GND | Ground |
| `SCK` | `GP18` (Pin 24) | SPI0 SCK | SPI Clock |
| `MOSI` | `GP19` (Pin 25) | SPI0 TX | SPI MOSI |
| `MISO` | `GP16` (Pin 21) | SPI0 RX | SPI MISO |
| `CS` | `GP17` (Pin 22) | GPIO Out | Chip Select |
| `RST` | `GP20` (Pin 26) | GPIO Out | Hardware Reset |
| `G0` (`DIO0`) | `GP21` (Pin 27) | GPIO In / IRQ | Packet RX / TX Done |

Fit a **915 MHz antenna** on the RFM95W before transmitting above `+2 dBm`.

---

## Quick Start

```bash
# 1. Launch the SolidJS 2.0 App + auto-started local API daemon
./aegis-lora

# 2. Or launch the split-pane Terminal Chat Room TUI
./aegis-lora chat

# 3. Flash a Pico 2 W held in BOOTSEL mode directly from CLI
./aegis-lora flash --image radio
```

Inside the repo checkout, `./aegis-app` and `./aegis-chat` launch directly against source. See [API.md](API.md) for the full REST & SSE (`/v1/stream`) reference.

---

## Build from Source & Package Releases

```bash
# Rust tests (host-native protocol, crypto, vault, node mesh simulation)
cargo test --workspace --exclude aegis-firmware

# Host Python tests (flasher, REST/SSE API, chat CLI/TUI, UF2 E10, end-to-end integration)
python3 -m unittest discover -s host/tests -v

# Build SolidJS 2.0 frontend + single-file dist/aegis-lora + multi-platform packages (dist/release/)
./scripts/package_apps.sh

# Build RP2350 UF2 firmware (optional; outputs to dist/)
cargo build -p aegis-firmware --target thumbv8m.main-none-eabihf --release --features radio
PYTHONPATH=host python3 -m aegis_host uf2 \
  target/thumbv8m.main-none-eabihf/release/aegis-firmware dist/aegis-radio.uf2
```

To create and publish the GitHub repo and release using the `gh` CLI:

```bash
./scripts/publish_github.sh
```
