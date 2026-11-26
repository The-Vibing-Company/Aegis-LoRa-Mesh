"""Tests for ELF32 ARM -> RP2350 UF2 conversion and verification."""

from __future__ import annotations

from pathlib import Path
import struct
import sys
import tempfile
import unittest

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.uf2 import (
    ELFCLASS32,
    ELFDATA2LSB,
    EM_ARM,
    PT_LOAD,
    RP2350_ABSOLUTE_ADDR,
    RP2350_ABSOLUTE_FAMILY_ID,
    RP2350_ARM_S_FAMILY_ID,
    RP2350_E10_FILL_BYTE,
    RP2350_E10_NUM_BLOCKS,
    UF2_BLOCK_SIZE,
    UF2_EXTENSION_RP2_IGNORE_BLOCK,
    UF2_FLAG_EXTENSION_TAGS_PRESENT,
    UF2_FLAG_FAMILY_ID_PRESENT,
    UF2_MAGIC_END,
    UF2_MAGIC_START0,
    UF2_MAGIC_START1,
    Uf2Error,
    convert_elf_to_uf2,
    elf_bytes_to_uf2,
    verify_uf2,
)


def _build_minimal_elf32_arm(segments: list[tuple[int, int, bytes, int]]) -> bytes:
    """Build a minimal little-endian ELF32 ARM executable.

    Each tuple in ``segments`` is ``(p_vaddr, p_paddr, file_data, p_memsz)``.
    """
    ehdr_size = 52
    phdr_size = 32
    phoff = ehdr_size
    data_offset = ehdr_size + phdr_size * len(segments)

    blob = bytearray(data_offset)
    phdrs = bytearray()
    cur_off = data_offset

    for vaddr, paddr, seg_data, memsz in segments:
        filesz = len(seg_data)
        seg_off = cur_off if filesz > 0 else 0
        phdrs.extend(
            struct.pack(
                "<IIIIIIII",
                PT_LOAD,
                seg_off,
                vaddr,
                paddr,
                filesz,
                memsz,
                5,  # PF_R | PF_X
                4,
            )
        )
        if filesz > 0:
            blob.extend(seg_data)
            cur_off += filesz

    e_ident = b"\x7fELF" + bytes([ELFCLASS32, ELFDATA2LSB, 1]) + b"\x00" * 9
    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        e_ident,
        2,  # ET_EXEC
        EM_ARM,
        1,  # EV_CURRENT
        segments[0][0] if segments else 0x10000000,
        phoff,
        0,  # e_shoff
        0x05000000,  # EABI5
        ehdr_size,
        phdr_size,
        len(segments),
        0,
        0,
        0,
    )
    blob[0:ehdr_size] = ehdr
    blob[ehdr_size:data_offset] = phdrs
    return bytes(blob)


class TestUf2(unittest.TestCase):
    def test_single_segment_with_e10_errata_and_padding(self) -> None:
        code = bytes(range(256)) + b"\xAA\xBB\xCC"  # 259 bytes -> 2 blocks
        elf = _build_minimal_elf32_arm([(0x10000000, 0x10000000, code, len(code))])
        uf2 = elf_bytes_to_uf2(elf)

        # 1 E10 block + 2 code blocks = 3 blocks * 512 bytes
        self.assertEqual(len(uf2), 3 * UF2_BLOCK_SIZE)
        info = verify_uf2(uf2)
        self.assertEqual(info.num_blocks, 3)
        self.assertTrue(info.has_e10_errata_block)
        self.assertEqual(info.min_target_addr, 0x10000000)
        self.assertEqual(info.max_target_addr, 0x10000100)
        self.assertEqual(info.family_ids, (RP2350_ABSOLUTE_FAMILY_ID, RP2350_ARM_S_FAMILY_ID))

        # Inspect block 0 (picotool RP2350-E10 absolute ignore block)
        b0 = struct.unpack_from("<IIIIIIII", uf2, 0)
        self.assertEqual(b0[0], UF2_MAGIC_START0)
        self.assertEqual(b0[1], UF2_MAGIC_START1)
        self.assertEqual(
            b0[2],
            UF2_FLAG_FAMILY_ID_PRESENT | UF2_FLAG_EXTENSION_TAGS_PRESENT,
        )
        self.assertEqual(b0[3], RP2350_ABSOLUTE_ADDR)
        self.assertEqual(b0[4], 256)
        self.assertEqual(b0[5], 0)
        self.assertEqual(b0[6], RP2350_E10_NUM_BLOCKS)
        self.assertEqual(b0[7], RP2350_ABSOLUTE_FAMILY_ID)
        self.assertEqual(uf2[32 : 32 + 256], bytes([RP2350_E10_FILL_BYTE]) * 256)
        self.assertEqual(
            struct.unpack_from("<I", uf2, 32 + 256)[0],
            UF2_EXTENSION_RP2_IGNORE_BLOCK,
        )
        self.assertEqual(struct.unpack_from("<I", uf2, 508)[0], UF2_MAGIC_END)

        # Inspect block 1 (first per-family payload block: block_no=0, num_blocks=2)
        b1_offset = UF2_BLOCK_SIZE
        b1 = struct.unpack_from("<IIIIIIII", uf2, b1_offset)
        self.assertEqual(b1[3], 0x10000000)
        self.assertEqual(b1[5], 0)
        self.assertEqual(b1[6], 2)
        self.assertEqual(b1[7], RP2350_ARM_S_FAMILY_ID)

        # Inspect block 2 (zero-padded tail, block_no=1, num_blocks=2)
        b2_offset = 2 * UF2_BLOCK_SIZE
        b2 = struct.unpack_from("<IIIIIIII", uf2, b2_offset)
        self.assertEqual(b2[3], 0x10000100)
        self.assertEqual(b2[5], 1)
        self.assertEqual(b2[6], 2)
        self.assertEqual(b2[7], RP2350_ARM_S_FAMILY_ID)
        self.assertEqual(uf2[b2_offset + 32 : b2_offset + 35], b"\xAA\xBB\xCC")
        self.assertEqual(uf2[b2_offset + 35 : b2_offset + 288], b"\x00" * 253)

    def test_uses_paddr_lma_and_skips_nobits_bss(self) -> None:
        # Simulate .text in flash, .data VMA in SRAM (0x20000000) with LMA in flash (0x10000200),
        # and .bss with p_filesz == 0.
        text = b"\x01\x02\x03\x04" * 16
        data_lma = b"\xDE\xAD\xBE\xEF"
        elf = _build_minimal_elf32_arm(
            [
                (0x10000000, 0x10000000, text, len(text)),
                (0x20000000, 0x10000204, data_lma, len(data_lma)),
                (0x20000010, 0x20000010, b"", 1024),
            ]
        )
        uf2 = elf_bytes_to_uf2(elf)
        info = verify_uf2(uf2)
        self.assertEqual(info.num_blocks, 3)  # E10 + 0x10000000 + 0x10000200
        b2 = uf2[2 * UF2_BLOCK_SIZE :]
        target_addr = struct.unpack_from("<I", b2, 12)[0]
        self.assertEqual(target_addr, 0x10000200)
        # Placed at offset 4 inside the 256-byte page
        self.assertEqual(b2[32 + 4 : 32 + 8], data_lma)

    def test_verify_rejects_corrupted_blocks(self) -> None:
        elf = _build_minimal_elf32_arm([(0x10000000, 0x10000000, b"\x11" * 32, 32)])
        valid = bytearray(elf_bytes_to_uf2(elf))

        # Corrupt magicEnd
        bad_end = bytearray(valid)
        bad_end[508] ^= 0xFF
        with self.assertRaises(Uf2Error):
            verify_uf2(bytes(bad_end))

        # Corrupt blockNo
        bad_cnt = bytearray(valid)
        struct.pack_into("<I", bad_cnt, 512 + 20, 99)
        with self.assertRaises(Uf2Error):
            verify_uf2(bytes(bad_cnt))

        # Shifted payload blockNo (starting at 1 with numBlocks=M+1) must be rejected
        shifted = bytearray(valid)
        struct.pack_into("<II", shifted, 512 + 20, 1, 2)
        with self.assertRaises(Uf2Error):
            verify_uf2(bytes(shifted))

        # Missing E10 errata block
        no_e10 = elf_bytes_to_uf2(elf, include_e10_errata=False)
        with self.assertRaises(Uf2Error):
            verify_uf2(no_e10, require_e10_errata=True)
        self.assertFalse(verify_uf2(no_e10, require_e10_errata=False).has_e10_errata_block)

    def test_convert_elf_to_uf2_file_roundtrip(self) -> None:
        elf = _build_minimal_elf32_arm([(0x10000000, 0x10000000, b"AEGIS-TEST", 10)])
        with tempfile.TemporaryDirectory() as tmp:
            elf_path = Path(tmp) / "firmware.elf"
            uf2_path = Path(tmp) / "out" / "firmware.uf2"
            elf_path.write_bytes(elf)
            info = convert_elf_to_uf2(elf_path, uf2_path)
            self.assertTrue(uf2_path.is_file())
            self.assertEqual(info.num_blocks, 2)
            verify_uf2(uf2_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
