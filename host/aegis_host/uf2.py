"""Pure-stdlib ELF32 ARM -> RP2350 UF2 converter and verifier.

Implements UF2 emission targeting ``rp2350-arm-s`` (family ID ``0xE48BFF59``)
with the RP2350-E10 errata workaround block (``target_addr = 0x10FFFF00``,
256 zero bytes, ``RP2350_ABSOLUTE`` family ID ``0xE48BFF57``) prepended as
block 0.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import struct
import sys

UF2_MAGIC_START0 = 0x0A324655
UF2_MAGIC_START1 = 0x9E5D5157
UF2_MAGIC_END = 0x0AB16F30
UF2_FLAG_FAMILY_ID_PRESENT = 0x00002000
UF2_FLAG_EXTENSION_TAGS_PRESENT = 0x00008000
UF2_EXTENSION_RP2_IGNORE_BLOCK = 0x9957E304

RP2350_ABSOLUTE_FAMILY_ID = 0xE48BFF57
RP2350_ARM_S_FAMILY_ID = 0xE48BFF59
RP2350_ABSOLUTE_ADDR = 0x10FFFF00
RP2350_E10_FILL_BYTE = 0xEF
RP2350_E10_NUM_BLOCKS = 2

UF2_BLOCK_SIZE = 512
UF2_PAYLOAD_SIZE = 256
UF2_DATA_FIELD_SIZE = 476

ELF_MAGIC = b"\x7fELF"
ELFCLASS32 = 1
ELFDATA2LSB = 1
EM_ARM = 40
PT_LOAD = 1

_ELF32_EHDR_STRUCT = struct.Struct("<16sHHIIIIIHHHHHH")
_ELF32_PHDR_STRUCT = struct.Struct("<IIIIIIII")
_UF2_HDR_STRUCT = struct.Struct("<IIIIIIII")
_U32_STRUCT = struct.Struct("<I")


class Uf2Error(ValueError):
    """Raised on invalid ELF32 input or malformed UF2 output."""


@dataclass(frozen=True, slots=True)
class ElfSegment:
    """Parsed PT_LOAD segment from an ELF32 binary."""

    paddr: int
    vaddr: int
    data: bytes


@dataclass(frozen=True, slots=True)
class Uf2Verification:
    """Summary returned by :func:`verify_uf2`."""

    num_blocks: int
    has_e10_errata_block: bool
    family_ids: tuple[int, ...]
    min_target_addr: int
    max_target_addr: int
    payload_bytes: int


def parse_elf32_arm_segments(elf_bytes: bytes) -> list[ElfSegment]:
    """Parse little-endian ELF32 ARM ``PT_LOAD`` segments with ``p_filesz > 0``."""
    if len(elf_bytes) < _ELF32_EHDR_STRUCT.size:
        raise Uf2Error("Input too small to be an ELF32 header")

    (
        e_ident,
        _e_type,
        e_machine,
        e_version,
        _e_entry,
        e_phoff,
        _e_shoff,
        _e_flags,
        _e_ehsize,
        e_phentsize,
        e_phnum,
        _e_shentsize,
        _e_shnum,
        _e_shstrndx,
    ) = _ELF32_EHDR_STRUCT.unpack_from(elf_bytes, 0)

    if e_ident[:4] != ELF_MAGIC:
        raise Uf2Error("Invalid ELF magic")
    if e_ident[4] != ELFCLASS32:
        raise Uf2Error(f"Unsupported ELF class {e_ident[4]} (expected ELF32=1)")
    if e_ident[5] != ELFDATA2LSB:
        raise Uf2Error(f"Unsupported ELF endianness {e_ident[5]} (expected little-endian=1)")
    if e_version != 1:
        raise Uf2Error(f"Unsupported ELF version {e_version}")
    if e_machine != EM_ARM:
        raise Uf2Error(f"Unsupported ELF machine {e_machine} (expected EM_ARM={EM_ARM})")
    if e_phoff == 0 or e_phnum == 0:
        raise Uf2Error("ELF has no program headers")
    if e_phentsize < _ELF32_PHDR_STRUCT.size:
        raise Uf2Error(f"Invalid ELF program header entry size: {e_phentsize}")

    ph_table_end = e_phoff + e_phentsize * e_phnum
    if ph_table_end > len(elf_bytes):
        raise Uf2Error("ELF program header table extends past end of file")

    segments: list[ElfSegment] = []
    for idx in range(e_phnum):
        offset = e_phoff + idx * e_phentsize
        (
            p_type,
            p_offset,
            p_vaddr,
            p_paddr,
            p_filesz,
            _p_memsz,
            _p_flags,
            _p_align,
        ) = _ELF32_PHDR_STRUCT.unpack_from(elf_bytes, offset)
        if p_type != PT_LOAD or p_filesz == 0:
            continue
        if p_offset + p_filesz > len(elf_bytes):
            raise Uf2Error(
                f"PT_LOAD segment {idx} (offset={p_offset}, filesz={p_filesz}) "
                "extends past end of ELF"
            )
        segments.append(
            ElfSegment(
                paddr=p_paddr,
                vaddr=p_vaddr,
                data=elf_bytes[p_offset : p_offset + p_filesz],
            )
        )

    if not segments:
        raise Uf2Error("ELF contains no PT_LOAD segments with p_filesz > 0")
    return segments


def _pack_uf2_block(
    *,
    target_addr: int,
    payload: bytes,
    block_no: int,
    num_blocks: int,
    family_id: int,
    flags: int = UF2_FLAG_FAMILY_ID_PRESENT,
    extension_bytes: bytes = b"",
) -> bytes:
    if len(payload) > UF2_PAYLOAD_SIZE:
        raise Uf2Error(f"UF2 payload exceeds {UF2_PAYLOAD_SIZE} bytes: {len(payload)}")
    padded_payload = payload.ljust(UF2_PAYLOAD_SIZE, b"\x00")
    raw_data = padded_payload + extension_bytes
    if len(raw_data) > UF2_DATA_FIELD_SIZE:
        raise Uf2Error(f"UF2 data field exceeds {UF2_DATA_FIELD_SIZE} bytes: {len(raw_data)}")
    data_field = raw_data.ljust(UF2_DATA_FIELD_SIZE, b"\x00")
    header = _UF2_HDR_STRUCT.pack(
        UF2_MAGIC_START0,
        UF2_MAGIC_START1,
        flags,
        target_addr & 0xFFFFFFFF,
        UF2_PAYLOAD_SIZE,
        block_no,
        num_blocks,
        family_id & 0xFFFFFFFF,
    )
    return header + data_field + _U32_STRUCT.pack(UF2_MAGIC_END)


def _pack_e10_abs_block(target_addr: int = RP2350_ABSOLUTE_ADDR) -> bytes:
    """Pack picotool's RP2350-E10 absolute ignore block."""
    return _pack_uf2_block(
        target_addr=target_addr,
        payload=bytes([RP2350_E10_FILL_BYTE]) * UF2_PAYLOAD_SIZE,
        block_no=0,
        num_blocks=RP2350_E10_NUM_BLOCKS,
        family_id=RP2350_ABSOLUTE_FAMILY_ID,
        flags=UF2_FLAG_FAMILY_ID_PRESENT | UF2_FLAG_EXTENSION_TAGS_PRESENT,
        extension_bytes=_U32_STRUCT.pack(UF2_EXTENSION_RP2_IGNORE_BLOCK),
    )


def elf_bytes_to_uf2(
    elf_bytes: bytes,
    *,
    family_id: int = RP2350_ARM_S_FAMILY_ID,
    include_e10_errata: bool = True,
) -> bytes:
    """Convert little-endian ELF32 ARM bytes into an RP2350 UF2 image."""
    segments = parse_elf32_arm_segments(elf_bytes)

    pages: dict[int, bytearray] = {}
    for seg in segments:
        cur_addr = seg.paddr
        pos = 0
        seg_len = len(seg.data)
        while pos < seg_len:
            page_addr = cur_addr & ~0xFF
            page_off = cur_addr & 0xFF
            chunk_len = min(UF2_PAYLOAD_SIZE - page_off, seg_len - pos)
            page = pages.get(page_addr)
            if page is None:
                page = bytearray(UF2_PAYLOAD_SIZE)
                pages[page_addr] = page
            page[page_off : page_off + chunk_len] = seg.data[pos : pos + chunk_len]
            cur_addr += chunk_len
            pos += chunk_len

    sorted_addrs = sorted(pages)
    payload_num_blocks = len(sorted_addrs)
    total_blocks = payload_num_blocks + (1 if include_e10_errata else 0)
    out = bytearray(total_blocks * UF2_BLOCK_SIZE)
    out_idx = 0

    if include_e10_errata:
        out[0:UF2_BLOCK_SIZE] = _pack_e10_abs_block()
        out_idx = 1

    for payload_idx, page_addr in enumerate(sorted_addrs):
        block = _pack_uf2_block(
            target_addr=page_addr,
            payload=bytes(pages[page_addr]),
            block_no=payload_idx,
            num_blocks=payload_num_blocks,
            family_id=family_id,
        )
        start = out_idx * UF2_BLOCK_SIZE
        out[start : start + UF2_BLOCK_SIZE] = block
        out_idx += 1
    return bytes(out)


def verify_uf2(
    uf2_bytes: bytes,
    *,
    expected_family_id: int = RP2350_ARM_S_FAMILY_ID,
    require_e10_errata: bool = True,
) -> Uf2Verification:
    """Validate structure, per-family counters, magics, and RP2350-E10 errata block."""
    if not uf2_bytes or len(uf2_bytes) % UF2_BLOCK_SIZE != 0:
        raise Uf2Error(
            f"UF2 length ({len(uf2_bytes)}) must be a non-zero multiple of {UF2_BLOCK_SIZE}"
        )

    expected_num_blocks = len(uf2_bytes) // UF2_BLOCK_SIZE
    seen_families: list[int] = []
    payload_addrs: list[int] = []
    total_payload = 0
    has_e10 = False

    # First pass over block 0 if present to know whether block 0 is E10.
    first_hdr = _UF2_HDR_STRUCT.unpack_from(uf2_bytes, 0)
    if (
        first_hdr[3] == RP2350_ABSOLUTE_ADDR
        and first_hdr[7] == RP2350_ABSOLUTE_FAMILY_ID
    ):
        has_e10 = True

    expected_payload_blocks = expected_num_blocks - (1 if has_e10 else 0)
    payload_idx = 0

    for idx in range(expected_num_blocks):
        offset = idx * UF2_BLOCK_SIZE
        block = uf2_bytes[offset : offset + UF2_BLOCK_SIZE]
        (
            magic0,
            magic1,
            flags,
            target_addr,
            payload_size,
            block_no,
            num_blocks,
            family_id,
        ) = _UF2_HDR_STRUCT.unpack_from(block, 0)
        (magic_end,) = _U32_STRUCT.unpack_from(block, UF2_BLOCK_SIZE - 4)

        if magic0 != UF2_MAGIC_START0 or magic1 != UF2_MAGIC_START1:
            raise Uf2Error(f"Block {idx}: invalid start magic (0x{magic0:08X}, 0x{magic1:08X})")
        if magic_end != UF2_MAGIC_END:
            raise Uf2Error(f"Block {idx}: invalid end magic (0x{magic_end:08X})")
        if (flags & UF2_FLAG_FAMILY_ID_PRESENT) == 0:
            raise Uf2Error(f"Block {idx}: UF2_FLAG_FAMILY_ID_PRESENT (0x2000) not set")
        if payload_size == 0 or payload_size > UF2_DATA_FIELD_SIZE:
            raise Uf2Error(f"Block {idx}: invalid payloadSize {payload_size}")

        if family_id not in seen_families:
            seen_families.append(family_id)

        if idx == 0 and has_e10:
            required_flags = UF2_FLAG_FAMILY_ID_PRESENT | UF2_FLAG_EXTENSION_TAGS_PRESENT
            if (flags & required_flags) != required_flags:
                raise Uf2Error(
                    f"Block 0 (E10): expected flags 0x{required_flags:04X}, got 0x{flags:04X}"
                )
            if block_no != 0:
                raise Uf2Error(f"Block 0 (E10): expected blockNo=0, got {block_no}")
            if num_blocks != RP2350_E10_NUM_BLOCKS:
                raise Uf2Error(
                    f"Block 0 (E10): expected numBlocks={RP2350_E10_NUM_BLOCKS}, got {num_blocks}"
                )
            if payload_size != UF2_PAYLOAD_SIZE:
                raise Uf2Error(f"Block 0 (E10): expected payloadSize=256, got {payload_size}")
            if block[32 : 32 + UF2_PAYLOAD_SIZE] != bytes([RP2350_E10_FILL_BYTE]) * UF2_PAYLOAD_SIZE:
                raise Uf2Error("Block 0 (E10): payload must be 256 bytes of 0xEF")
            (ext_tag,) = _U32_STRUCT.unpack_from(block, 32 + UF2_PAYLOAD_SIZE)
            if ext_tag != UF2_EXTENSION_RP2_IGNORE_BLOCK:
                raise Uf2Error(
                    "Block 0 (E10): expected extension tag "
                    f"0x{UF2_EXTENSION_RP2_IGNORE_BLOCK:08X}, got 0x{ext_tag:08X}"
                )
        else:
            if block_no != payload_idx:
                raise Uf2Error(
                    f"Block {idx}: expected per-family blockNo {payload_idx}, got {block_no}"
                )
            if num_blocks != expected_payload_blocks:
                raise Uf2Error(
                    f"Block {idx}: numBlocks={num_blocks} does not match "
                    f"payload blocks={expected_payload_blocks}"
                )
            if expected_family_id is not None and family_id != expected_family_id:
                raise Uf2Error(
                    f"Block {idx}: unexpected family_id 0x{family_id:08X} "
                    f"(expected 0x{expected_family_id:08X})"
                )
            payload_addrs.append(target_addr)
            total_payload += payload_size
            payload_idx += 1

    if require_e10_errata and not has_e10:
        raise Uf2Error(
            "Missing RP2350-E10 absolute block 0 "
            f"(target_addr=0x{RP2350_ABSOLUTE_ADDR:08X}, family_id=0x{RP2350_ABSOLUTE_FAMILY_ID:08X})"
        )
    if not payload_addrs:
        raise Uf2Error("UF2 contains no code/data blocks")

    return Uf2Verification(
        num_blocks=expected_num_blocks,
        has_e10_errata_block=has_e10,
        family_ids=tuple(seen_families),
        min_target_addr=min(payload_addrs),
        max_target_addr=max(payload_addrs),
        payload_bytes=total_payload,
    )


def convert_elf_to_uf2(
    elf_path: str | Path,
    uf2_path: str | Path,
    *,
    include_e10_errata: bool = True,
) -> Uf2Verification:
    """Read an ELF32 ARM file, write an RP2350 UF2 file, and verify the output."""
    src = Path(elf_path)
    dst = Path(uf2_path)
    elf_bytes = src.read_bytes()
    uf2_bytes = elf_bytes_to_uf2(elf_bytes, include_e10_errata=include_e10_errata)
    info = verify_uf2(uf2_bytes, require_e10_errata=include_e10_errata)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(uf2_bytes)
    return info


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert ELF32 ARM to RP2350 UF2")
    parser.add_argument("elf_path", help="Input ELF32 ARM file")
    parser.add_argument("uf2_path", help="Output UF2 file")
    parser.add_argument(
        "--no-e10",
        action="store_true",
        help="Omit RP2350-E10 prepended absolute block",
    )
    args = parser.parse_args(argv)
    info = convert_elf_to_uf2(
        args.elf_path,
        args.uf2_path,
        include_e10_errata=not args.no_e10,
    )
    print(
        f"Wrote {args.uf2_path}: {info.num_blocks} blocks, "
        f"0x{info.min_target_addr:08X}..0x{info.max_target_addr:08X}, "
        f"e10_errata={info.has_e10_errata_block}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main())
