"""Tests for AEGIS1 pairing codec, chunking, .aegis carrier, SAS banner, and QR fallback."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host import pairing
from aegis_host.pairing import (
    CONFIRM_LEN,
    OFFER_LEN,
    PAIRING_VERSION,
    RECORD_CONFIRM,
    RECORD_OFFER,
    RECORD_RESPONSE,
    RESPONSE_LEN,
    SAS_WORDS,
    ChunkReassembler,
    PairingFormatError,
    QrUnavailableError,
    chunk_aegis_string,
    decode_aegis1_record,
    encode_aegis1_record,
    export_aegis_file,
    export_pairing_carrier,
    format_sas_banner,
    import_aegis_file,
    read_qr_pngs,
    reassemble_aegis_chunks,
    write_qr_pngs,
)


def _sample_offer_bytes() -> bytes:
    raw = bytearray(OFFER_LEN)
    raw[0] = RECORD_OFFER
    raw[1] = PAIRING_VERSION
    raw[2:34] = bytes(range(32))
    raw[34:66] = bytes(range(32, 64))
    raw[66 : OFFER_LEN - 32] = b"\xAB" * (OFFER_LEN - 98)
    raw[OFFER_LEN - 32 :] = b"\xCD" * 32
    return bytes(raw)


def _sample_response_bytes() -> bytes:
    raw = bytearray(RESPONSE_LEN)
    raw[0] = RECORD_RESPONSE
    raw[1] = PAIRING_VERSION
    raw[2:34] = b"\x11" * 32
    raw[34:66] = b"\x22" * 32
    raw[66 : RESPONSE_LEN - 96] = b"\x33" * (RESPONSE_LEN - 162)
    raw[RESPONSE_LEN - 96 : RESPONSE_LEN - 64] = b"\x44" * 32
    raw[RESPONSE_LEN - 64 :] = b"\x55" * 64
    return bytes(raw)


def _sample_confirm_bytes(role: int = 0) -> bytes:
    raw = bytearray(CONFIRM_LEN)
    raw[0] = RECORD_CONFIRM
    raw[1] = PAIRING_VERSION
    raw[2:34] = b"\x77" * 32
    raw[34] = role
    raw[35:67] = b"\x88" * 32
    return bytes(raw)


class TestPairing(unittest.TestCase):
    def test_offer_response_confirm_aegis1_roundtrip(self) -> None:
        for raw, expected_kind, expected_type in (
            (_sample_offer_bytes(), "offer", RECORD_OFFER),
            (_sample_response_bytes(), "response", RECORD_RESPONSE),
            (_sample_confirm_bytes(1), "confirm", RECORD_CONFIRM),
        ):
            encoded = encode_aegis1_record(raw)
            self.assertTrue(encoded.startswith("AEGIS1:"))
            self.assertNotIn("=", encoded)
            rec = decode_aegis1_record(encoded)
            self.assertEqual(rec.kind, expected_kind)
            self.assertEqual(rec.record_type, expected_type)
            self.assertEqual(rec.version, PAIRING_VERSION)
            self.assertEqual(rec.raw, raw)

    def test_rejects_malformed_aegis1_strings(self) -> None:
        valid_confirm = encode_aegis1_record(_sample_confirm_bytes())

        with self.assertRaises(PairingFormatError):
            decode_aegis1_record("BADPREFIX:AAAA")

        # Padded base64url must fail
        with self.assertRaises(PairingFormatError):
            decode_aegis1_record(valid_confirm + "=")

        # Non-canonical trailing bits in 67-byte Confirm (67 % 3 == 1 -> rem == 2, low 4 bits must be 0)
        corrupted_tail = valid_confirm[:-1] + "B"  # index 1 -> non-zero low nibble
        with self.assertRaises(PairingFormatError):
            decode_aegis1_record(corrupted_tail)

        # Wrong length / wrong record type / wrong confirm role
        bad_len = bytearray(_sample_confirm_bytes())
        bad_len.append(0)
        with self.assertRaises(PairingFormatError):
            encode_aegis1_record(bytes(bad_len))

        bad_role = bytearray(_sample_confirm_bytes())
        bad_role[34] = 2
        with self.assertRaises(PairingFormatError):
            encode_aegis1_record(bytes(bad_role))

    def test_chunking_and_out_of_order_reassembly(self) -> None:
        offer_str = encode_aegis1_record(_sample_offer_bytes())
        chunks = chunk_aegis_string(offer_str, max_chunk_chars=600)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(chunks[0].startswith("AEGIS-CHUNK:1/3:"))
        self.assertTrue(chunks[1].startswith("AEGIS-CHUNK:2/3:"))
        self.assertTrue(chunks[2].startswith("AEGIS-CHUNK:3/3:"))

        reasm = ChunkReassembler()
        self.assertFalse(reasm.add_chunk(chunks[2]))
        self.assertEqual(reasm.missing_indices, [1, 2])
        self.assertFalse(reasm.add_chunk(chunks[0]))
        # Duplicate identical chunk is idempotent
        self.assertFalse(reasm.add_chunk(chunks[0]))
        self.assertTrue(reasm.add_chunk(chunks[1]))
        self.assertEqual(reasm.reassemble(), offer_str)
        self.assertEqual(reassemble_aegis_chunks(list(reversed(chunks))), offer_str)

    def test_chunk_reassembler_rejects_conflicts_and_incomplete(self) -> None:
        offer_str = encode_aegis1_record(_sample_offer_bytes())
        chunks = chunk_aegis_string(offer_str, max_chunk_chars=600)

        reasm = ChunkReassembler()
        reasm.add_chunk(chunks[0])
        with self.assertRaises(PairingFormatError):
            reasm.reassemble()
        with self.assertRaises(PairingFormatError):
            reasm.add_chunk("AEGIS-CHUNK:1/3:DIFFERENTDATA")
        with self.assertRaises(PairingFormatError):
            reasm.add_chunk("AEGIS-CHUNK:2/4:WRONG_TOTAL")

    def test_aegis_file_export_and_import_json_and_text(self) -> None:
        resp_str = encode_aegis1_record(_sample_response_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "resp.aegis"
            text_path = Path(tmp) / "resp_txt.aegis"
            export_aegis_file(json_path, resp_str, as_json=True, sas_words=SAS_WORDS[:6])
            export_aegis_file(text_path, resp_str, as_json=False)
            self.assertEqual(import_aegis_file(json_path), resp_str)
            self.assertEqual(import_aegis_file(text_path), resp_str)

    def test_sas_banner_and_wordlist(self) -> None:
        self.assertEqual(len(SAS_WORDS), 256)
        self.assertEqual(len(set(SAS_WORDS)), 256)
        banner = format_sas_banner(
            SAS_WORDS[:6],
            fingerprint_hex="0123456789abcdef",
            peer_label="alice",
            strict_wordlist=True,
        )
        self.assertIn("1.ACORN", banner)
        self.assertIn("6.ANCHOR", banner)
        self.assertIn("0123456789abcdef", banner)
        self.assertIn("alice", banner)

    def test_qr_missing_raises_clean_error_and_carrier_falls_back_to_file(self) -> None:
        confirm_str = encode_aegis1_record(_sample_confirm_bytes())
        with (
            mock.patch.object(pairing, "Image", None),
            mock.patch.object(pairing, "zxingcpp", None),
            tempfile.TemporaryDirectory() as tmp,
        ):
            self.assertFalse(pairing.qr_backends_available())
            with self.assertRaises(QrUnavailableError):
                write_qr_pngs(confirm_str, tmp)
            with self.assertRaises(QrUnavailableError):
                read_qr_pngs([Path(tmp) / "missing.png"])

            carrier = export_pairing_carrier(
                confirm_str,
                Path(tmp) / "confirm_out",
                prefer_qr=True,
            )
            self.assertEqual(carrier["mode"], "file")
            saved_path = Path(carrier["paths"][0])
            self.assertTrue(saved_path.is_file())
            self.assertEqual(import_aegis_file(saved_path), confirm_str)


if __name__ == "__main__":
    unittest.main()
