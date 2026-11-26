"""RAM-only ephemeral history (default) and opt-in encrypted local vault history.

Uses pure-Python stdlib RFC 8439 ChaCha20-Poly1305 + PBKDF2-HMAC-SHA256 so
zero external C dependencies are required.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import struct
import time
from typing import Any

_CHACHA_CONSTANTS = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
_POLY1305_P = (1 << 130) - 5
_POLY1305_R_CLAMP = 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF

VAULT_MAGIC = b"AEGISHIST1"
_HEADER_STRUCT = struct.Struct("<10sI16s12s")
DEFAULT_PBKDF2_ITERATIONS = 600_000
SALT_LEN = 16
NONCE_LEN = 12
TAG_LEN = 16


class VaultHistoryError(Exception):
    """Base error for host history storage."""


class VaultIntegrityError(VaultHistoryError):
    """Raised when decryption/authentication tag verification fails."""


def _rotl32(val: int, shift: int) -> int:
    return ((val << shift) & 0xFFFFFFFF) | (val >> (32 - shift))


def _quarter_round(state: list[int], a: int, b: int, c: int, d: int) -> None:
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 7)


def chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    """Compute one 64-byte RFC 8439 ChaCha20 keystream block."""
    if len(key) != 32:
        raise ValueError(f"ChaCha20 key must be 32 bytes, got {len(key)}")
    if len(nonce) != 12:
        raise ValueError(f"ChaCha20 nonce must be 12 bytes, got {len(nonce)}")
    if not (0 <= counter <= 0xFFFFFFFF):
        raise ValueError(f"ChaCha20 counter out of uint32 range: {counter}")

    initial = [
        *_CHACHA_CONSTANTS,
        *struct.unpack("<8I", key),
        counter,
        *struct.unpack("<3I", nonce),
    ]
    working = initial.copy()
    for _ in range(10):
        _quarter_round(working, 0, 4, 8, 12)
        _quarter_round(working, 1, 5, 9, 13)
        _quarter_round(working, 2, 6, 10, 14)
        _quarter_round(working, 3, 7, 11, 15)
        _quarter_round(working, 0, 5, 10, 15)
        _quarter_round(working, 1, 6, 11, 12)
        _quarter_round(working, 2, 7, 8, 13)
        _quarter_round(working, 3, 4, 9, 14)

    out_words = ((working[i] + initial[i]) & 0xFFFFFFFF for i in range(16))
    return struct.pack("<16I", *out_words)


def chacha20_encrypt(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    """Encrypt or decrypt ``data`` using RFC 8439 ChaCha20 starting at ``counter``."""
    out = bytearray(len(data))
    block_idx = 0
    for offset in range(0, len(data), 64):
        keystream = chacha20_block(key, (counter + block_idx) & 0xFFFFFFFF, nonce)
        chunk = data[offset : offset + 64]
        for idx, b in enumerate(chunk):
            out[offset + idx] = b ^ keystream[idx]
        block_idx += 1
    return bytes(out)


def poly1305_mac(message: bytes, one_time_key: bytes) -> bytes:
    """Compute a 16-byte RFC 8439 Poly1305 MAC."""
    if len(one_time_key) != 32:
        raise ValueError(f"Poly1305 one-time key must be 32 bytes, got {len(one_time_key)}")
    r = int.from_bytes(one_time_key[:16], "little") & _POLY1305_R_CLAMP
    s = int.from_bytes(one_time_key[16:32], "little")

    acc = 0
    for offset in range(0, len(message), 16):
        block = message[offset : offset + 16]
        n = int.from_bytes(block + b"\x01", "little")
        acc = ((acc + n) * r) % _POLY1305_P

    tag_int = (acc + s) & ((1 << 128) - 1)
    return tag_int.to_bytes(16, "little")


def _pad16(data: bytes) -> bytes:
    rem = len(data) % 16
    return b"" if rem == 0 else b"\x00" * (16 - rem)


def aead_chacha20_poly1305_encrypt(
    key: bytes,
    nonce: bytes,
    plaintext: bytes,
    aad: bytes = b"",
) -> tuple[bytes, bytes]:
    """RFC 8439 AEAD ChaCha20-Poly1305 encryption returning ``(ciphertext, tag)``."""
    otk = chacha20_block(key, 0, nonce)[:32]
    ciphertext = chacha20_encrypt(key, 1, nonce, plaintext)
    mac_data = (
        aad
        + _pad16(aad)
        + ciphertext
        + _pad16(ciphertext)
        + struct.pack("<QQ", len(aad), len(ciphertext))
    )
    tag = poly1305_mac(mac_data, otk)
    return ciphertext, tag


def aead_chacha20_poly1305_decrypt(
    key: bytes,
    nonce: bytes,
    ciphertext: bytes,
    tag: bytes,
    aad: bytes = b"",
) -> bytes:
    """RFC 8439 AEAD ChaCha20-Poly1305 authenticated decryption."""
    if len(tag) != TAG_LEN:
        raise VaultIntegrityError(f"Invalid Poly1305 tag length: {len(tag)}")
    otk = chacha20_block(key, 0, nonce)[:32]
    mac_data = (
        aad
        + _pad16(aad)
        + ciphertext
        + _pad16(ciphertext)
        + struct.pack("<QQ", len(aad), len(ciphertext))
    )
    expected_tag = poly1305_mac(mac_data, otk)
    if not hmac.compare_digest(tag, expected_tag):
        raise VaultIntegrityError("AEAD authentication tag mismatch (wrong passphrase or tampered vault)")
    return chacha20_encrypt(key, 1, nonce, ciphertext)


@dataclass(frozen=True, slots=True)
class HistoryMessage:
    """Single message entry stored in host UI history."""

    ts_ms: int
    board: str
    peer: str
    direction: str  # "tx" | "rx" | "sys"
    text: str
    status: str = ""


class EphemeralHistory:
    """Default RAM-only host message history (performs ZERO filesystem writes)."""

    mode = "ram"

    def __init__(self, *, max_entries: int | None = 2000) -> None:
        self._entries: deque[HistoryMessage] = deque(maxlen=max_entries)

    def add_message(
        self,
        *,
        board: str,
        peer: str,
        direction: str,
        text: str,
        status: str = "",
        ts_ms: int | None = None,
    ) -> HistoryMessage:
        entry = HistoryMessage(
            ts_ms=int(time.time() * 1000) if ts_ms is None else ts_ms,
            board=board,
            peer=peer,
            direction=direction,
            text=text,
            status=status,
        )
        self._entries.append(entry)
        return entry

    def list_messages(self, *, peer: str | None = None, board: str | None = None) -> list[HistoryMessage]:
        return [
            item
            for item in self._entries
            if (peer is None or item.peer == peer) and (board is None or item.board == board)
        ]

    def clear(self) -> None:
        self._entries.clear()

    def count(self) -> int:
        return len(self._entries)

    def save(self) -> None:
        """No-op for RAM-only history (zero disk writes)."""

    def close(self) -> None:
        self._entries.clear()


class EncryptedVaultHistory(EphemeralHistory):
    """Opt-in encrypted local history stored with PBKDF2-HMAC-SHA256 + ChaCha20-Poly1305."""

    mode = "encrypted"

    def __init__(
        self,
        path: str | Path,
        passphrase: str,
        *,
        iterations: int = DEFAULT_PBKDF2_ITERATIONS,
        max_entries: int | None = 2000,
        auto_load: bool = True,
        auto_save: bool = True,
    ) -> None:
        if not passphrase:
            raise ValueError("Passphrase must be non-empty for encrypted history vault")
        if iterations < 1:
            raise ValueError("PBKDF2 iterations must be >= 1")
        super().__init__(max_entries=max_entries)
        self.path = Path(path)
        self._passphrase = passphrase
        self._iterations = iterations
        self._auto_save = auto_save
        if auto_load and self.path.exists():
            self.load()

    @staticmethod
    def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
        return hashlib.pbkdf2_hmac(
            "sha256",
            passphrase.encode("utf-8"),
            salt,
            iterations,
            dklen=32,
        )

    def add_message(
        self,
        *,
        board: str,
        peer: str,
        direction: str,
        text: str,
        status: str = "",
        ts_ms: int | None = None,
    ) -> HistoryMessage:
        entry = super().add_message(
            board=board,
            peer=peer,
            direction=direction,
            text=text,
            status=status,
            ts_ms=ts_ms,
        )
        if self._auto_save:
            self.save()
        return entry

    def load(self) -> list[HistoryMessage]:
        """Load and authenticate history records from ``self.path``."""
        blob = self.path.read_bytes()
        if len(blob) < _HEADER_STRUCT.size + TAG_LEN:
            raise VaultIntegrityError("Encrypted history file is truncated")
        header = blob[: _HEADER_STRUCT.size]
        magic, iterations, salt, nonce = _HEADER_STRUCT.unpack(header)
        if magic != VAULT_MAGIC:
            raise VaultIntegrityError("Invalid encrypted history magic")
        if iterations < 1:
            raise VaultIntegrityError(f"Invalid PBKDF2 iteration count: {iterations}")

        ciphertext = blob[_HEADER_STRUCT.size : -TAG_LEN]
        tag = blob[-TAG_LEN:]
        key = self._derive_key(self._passphrase, salt, iterations)
        plaintext = aead_chacha20_poly1305_decrypt(key, nonce, ciphertext, tag, aad=header)

        try:
            doc = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VaultIntegrityError(f"Corrupt decrypted history payload: {exc}") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("messages"), list):
            raise VaultIntegrityError("Invalid decrypted history schema")

        self._entries.clear()
        for raw in doc["messages"]:
            self._entries.append(
                HistoryMessage(
                    ts_ms=int(raw["ts_ms"]),
                    board=str(raw["board"]),
                    peer=str(raw["peer"]),
                    direction=str(raw["direction"]),
                    text=str(raw["text"]),
                    status=str(raw.get("status", "")),
                )
            )
        return list(self._entries)

    def save(self) -> None:
        """Encrypt and atomically write history to ``self.path`` with ``0o600`` permissions."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass

        salt = secrets.token_bytes(SALT_LEN)
        nonce = secrets.token_bytes(NONCE_LEN)
        header = _HEADER_STRUCT.pack(VAULT_MAGIC, self._iterations, salt, nonce)
        key = self._derive_key(self._passphrase, salt, self._iterations)
        payload_dict: dict[str, Any] = {
            "version": 1,
            "messages": [asdict(item) for item in self._entries],
        }
        plaintext = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")
        ciphertext, tag = aead_chacha20_poly1305_encrypt(key, nonce, plaintext, aad=header)
        blob = header + ciphertext + tag

        tmp_path = self.path.with_name(f".{self.path.name}.{secrets.token_hex(6)}.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def clear(self) -> None:
        super().clear()
        if self._auto_save and self.path.exists():
            self.save()

    def close(self) -> None:
        if self._auto_save:
            self.save()
        super().clear()
