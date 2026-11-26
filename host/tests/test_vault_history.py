"""Tests for RFC 8439 ChaCha20-Poly1305, RAM-only history, and encrypted vault history."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.vault_history import (
    EncryptedVaultHistory,
    EphemeralHistory,
    VaultIntegrityError,
    aead_chacha20_poly1305_decrypt,
    aead_chacha20_poly1305_encrypt,
    chacha20_block,
    poly1305_mac,
)


class TestVaultHistory(unittest.TestCase):
    def test_rfc8439_section_2_3_2_chacha20_block_vector(self) -> None:
        key = bytes.fromhex(
            "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
        )
        nonce = bytes.fromhex("000000090000004a00000000")
        expected = bytes.fromhex(
            "10f1e7e4d13b5915500fdd1fa32071c4c7d1f4c733c068030422aa9ac3d46c4e"
            "d2826446079faa0914c2d705d98b02a2b5129cd1de164eb9cbd083e8a2503c4e"
        )
        self.assertEqual(chacha20_block(key, 1, nonce), expected)

    def test_rfc8439_section_2_5_2_poly1305_vector(self) -> None:
        msg = b"Cryptographic Forum Research Group"
        otk = bytes.fromhex(
            "85d6be7857556d337f4452fe42d506a80103808afb0db2fd4abff6af4149f51b"
        )
        expected = bytes.fromhex("a8061dc1305136c6c22b8baf0c0127a9")
        self.assertEqual(poly1305_mac(msg, otk), expected)

    def test_rfc8439_section_2_8_2_aead_vector(self) -> None:
        plaintext = (
            b"Ladies and Gentlemen of the class of '99: If I could offer you only "
            b"one tip for the future, sunscreen would be it."
        )
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        key = bytes.fromhex(
            "808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f"
        )
        nonce = bytes.fromhex("070000004041424344454647")

        expected_ct = bytes.fromhex(
            "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6"
            "3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36"
            "92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc"
            "3ff4def08e4b7a9de576d26586cec64b6116"
        )
        expected_tag = bytes.fromhex("1ae10b594f09e26a7e902ecbd0600691")

        ct, tag = aead_chacha20_poly1305_encrypt(key, nonce, plaintext, aad)
        self.assertEqual(ct, expected_ct)
        self.assertEqual(tag, expected_tag)

        recovered = aead_chacha20_poly1305_decrypt(key, nonce, ct, tag, aad)
        self.assertEqual(recovered, plaintext)

        # Tampering with ciphertext, tag, or AAD fails strictly
        bad_ct = bytearray(ct)
        bad_ct[0] ^= 0x01
        with self.assertRaises(VaultIntegrityError):
            aead_chacha20_poly1305_decrypt(key, nonce, bytes(bad_ct), tag, aad)

        bad_tag = bytearray(tag)
        bad_tag[-1] ^= 0x01
        with self.assertRaises(VaultIntegrityError):
            aead_chacha20_poly1305_decrypt(key, nonce, ct, bytes(bad_tag), aad)

        with self.assertRaises(VaultIntegrityError):
            aead_chacha20_poly1305_decrypt(key, nonce, ct, tag, aad + b"\x00")

    def test_ephemeral_history_writes_zero_files_to_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                hist = EphemeralHistory()
                self.assertEqual(hist.mode, "ram")
                hist.add_message(board="node-a", peer="bob", direction="tx", text="secret 1")
                hist.add_message(board="node-a", peer="bob", direction="rx", text="secret 2")
                hist.save()
                self.assertEqual(len(hist.list_messages(peer="bob")), 2)
                self.assertEqual(list(Path(tmp).rglob("*")), [])
                hist.close()
                self.assertEqual(hist.count(), 0)
                self.assertEqual(list(Path(tmp).rglob("*")), [])
            finally:
                os.chdir(cwd)

    def test_encrypted_vault_history_roundtrip_permissions_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault_path = Path(tmp) / "chat.aegis-history"
            # Use lower iterations in unit test for speed while testing real PBKDF2 + AEAD
            hist = EncryptedVaultHistory(vault_path, "correct-horse-battery", iterations=1000)
            hist.add_message(board="node-a", peer="bob", direction="tx", text="meet at 0900")
            hist.add_message(board="node-a", peer="bob", direction="rx", text="roger", status="ACK")
            self.assertTrue(vault_path.is_file())

            mode = stat.S_IMODE(vault_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            # Plaintext must not appear on disk
            raw_on_disk = vault_path.read_bytes()
            self.assertNotIn(b"meet at 0900", raw_on_disk)

            # Re-open with correct passphrase
            reopened = EncryptedVaultHistory(vault_path, "correct-horse-battery", iterations=1000)
            msgs = reopened.list_messages()
            self.assertEqual(len(msgs), 2)
            self.assertEqual(msgs[0].text, "meet at 0900")
            self.assertEqual(msgs[1].status, "ACK")

            # Wrong passphrase fails
            with self.assertRaises(VaultIntegrityError):
                EncryptedVaultHistory(vault_path, "wrong-passphrase", iterations=1000)

            # Bit flip in header/ciphertext/tag fails
            for offset in (10, len(raw_on_disk) // 2, len(raw_on_disk) - 1):
                tampered = bytearray(raw_on_disk)
                tampered[offset] ^= 0x80
                vault_path.write_bytes(bytes(tampered))
                with self.assertRaises(VaultIntegrityError):
                    EncryptedVaultHistory(vault_path, "correct-horse-battery", iterations=1000)


if __name__ == "__main__":
    unittest.main()
