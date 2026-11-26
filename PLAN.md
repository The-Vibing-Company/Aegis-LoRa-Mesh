# LoRa_Improved (AEGIS-LoRa): Impenetrable Off-Grid LoRa Communication System

## Goal Description

Build a **clean-room, zero-trust, post-quantum, metadata-resistant off-grid communication system** from scratch in `/home/gobrowse/code/LoRa_Improved` for **3× Raspberry Pi Pico 2 W (RP2350) + 3× Adafruit RFM95W #3072 (SX1276, US 915 MHz)**.

Using the context, hardware baseline, and lessons learned from `~/code/LoRa_Mesh_Handoff` (**with zero code copied**), `LoRa_Improved` systematically eliminates every audited security weakness of the handoff prototype:

| Security Dimension | `LoRa_Mesh_Handoff` (Baseline) | `LoRa_Improved` / **AEGIS-LoRa** (New Clean-Room Design) |
|---|---|---|
| **Key Exchange / Quantum Resistance** | Classical X25519 + Ed25519 (vulnerable to Harvest-Now-Decrypt-Later) | **Hybrid Post-Quantum ML-KEM-768 (FIPS 203) + X25519 + Ed25519** in-person ceremony with 6-word spoken SAS verification |
| **Forward Secrecy & Self-Healing** | None — hourly keys derived statically from permanent `pair_root` | **Signal-style Double Ratchet** (per-message KDF chain + per-turn X25519 DH ratchet); message keys deleted immediately upon use |
| **Wire Metadata & Traffic Analysis** | 28 B plaintext header (flags, epoch, monotonic seq, length), variable size (63–207 B), hourly static aliases | **Constant 248-byte uniform frames** + **Signal-style Header Encryption** + **per-packet one-time pseudorandom routing tags** (zero static aliases, indistinguishable DATA/ACK/Chaff) |
| **Physical Capture / Flash Storage** | Plaintext keys & WiFi creds in QSPI flash (theft = total compromise) | **AEAD-encrypted flash vault** (Argon2id RAM-only KEK, **mandatory boot PIN/passphrase unlock**, **brute-force auto-wipe**, **silent duress PIN**, auto-lock) |
| **RP2350 Hardware Security** | TRNG only | **100% Reversible Runtime Defenses Only:** RP2350 Hardware Glitch Detector (runtime register config, auto-zeroize on fault) + **TRNG (`sample_count=200`) + ChaCha20 CSPRNG pool** (**NO irreversible OTP fuses / NO Secure Boot lock / NO SWD disable**) |
| **Attack Surface & Host Privacy** | CYW43 WiFi + plaintext TCP port 7777 + plaintext SQLite history | **USB-only (WiFi/BLE completely removed from build)** + **RAM-only ephemeral host UI by default** (opt-in encrypted local vault) |
| **RF Stealth & Range Control** | Fixed 915.0 MHz, hardcoded +2 dBm, no cover traffic | **Configurable TX power (+2 dBm default, up to +20 dBm)** + **EMCON-silent default** + **Mesh-Keyed 50-Channel FHSS (902–928 MHz)** + **opt-in constant-rate/Poisson Cover Traffic** |

> [!NOTE]
> **Honest Engineering Boundaries ("Impenetrable"):**
> This design achieves cryptographic impenetrability against passive RF eavesdropping, Harvest-Now-Decrypt-Later quantum adversaries, active MITM, packet forgery/replay, malicious relays, metadata/size/sequence correlation, and offline flash extraction from a locked stolen board.
> Physics and host boundaries remain real and are never hidden: (1) wideband RF jamming can still deny availability (FHSS defeats narrowband jamming, not wideband noise), (2) malware on the USB-attached host computer can read plaintext typed on that PC, and (3) seizing an *already unlocked, powered* board leaves RAM keys live until idle-lock, panic-wipe, or power loss.

---

## User Review Required

> [!NOTE]
> **1. Build Toolchain Ready (Verified)**
> The full build environment is now set up and verified on `PATH`:
> - **Rust 1.100.0** (`cargo`, `rustc`, `rustup`, `rustfmt`, `clippy`) with `thumbv8m.main-none-eabihf` (RP2350), `x86_64-unknown-linux-gnu`, `x86_64-unknown-linux-musl`, and `llvm-tools-preview`.
> - **Host linker (`cc`/`c++` via Zig 0.17.1)** verified compiling & linking native binaries and proc-macros (`serde_derive`, `clap`, etc.).
> - **`cargo-binutils 0.4.0`** (`cargo-size`, `cargo-objcopy`) + **Python 3.14 / `pip` / `venv`**.
> - **RP2350 UF2 flashing:** Because this environment has no `libusb`/`libudev` system libs, `aegis-host` will include a clean, verified zero-dependency RP2350 ELF→UF2 converter (`rp2350-arm-s`, family `0xE48BFF59`, including the RP2350-E10 absolute block) so flashing is a simple drag-and-drop / copy onto the `RP2350` BOOTSEL drive.
> - One Pico 2 W is currently detected on `/dev/ttyACM0` (running the old handoff firmware).

> [!WARNING]
> **2. RF Hardware Safety (Fresh Unwired Boards)**
> Because no radios are wired yet:
> - **NEVER enable radio TX (`rf_enable`) without a 915 MHz antenna firmly soldered/attached** to the RFM95W `ANT` pad—especially now that TX power is configurable up to `+20 dBm`. Transmitting into an open RF port can permanently damage the SX1276 power amplifier.
> - Firmware boots with **RF strictly OFF**, **TX power defaulted to `+2 dBm`**, and requires an explicit safety confirmation in the host CLI before raising power above `+2 dBm`.

> [!IMPORTANT]
> **3. 100% Reversible Hardware Policy — ZERO Irreversible Pico Changes**
> Per your requirement, **no irreversible RP2350 modifications** will ever be performed or included in this project:
> - **NO OTP fuse programming** (no OTP key lock, no Signed Secure Boot fuses, no permanent SWD debug disable).
> - Every Pico 2 W stays **100% re-flashable and recoverable via BOOTSEL forever**.
> - All security comes from reversible software + runtime-configured RP2350 peripherals: Argon2id PIN-locked AEAD flash vault, brute-force flash auto-wipe, silent duress PIN, RAM zeroization, runtime-armed `GLITCH_DETECTOR`, and hardware TRNG (`sample_count = 200`).

---

## Hardware Pinout & Wiring Guide (Start Here — Build 3 Identical Nodes: A, B, C)

![Raspberry Pi Pico 2 W to Adafruit RFM95W #3072 Wiring Diagram](./pico2w_rfm95w_wiring.png)

Every single connection uses the **right-hand header** of the Raspberry Pi Pico 2 W (physical pins 21–38 when viewing the board top-side up with the USB port at the top), keeping jumper wires short and tangle-free.

### Exact Pin-to-Pin Mapping Table

| Wire Color (Suggested) | Pico 2 W Label | Pico Physical Pin | RFM95W #3072 Pad (Order 1→9) | Electrical Function | Notes |
|---|---|---:|---|---|---|
| **Red** | `3V3(OUT)` | **36** | `#1 VIN` | 3.3 V Power Supply | Regulated 3.3 V output (keep load <300 mA; fits SX1276 up to +20 dBm peak ~120 mA) |
| **Black** | `GND` | **38** | `#2 GND` | Common Ground | Shared reference between Pico and radio |
| *(none)* | *(leave open)* | — | `#3 EN` | Regulator Enable | **Leave unconnected** (internally pulled high on breakout) |
| **Purple** | `GP21` | **27** | `#4 G0` (DIO0) | Radio Interrupt (IRQ) | Signals TX-done, RX-done, and CAD-done (only DIO pin needed) |
| **Yellow** | `GP18` | **24** | `#5 SCK` | SPI0 Clock | 1 MHz during bring-up, 4–8 MHz steady-state |
| **Green** | `GP16` | **21** | `#6 MISO` | SPI0 RX (Radio → Pico) | Data from SX1276 to RP2350 |
| **Blue** | `GP19` | **25** | `#7 MOSI` | SPI0 TX (Pico → Radio) | Data from RP2350 to SX1276 |
| **Orange** | `GP17` | **22** | `#8 CS` | SPI0 Chip Select | Active-low software-controlled CS |
| **Cyan/White** | `GP20` | **26** | `#9 RST` | Radio Reset | Active-low reset pulse |
| **Antenna** | — | — | `ANT` RF pad | 915 MHz Spring Antenna | **Mandatory before any TX** (do not attach 2 antennas or a 433 MHz antenna) |

### Step-by-Step Safe Assembly Order (Repeat ×3 for A, B, C)
1. **Unplug USB first.** Never solder or move jumpers while powered.
2. **Solder headers & antenna:** Solder the 9-pin male header onto each Adafruit RFM95W #3072 breakout and solder the 915 MHz spring antenna (#4269) firmly into the `ANT` pad. Inspect under bright light for cold joints or solder bridges.
3. **Seat on breadboard:** Straddle the Pico 2 W across the breadboard center trench (pins 1–20 on one side, 21–40 on the other). Place the RFM95W breakout in its own independent rows with the antenna pointing away from the SPI wires.
4. **Wire in order:** Connect `GND` (Pin 38 → `#2 GND`), then `3V3(OUT)` (Pin 36 → `#1 VIN`), then the 6 SPI/control wires (`GP16–GP21`). Never connect `VBUS` (Pin 40) or `VSYS` (Pin 39) to the radio or any GPIO.
5. **Multimeter continuity & short check (power OFF):** Verify continuity end-to-end on all 8 wires and confirm **NO short between `3V3(OUT)` and `GND`**.
6. **Power up one node at a time:** Plug in a known-good micro-USB **data** cable (not charge-only). Verify stable 3.3 V on `VIN` and zero unexpected heat. Keep **zero wires between nodes A, B, and C**.

---

## System & Cryptographic Architecture

```mermaid
flowchart TB
    subgraph HOST["Host Computer (Untrusted for Keys / Thin Python Client)"]
        CLI["aegis-host CLI & Station TUI"]
        QR["In-Person QR / Local File Carrier\n(Opaque AEGIS1 blobs + 6-word SAS)"]
        HSTORE["RAM-Only Chat Buffer (Default)\nOR Opt-in AEAD Encrypted Vault"]
        CLI --- QR
        CLI --- HSTORE
    end

    subgraph PICO["Raspberry Pi Pico 2 W (RP2350 — Trust Root, Zero WiFi/BLE)"]
        USB["USB CDC JSON Control\n(Independent RX/TX Tasks)"]
        GLITCH["RP2350 Hardware Glitch Detector\n+ TRNG (200) -> ChaCha20 CSPRNG Pool"]
        VAULT["aegis-vault (RAM-Only KEK)\nArgon2id + ChaCha20-Poly1305\nBrute-Force Auto-Wipe + Duress PIN"]
        FLASH[("QSPI Flash Top 128 KiB\n(Encrypted sequential-storage ONLY)")]
        ENGINE["aegis-node Engine (no_std, forbid unsafe)\nHybrid PQ Pairing + Double Ratchet\nZero-Metadata 248 B Codec + Relay"]
        RADIO["SX1276 Radio Owner Task\n+2..+20 dBm Gate | CAD | Fixed / 50-ch FHSS\nOpt-in Cover Traffic Scheduler"]

        USB <--> ENGINE
        GLITCH -.->|Fault -> Zeroize| VAULT
        VAULT <--> FLASH
        ENGINE <--> VAULT
        ENGINE <--> RADIO
    end

    subgraph RF["915 MHz ISM Air (902-928 MHz)"]
        AIR(("248-Byte Uniform Frames\nOne-Time Routing Tags\nEncrypted Headers + Bodies"))
    end

    CLI <==>|"USB CDC (Newline JSON)"| USB
    RADIO <==>|"SPI0 (GP16-21)"| AIR
```

### 1. Hybrid Post-Quantum In-Person Pairing (`aegis-crypto::pairing`)
Pairing is strictly **in-person with radios OFF** (`RADIO_MUST_BE_OFF` enforced). Private keys and shared secrets never leave the RP2350.

```mermaid
sequenceDiagram
    autonumber
    participant A as Node A (Pico 2 W, RF OFF)
    participant H as Humans + QR / Local File
    participant B as Node B (Pico 2 W, RF OFF)

    Note over A,B: Both boards unlocked via PIN; radios strictly OFF
    A->>A: Generate ephemeral X25519 + ML-KEM-768 keypair + 32B nonce
    A->>H: Export AEGIS1:OFFER (Ed25519_A, X25519_A, MLKEM768_EK_A, Nonce_A)
    H->>B: Carry OFFER via multi-part QR or local file
    B->>B: Verify lengths; ML-KEM-768 Encapsulate(EK_A) -> (CT, SS_pq)<br/>X25519 DH -> SS_cl; Compute T = SHA256("AEGIS-PAIR-v2" || OFFER || RESP)<br/>Sign T with Ed25519_B; Derive RootKey0 & SAS_6words
    B->>H: Export AEGIS1:RESPONSE (Ed25519_B, X25519_B, MLKEM768_CT, Nonce_B, Sig_B)
    H->>A: Carry RESPONSE back to A
    A->>A: Verify Sig_B; ML-KEM-768 Decapsulate(CT) -> SS_pq<br/>X25519 DH -> SS_cl; Derive identical T, RootKey0, SAS_6words
    A->>H: Display 6-word SAS + 16-hex fingerprint
    B->>H: Display 6-word SAS + 16-hex fingerprint
    Note over H: Humans compare 6-word SAS aloud!<br/>Mismatch = abort & zeroize immediately.
    A->>H: Export AEGIS1:CONFIRM (HMAC-SHA256 over T || "A")
    B->>H: Export AEGIS1:CONFIRM (HMAC-SHA256 over T || "B")
    Note over A,B: Both verify peer CONFIRM, commit encrypted Double Ratchet<br/>initial state to flash vault, and zeroize ephemeral KEM/DH keys.
```

- **Key Derivation:**
  - `IKM = X25519_SS (32 B) || MLKEM768_SS (32 B)` (rejects all-zero X25519 output).
  - `T = SHA256("AEGIS-PAIR-v2" || offer_bytes || response_core_bytes)`
  - `RK_0 = HKDF-SHA256(salt = T, ikm = IKM, info = "AEGIS-DR-ROOT-v2")`
  - Initial Header Keys (`HK_AB`, `HK_BA`, `NHK_AB`, `NHK_BA`) derived via domain-separated HKDF labels.
  - Because ML-KEM-768 public key (`1184 B`) and ciphertext (`1088 B`) are carried in-person via multi-frame QR (e.g., 3 crisp Version-10 QR PNGs) or local file transfer, **zero LoRa airtime** is spent on PQ key sizes while gaining **NIST Level 3 post-quantum HNDL protection** from message #1.

### 2. Signal-Style Header-Encrypted Double Ratchet (`aegis-crypto::ratchet`)
- **Symmetric KDF Chain (Per-Message Forward Secrecy):** Every sent/received message advances its 32-byte chain key (`CK -> (CK_next, MK)`) via HMAC-SHA256, immediately zeroizing the old `CK` and deleting `MK` the instant decryption/encryption completes.
- **Asymmetric X25519 DH Ratchet (Post-Compromise Security / Self-Healing):** Whenever a peer replies, a fresh 32-byte ephemeral X25519 public key inside the **encrypted header** triggers a DH ratchet step (`(RK, CK_new, NHK_new) = HKDF(RK, DH(dh_priv, dh_pub_peer))`), healing the session even if RAM state was previously leaked.
- **Skipped-Message Keys:** Bounded ring buffer of up to `MAX_SKIP = 32` skipped `(routing_tag, MK)` entries per contact (encrypted inside the flash vault, zeroized on use or eviction) handles LoRa packet loss/reordering without breaking forward secrecy.
- **Exact-Duplicate Re-ACK Without Retaining `MK`:** Upon authentic decryption and flash commit, `MK` is immediately destroyed and only `BLAKE3(ciphertext_bytes)` (32 B) is kept in a small 8-entry RAM ring buffer per contact. If an identical retry arrives due to a lost ACK, matching the digest safely triggers a fresh encrypted `AUTH_ACK` without re-delivering the text and without keeping any decryption key.

### 3. Uniform 248-Byte Zero-Metadata Wire Frame (`aegis-proto::frame`)
Every packet on the air is **exactly 248 bytes** (fits cleanly inside SX1276's 255-byte FIFO):

| Offset | Size | Layer | Field | Security / Routing Role |
|---:|---:|---|---|---|
| `0..8` | 8 B | Plaintext Stub | `routing_tag` | **Per-packet one-time pseudorandom tag**: `first_8(HMAC(HK, "AEGIS-TAG" \|\| N_be32))` (or `NHK` on DH step; pure CSPRNG for chaff). Zero linkability between consecutive packets; enables $O(1)$ lookup with zero trial-decryption DoS. |
| `8..12` | 4 B | Plaintext Stub | `dedup_id` | 32-bit CSPRNG random ID for relay duplicate cache only (never a counter). |
| `12` | 1 B | Plaintext Stub | `hop_budget` | Remaining relay hops (`0..=2`, default `1`). Only mutable byte; excluded from AAD. |
| `13` | 1 B | Plaintext Stub | `proto_ver` | Fixed `0x02` (`AEGIS v2`). Strict reject on mismatch. |
| `14..74` | 60 B | **AEAD Header** | `enc_hdr` (`44 B + 16 B tag`) | ChaCha20-Poly1305 under `HK`/`NHK`, deterministic nonce `"HDR\0" \|\| N_be64`, AAD = `proto_ver \|\| routing_tag \|\| dedup_id`. Encrypts `dh_pub (32 B) \|\| pn (4 B) \|\| n (4 B) \|\| epoch (4 B)`. |
| `74..246` | 172 B | **AEAD Body** | `enc_body` (`156 B + 16 B tag`) | ChaCha20-Poly1305 under one-time `MK`, nonce `"MSG\0" \|\| N_be64`, AAD = `proto_ver \|\| routing_tag \|\| dedup_id \|\| enc_hdr_tag[0..16]`. Encrypts `msg_type (1 B) \|\| body_len (1 B) \|\| body (0..=154 B) \|\| csprng_padding`. |
| `246..248` | 2 B | Outer Check | `crc16` | CRC-16/CCITT-FALSE (`0x1021`, init `0xFFFF`) over `0..246`; recomputed by relays after decrementing `hop_budget`. |

- **`msg_type` values (always encrypted):**
  - `0x01`: `TEXT_DATA` — up to **154 UTF-8 bytes** per frame.
  - `0x02`: `AUTH_ACK` — `acked_routing_tag (8 B) || acked_dedup_id (4 B) || acked_n (4 B)` + 138 B CSPRNG padding.
  - `0x03`: `RATCHET_SYNC` — explicit DH ratchet step / rekey nudge + CSPRNG padding.
  - `0x04`: `COVER_CHAFF` — indistinguishable dummy frame (`hop_budget = 0` so chaff never consumes relay airtime).

### 4. Encrypted Flash Vault, Duress PIN & RP2350 Hardware Hardening (`aegis-vault` + `aegis-firmware`)
- **Flash Layout (`firmware/memory.x`):**
  - Firmware FLASH capped at `0x003E0000` (3,968 KiB) starting at `0x10000000`.
  - Top **128 KiB** (`0x003E0000..0x00400000`) exclusively owned by a single async `storage` task using `sequential-storage`.
- **Two-Record Vault Architecture:**
  - **Key `0x01` (`VaultMeta`, unencrypted small header, 128 B):** magic/version, random 32-byte Argon2id salt, `failed_unlock_count`, `max_failed_unlocks` (default 5), `duress_enabled` flag, `duress_verifier` (`BLAKE3(Argon2id(duress_pin, salt || "DURESS"))`), `relay_while_locked` flag, `armed_next_boot` one-shot flag, and CRC.
  - **Key `0x02` (`EncryptedVault`, AEAD ciphertext, up to ~12 KiB):** ChaCha20-Poly1305 encrypted blob (fresh 96-bit TRNG nonce per write) containing Ed25519 private signing key, up to 16 contacts (peer Ed25519 pubkey, Double Ratchet state, skipped-key ring, blocked flag), and optional `mesh_rf_key` for FHSS.
- **Unlock & Anti-Tamper Semantics:**
  - Every cold boot starts **LOCKED** (`vault_kek = None`).
  - `unlock` computes `Argon2id(pin, salt || chip_uid, m=64 KiB, t=4, p=1)` (~350–500 ms on 150 MHz Cortex-M33).
  - First checks `duress_verifier` in constant time: **if Duress PIN matches**, silently wipes Key `0x02` and all flash sectors in `0x003E0000..0x00400000`, zeroes RAM, initializes a clean empty decoy vault, and returns `ok: true` with 0 contacts!
  - Otherwise attempts AEAD decrypt of `EncryptedVault`. On failure: atomically increments & commits `failed_unlock_count` BEFORE replying `UNLOCK_FAILED` with exponential delay. At `failed_unlock_count >= max_failed_unlocks`: **automatically erases the entire 128 KiB vault region and zeroes RAM (`VAULT_WIPED`)**.
  - Idle timeout (default 15 minutes, configurable) or `lock` / `panic_wipe` immediately zeroizes RAM keys (`zeroize` crate).
- **RP2350 Hardware Defenses:**
  - **Hardware Glitch Detector (`GLITCH_DETECTOR`):** Configured at boot to detect voltage/clock glitching and trigger immediate reset (RAM cleared on startup).
  - **Hybrid Entropy Pool:** RP2350 hardware TRNG (`sample_count = 200`, all health checks enabled) seeds and periodically re-seeds a RAM-only `ChaCha20Rng` pool. Any TRNG health fault fails closed (`RNG_FAULT`), blocking keygen/TX.
  - **Zero WiFi / Zero BLE:** No `cyw43`, no `embassy-net`, no WiFi blobs, no TCP sockets.

### 5. Configurable TX Power, Mesh-Keyed FHSS & Opt-in Cover Traffic (`aegis-firmware::radio`)
- **Configurable TX Power (`+2 dBm` default, `+2..=+20 dBm` range):**
  - Stored in runtime RF config (resets to `+2 dBm` on cold boot unless explicitly raised via `rf_config_set` after operator antenna check).
  - Uses SX1276 `PA_BOOST` (`tx_boost = true`); `+2..=+17 dBm` uses standard PA_DAC, `+18..=+20 dBm` enables SX1276 high-power `+20 dBm` PA_DAC mode with duty-cycle awareness (≤1% recommended at +20 dBm for thermal safety).
  - All TX classes (DATA, ACK, Relay, Cover) pass through one single private `transmit_checked()` function enforcing CAD (Listen-Before-Talk, up to 5 attempts, 20–100 ms jitter, max 800 ms backoff).
- **Modulation Presets (Matched Across Mesh):**
  - `fast` (default): `SF7 / BW500 / CR 4/5 / pre8 / sync 0x12` (~87 ms per 248 B frame; low airtime, LPI-friendly).
  - `balanced`: `SF9 / BW500 / CR 4/5 / pre8 / sync 0x12` (~260 ms per 248 B frame; ~5 dB extra link budget).
  - `long`: `SF10 / BW500 / CR 4/5 / pre8 / sync 0x12` (~480 ms per 248 B frame; extended field range while preserving ≥500 kHz digital-modulation bandwidth under FCC §15.247).
- **RF Stealth Modes:**
  1. **`fixed` (Default bring-up & EMCON):** `915.0 MHz`, strictly zero idle emissions.
  2. **`fhss` (Authenticated 50-Channel Frequency Hopping):**
     - 50 channels across `902.5–927.0 MHz` (500 kHz spacing, FCC Part 15.247 compliant).
     - Channel for 2-second time slot `s = unix_ms / 2000`:
       `ch(s) = u32::from_be_bytes(BLAKE3_keyed(mesh_rf_key, "AEGIS-FHSS-v2" || s.to_be_bytes())[0..4]) % 50`.
     - Requires synced UTC clock; TX avoids starting within the final 150 ms of a slot boundary so frames never straddle a hop.
     - Relays holding `mesh_rf_key` hop in lockstep and forward opaque 248 B frames without holding any pairwise E2E keys.
  3. **`cover_traffic` (Opt-in, default `false`):**
     - Sends 248 B indistinguishable CSPRNG chaff frames (`hop_budget = 0`) on a randomized Poisson cadence (configurable mean interval `15..120 s`), and optionally paces real outgoing messages into those slots to flatten timing metadata.

---

## Proposed Changes (Clean-Room Workspace Layout)

All code will be written fresh inside `/home/gobrowse/code/LoRa_Improved` with `#![forbid(unsafe_code)]` across all protocol/crypto/vault crates.

### Workspace Root & Toolchain
---
#### [NEW] Cargo.toml
Workspace manifest uniting `crates/aegis-crypto`, `crates/aegis-proto`, `crates/aegis-vault`, `crates/aegis-node`, and `firmware`, with `opt-level = "s"` and `lto = true` for embedded release builds.

#### [NEW] .gitignore
Ignores `/target/`, `/.venv/`, `__pycache__/`, `*.py[cod]`, `/.aegis-local/`, and `*.uf2`/`*.elf` build outputs so no local vault files, pairing QR exports, or ephemeral logs ever touch Git.

---

### Layer 1: Pure `no_std` Cryptography (`crates/aegis-crypto`)
---
#### [NEW] crates/aegis-crypto/Cargo.toml
`no_std` crate depending only on vetted RustCrypto & dalek crates (`chacha20poly1305`, `x25519-dalek`, `ed25519-dalek`, `ml-kem`, `hkdf`, `hmac`, `sha2`, `blake3`, `argon2`, `subtle`, `zeroize`, `rand_chacha`), zero heap allocations.

#### [NEW] crates/aegis-crypto/src/lib.rs
Crate root with `#![no_std]` and `#![forbid(unsafe_code)]`, re-exporting pairing, ratchet, kdf, and csprng modules.

#### [NEW] crates/aegis-crypto/src/csprng.rs
Hardware-seeded `ChaCha20Rng` entropy pool with periodic reseed interface and fail-closed health state.

#### [NEW] crates/aegis-crypto/src/pairing.rs
Hybrid **ML-KEM-768 + X25519 + Ed25519** pairing state machine (`Offer`, `Response`, `Confirm` binary codecs + `AEGIS1:` base64url framing, 6-word SAS generator from 256-word unambiguous wordlist, strict transcript verification, automatic zeroization of ephemeral secrets).

#### [NEW] crates/aegis-crypto/src/ratchet.rs
Signal-style **Header-Encrypted Double Ratchet** (`RatchetState`, per-message symmetric KDF chain, X25519 DH ratchet step, `routing_tag` 32-step lookahead table for current & next header keys, bounded `MAX_SKIP = 32` skipped-key store, immediate `MK` zeroization).

---

### Layer 2: Uniform Zero-Metadata Wire Codec & Relay Engine (`crates/aegis-proto`)
---
#### [NEW] crates/aegis-proto/Cargo.toml
`no_std`, `#![forbid(unsafe_code)]`, depends on `aegis-crypto` and `heapless`.

#### [NEW] crates/aegis-proto/src/frame.rs
Constant **248-byte** frame encoder/decoder, CRC-16/CCITT-FALSE (`0x1021`/`0xFFFF`), header/body AEAD seal & open helpers, CSPRNG padding, and `TEXT_DATA` / `AUTH_ACK` / `RATCHET_SYNC` / `COVER_CHAFF` inner body codecs.

#### [NEW] crates/aegis-proto/src/relay.rs
Zero-trust 1-to-2 hop managed flooding state machine: 64-entry content-digest dedup cache (8 s TTL), 100–300 ms randomized listen-before-rebroadcast jitter, cancellation on lower-hop duplicate observation, and chaff (`hop_budget == 0`) non-forwarding.

#### [NEW] crates/aegis-proto/src/fhss.rs
Deterministic 50-channel US 902–928 MHz FHSS channel schedule (`BLAKE3` keyed PRF over 2-second UTC slots) + slot-boundary TX guard math.

---

### Layer 3: Encrypted At-Rest Flash Vault (`crates/aegis-vault`)
---
#### [NEW] crates/aegis-vault/Cargo.toml
`no_std`, `#![forbid(unsafe_code)]`, depends on `aegis-crypto` and `heapless`.

#### [NEW] crates/aegis-vault/src/vault.rs
`VaultMeta` (unencrypted salt + failed-unlock counter + constant-time duress verifier + armed-next-boot flag) and `EncryptedVault` (AEAD-encrypted identity, up to 16 contacts with Double Ratchet states, `mesh_rf_key`, and RF defaults). Implements Argon2id KEK derivation (`64 KiB`, `t=4`), duress wipe path, brute-force auto-wipe threshold, and atomic stage/commit durability traits.

---

### Layer 4: Transport-Independent Node Engine (`crates/aegis-node`)
---
#### [NEW] crates/aegis-node/Cargo.toml
Combines `aegis-crypto`, `aegis-proto`, and `aegis-vault` into a hardware-agnostic `no_std` state machine testable natively on Linux x86_64.

#### [NEW] crates/aegis-node/src/engine.rs
Full node controller: lock/unlock/duress/panic-wipe lifecycle, idle auto-lock timer, pairing ceremony enforcement (`RADIO_MUST_BE_OFF`), $O(1)$ `routing_tag` dispatch, Double Ratchet send/receive + 8-entry ciphertext-digest duplicate re-ACK cache, bounded 3×12 s retry tracker, local contact blocking, relay scheduling, and cover-traffic slot pacing.

---

### Layer 5: RP2350 Embassy Firmware (`firmware`)
---
#### [NEW] firmware/Cargo.toml
RP2350 `thumbv8m.main-none-eabihf` crate using `embassy-rp` (`rp235xa`), `embassy-executor`, `embassy-time`, `embassy-sync`, `embassy-usb`, `lora-phy` (pinned SX1276 500 kHz errata-fixed rev), and `sequential-storage`. **Zero `cyw43` or `embassy-net` dependencies.** Feature flags: `radio` (production SX1276 image) and default `bench-noradio` (USB/vault/pairing testing before radio wiring).

#### [NEW] firmware/memory.x & firmware/build.rs
RP2350 secure-ARM linker script reserving top **128 KiB** (`0x003E0000..0x00400000`) for encrypted `sequential-storage` vault.

#### [NEW] firmware/src/{main,board,glitch,storage,radio,usb,runtime}.rs
- `board.rs`: Fixed SPI0 pin map (`GP16–GP21`, `CS=GP17`, `RST=GP20`, `DIO0=GP21`) and DMA/TRNG/USB IRQs.
- `glitch.rs`: Configures RP2350 `GLITCH_DETECTOR` at boot + TRNG (`sample_count = 200`, all health checks enabled) → `ChaCha20Rng` pool.
- `storage.rs`: Single async flash owner over `0x003E0000..0x00400000`, supporting atomic writes and full-region cryptographic sector erase (`wipe_all`).
- `radio.rs`: Single async SX1276 task implementing centralized `transmit_checked()` with configurable `+2..+20 dBm` gate, CAD backoff, modulation presets (`fast`/`balanced`/`long`), `fixed` vs `fhss` 50-channel hopping, and continuous RX.
- `usb.rs`: Independent USB CDC RX and TX tasks with strict newline-delimited JSON contract (1024 B request / 4096 B reply limits, never stalls replies behind RX).
- `runtime.rs`: Drives `aegis-node` engine, timers (retry, relay jitter, FHSS slot tick, cover traffic, idle auto-lock), and storage commit handshakes.

---

### Layer 6: Thin Security-Hardened Host Client (`host/aegis_host`)
---
#### [NEW] host/pyproject.toml & host/aegis_host/{__main__,serial_link,pairing,vault_history,tui}.py
- Pure thin client: **never holds or derives messaging keys**.
- `serial_link.py`: Exclusive port locking (`PORT_BUSY`), dynamic board discovery by USB serial + live `status` label, bounded timeouts, interleaved async event handling.
- `pairing.py`: Multi-part QR PNG encoder/decoder (`zxing-cpp` + Pillow + NumPy) & local file carrier for `AEGIS1:` ML-KEM-768 offers/responses/confirmations + prominent 6-word SAS confirmation prompt.
- `vault_history.py`: **RAM-only ephemeral history by default**; opt-in `--history encrypted` mode using AEAD-encrypted local files (`0600` perms, Argon2id KEK).
- `tui.py`: Curses station console showing lock state, RF mode (`FIXED`/`FHSS`, power dBm, cover traffic), ratchet health, delivery status (`Sending...` / `Authenticated ACK` / `Unconfirmed`), and one-key `/lock` and `/panic-wipe`.

---

## Phased Execution Roadmap (Strict Gate-by-Gate Build)

We build bottom-up and verify every gate before moving on:

| Phase | Milestone | Hardware Required | Definition of Done (Gate) |
|---|---|---|---|
| **Phase 0** | **Git Init, Workspace & Bench USB/Vault Bring-Up** | 1–3 unwired Pico 2 Ws on USB | `git init -b main`; `cargo test` passes native `aegis-crypto` + `aegis-vault`; `bench-noradio` UF2 flashes cleanly; USB `status`, `provision`, `unlock`, wrong-PIN lockout wipe, `duress_pin` wipe, and `lock` verified on real RP2350! |
| **Phase 1** | **Radio Wiring & SPI/RF Bring-Up** | 3 wired Pico 2 W + RFM95W #3072 with 915 MHz antennas | All 3 nodes read SX1276 `RegVersion == 0x12`; `+2 dBm` default verified; `rf_power_set` (+2..+20 dBm) verified via driver SPI trace; manual ping/RX works across A, B, C; 5-min idle silence shows 0 TX. |
| **Phase 2** | **Hybrid Post-Quantum Pairing & Encrypted Direct Messaging** | Nodes A & B | In-person ML-KEM-768 + X25519 + Ed25519 ceremony completes with radios OFF and matching 6-word SAS; A↔B exchange constant 248 B Double-Ratchet messages with authenticated ACKs; tampered headers/bodies/replays rejected; reboot preserves ratchet without nonce reuse; captured old ciphertext undecryptable after key deletion. |
| **Phase 3** | **Zero-Trust 3-Node Relay** | Nodes A, B, C (B headless on power bank or bench) | A↔C exchange succeeds via blind relay B (`relay_while_locked` + `armed_next_boot` tested); B forwards 248 B opaque bytes with zero A/C keys; dedup cache prevents loops while allowing 12 s retries. |
| **Phase 4** | **Stealth RF: 50-Channel FHSS & Opt-in Cover Traffic** | Nodes A, B, C | Nodes import shared `mesh_rf_key`, switch to `fhss` mode, and exchange relayed A↔C messages while hopping 50 channels (902.5–927.0 MHz every 2 s); opt-in `cover_traffic` emits indistinguishable 248 B chaff frames without disrupting real delivery. |
| **Phase 5** | **Host TUI, Adversarial Test Suite & Field Polish** | Nodes A, B, C | Multi-board `aegis tui` works in RAM-only & opt-in encrypted history modes; automated 6-direction regression, adversarial fuzz/boundary, glitch-detector smoke, and field power-scaling tests pass. |

---

## Verification Plan

### Automated Host-Native Tests (No Hardware Required)
Run across all protocol, crypto, vault, and engine crates on `x86_64-unknown-linux-gnu`:
```sh
cargo test --workspace --exclude aegis-firmware
```
Required test suites (real behavior tests, never tautological mocks):
1. **`aegis-crypto`:** ML-KEM-768 + X25519 + Ed25519 round-trip, tampered offer/response/signature/SAS rejection, Double Ratchet 100-message ping-pong, out-of-order skipped-key delivery (`MAX_SKIP=32`), immediate post-decrypt key destruction (re-decryption fails), DH ratchet self-healing after simulated state compromise.
2. **`aegis-proto`:** Exact 248-byte constant length across 1 B text, 154 B text, ACK, Ratchet-Sync, and Cover Chaff; CRC-16 vector (`"123456789" -> 0x29B1`); bit-flip in every header/body/tag byte fails AEAD; hop-only decrement succeeds; relay 8 s cache vs 12 s retry timing; 50-channel FHSS determinism and slot-boundary guard.
3. **`aegis-vault`:** Argon2id unlock round-trip, wrong PIN increments persisted counter and auto-wipes at threshold, duress PIN silently erases real vault and exposes clean decoy state, simulated interrupted flash write preserves previous committed ratchet state (no nonce reuse or state corruption).
4. **`aegis-node`:** End-to-end 3-node simulated network (A ↔ blind locked relay B ↔ C) verifying exact-once delivery, duplicate retry re-ACK after `MK` deletion, local blocking, idle auto-lock, and `RADIO_MUST_BE_OFF` pairing guard.
5. **`host` Python tests (`pytest`):** Multi-part `AEGIS1:` QR encode/decode round-trip, RAM-only zero-disk-write verification, opt-in encrypted history round-trip, serial framing/interleaved event handling.

### Hardware-in-the-Loop Verification (On 3× Pico 2 W + RFM95W)
1. **Firmware Build Check:**
   ```sh
   cargo build -p aegis-firmware --release --target thumbv8m.main-none-eabihf --features radio
   ```
2. **Vault & Anti-Capture Bench Test:** Provision Node A with PIN + Duress PIN → verify `status` shows `LOCKED` after USB replug → verify 5 wrong PINs wipe flash → re-provision → verify Duress PIN silently wipes real contacts.
3. **RF Six-Direction Regression & Stealth Verification:**
   - All 6 directed links (`A↔B`, `B↔C`, `A↔C`) deliver byte-exact 1 B and 154 B messages with authenticated ACKs at `+2 dBm` default.
   - Relay isolation test: B locked (`relay_while_locked=true`), A↔C out-of-direct-range succeeds only when B is powered.
   - FHSS verification: enable `fhss` on all 3 nodes with shared `mesh_rf_key` → verify A↔C succeeds; change 1 bit of `mesh_rf_key` on C → verify C hears zero packets.
   - Cover traffic & EMCON checks: verify 0 TX over 10 min in default EMCON mode; verify steady 248 B frames with `hop_budget=0` when `cover_traffic` is enabled.

### Manual Verification (User Hardware Actions)
- Visually inspect all solder joints and multimeter-verify continuity + zero `3V3(OUT)↔GND` short on all 3 assembled nodes using the wiring diagram above before plugging in USB.
- Confirm 915 MHz spring antennas are soldered onto all 3 breakouts before enabling radio TX or testing power above `+2 dBm`.
- Copy generated `rp2350-arm-s` `.uf2` images onto each Pico 2 W's `RP2350` BOOTSEL drive one board at a time.
