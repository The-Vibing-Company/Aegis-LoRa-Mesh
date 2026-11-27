"""Pure-Python stdlib ISO 18004 Byte-mode QR encoder & compact terminal renderer."""

from __future__ import annotations

import itertools

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_gen_poly(degree)
    res = list(data) + ([0] * degree)
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], factor)
    return res[len(data) :]


# Level-L capacity & block structure for Versions 1..20:
# (total_codewords, ec_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_LEVEL_L_SPEC: dict[int, tuple[int, int, int, int, int, int]] = {
    1: (26, 7, 1, 19, 0, 0),
    2: (44, 10, 1, 34, 0, 0),
    3: (70, 15, 1, 55, 0, 0),
    4: (100, 20, 1, 80, 0, 0),
    5: (134, 26, 1, 108, 0, 0),
    6: (172, 18, 2, 68, 0, 0),
    7: (196, 20, 2, 78, 0, 0),
    8: (242, 24, 2, 97, 0, 0),
    9: (292, 30, 2, 116, 0, 0),
    10: (346, 18, 2, 68, 2, 69),
    11: (404, 20, 4, 81, 0, 0),
    12: (466, 24, 2, 92, 2, 93),
    13: (532, 26, 4, 107, 0, 0),
    14: (581, 30, 3, 115, 1, 116),
    15: (655, 22, 5, 87, 1, 88),
    16: (733, 24, 5, 98, 1, 99),
    17: (815, 28, 1, 107, 5, 108),
    18: (901, 30, 5, 120, 1, 121),
    19: (991, 28, 3, 113, 4, 114),
    20: (1085, 28, 3, 107, 5, 108),
}

_ALIGNMENT_CENTERS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
    13: (6, 34, 62),
    14: (6, 26, 46, 66),
    15: (6, 26, 48, 70),
    16: (6, 26, 50, 74),
    17: (6, 30, 54, 78),
    18: (6, 30, 56, 82),
    19: (6, 30, 58, 86),
    20: (6, 34, 62, 90),
}

_REMAINDER_BITS: dict[int, int] = {
    1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7,
    7: 0, 8: 0, 9: 0, 10: 0, 11: 0, 12: 0, 13: 0,
    14: 3, 15: 3, 16: 3, 17: 3, 18: 3, 19: 3, 20: 3,
}


def _choose_version(payload_len: int) -> int:
    for ver in range(1, 21):
        _tot, _ec, g1n, g1k, g2n, g2k = _LEVEL_L_SPEC[ver]
        data_cw = g1n * g1k + g2n * g2k
        header_bits = 4 + (8 if ver < 10 else 16)
        needed_cw = (header_bits + payload_len * 8 + 4 + 7) // 8
        if needed_cw <= data_cw:
            return ver
    raise ValueError(f"Payload too long ({payload_len} B) for QR version <= 20; chunk first")


def _encode_data_bits(raw: bytes, version: int) -> list[int]:
    _tot, ec_len, g1n, g1k, g2n, g2k = _LEVEL_L_SPEC[version]
    total_data_cw = g1n * g1k + g2n * g2k

    bits: list[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)  # Byte mode
    _push(len(raw), 8 if version < 10 else 16)
    for b in raw:
        _push(b, 8)

    max_bits = total_data_cw * 8
    term = min(4, max_bits - len(bits))
    bits.extend([0] * term)
    while len(bits) % 8 != 0:
        bits.append(0)

    cw: list[int] = []
    for i in range(0, len(bits), 8):
        val = 0
        for b in bits[i : i + 8]:
            val = (val << 1) | b
        cw.append(val)

    pad_cycle = (0xEC, 0x11)
    pidx = 0
    while len(cw) < total_data_cw:
        cw.append(pad_cycle[pidx % 2])
        pidx += 1

    # Split into RS blocks & interleave
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, size in ((g1n, g1k), (g2n, g2k)):
        for _ in range(count):
            blk = cw[offset : offset + size]
            offset += size
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    final_cw: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for col in range(max_data_len):
        for blk in data_blocks:
            if col < len(blk):
                final_cw.append(blk[col])
    for col in range(ec_len):
        for ec in ec_blocks:
            final_cw.append(ec[col])

    out_bits: list[int] = []
    for byte in final_cw:
        for shift in range(7, -1, -1):
            out_bits.append((byte >> shift) & 1)
    out_bits.extend([0] * _REMAINDER_BITS[version])
    return out_bits


def _format_bits(mask_id: int) -> int:
    # Level L EC indicator = 0b01
    data = (0b01 << 3) | (mask_id & 0x07)
    rem = data << 10
    gen = 0b10100110111
    for shift in range(14, 9, -1):
        if rem & (1 << shift):
            rem ^= gen << (shift - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _version_bits(version: int) -> int:
    rem = version << 12
    gen = 0b1111100100101
    for shift in range(17, 11, -1):
        if rem & (1 << shift):
            rem ^= gen << (shift - 12)
    return (version << 12) | rem


def _mask_cond(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty(mat: list[list[bool]]) -> int:
    n = len(mat)
    score = 0
    # N1: consecutive runs >= 5
    for line in itertools.chain(mat, ([mat[r][c] for r in range(n)] for c in range(n))):
        run_val = line[0]
        run_len = 1
        for cell in line[1:]:
            if cell == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = cell
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    # N2: 2x2 blocks
    for r in range(n - 1):
        row0 = mat[r]
        row1 = mat[r + 1]
        for c in range(n - 1):
            v = row0[c]
            if row0[c + 1] == v and row1[c] == v and row1[c + 1] == v:
                score += 3
    # N3: finder-like pattern 1011101 with 4 lights
    pat_a = (True, False, True, True, True, False, True, False, False, False, False)
    pat_b = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(n):
        row = mat[r]
        for c in range(n - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat_a or seg == pat_b:
                score += 40
    for c in range(n):
        col = [mat[r][c] for r in range(n)]
        for r in range(n - 10):
            seg = tuple(col[r : r + 11])
            if seg == pat_a or seg == pat_b:
                score += 40
    # N4: dark ratio balance
    dark = sum(1 for row in mat for cell in row if cell)
    pct = (dark * 100) // (n * n)
    prev5 = abs((pct // 5) * 5 - 50) // 5
    next5 = abs(((pct + 4) // 5) * 5 - 50) // 5
    score += min(prev5, next5) * 10
    return score


def encode_qr_matrix(payload: str) -> list[list[bool]]:
    """Encode string as ISO 18004 Byte-mode Error-Correction-L boolean module matrix."""
    raw = payload.encode("utf-8")
    ver = _choose_version(len(raw))
    size = ver * 4 + 17
    mat = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: bool) -> None:
        mat[r][c] = val
        func[r][c] = True

    # Finder patterns + separators
    def _finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    dark = (
                        0 <= dr <= 6
                        and 0 <= dc <= 6
                        and (
                            dr in (0, 6)
                            or dc in (0, 6)
                            or (2 <= dr <= 4 and 2 <= dc <= 4)
                        )
                    )
                    _set_func(r, c, dark)

    _finder(0, 0)
    _finder(0, size - 7)
    _finder(size - 7, 0)

    # Alignment patterns
    centers = _ALIGNMENT_CENTERS[ver]
    for ar in centers:
        for ac in centers:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set_func(ar + dr, ac + dc, dark)

    # Timing strips
    for i in range(8, size - 8):
        val = i % 2 == 0
        if not func[6][i]:
            _set_func(6, i, val)
        if not func[i][6]:
            _set_func(i, 6, val)

    # Dark module + format reservation
    _set_func(size - 8, 8, True)
    for i in range(9):
        if not func[8][i]:
            _set_func(8, i, False)
        if not func[i][8]:
            _set_func(i, 8, False)
    for i in range(8):
        _set_func(8, size - 1 - i, False)
        _set_func(size - 1 - i, 8, False)

    # Version information blocks for V >= 7
    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a, b = divmod(i, 3)
            _set_func(size - 11 + b, a, bit)
            _set_func(a, size - 11 + b, bit)

    # Place data + remainder bits in zigzag
    bits = _encode_data_bits(raw, ver)
    bidx = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not func[r][c]:
                    mat[r][c] = bool(bits[bidx]) if bidx < len(bits) else False
                    bidx += 1
        up = not up
        col -= 2

    # Try all 8 masks and keep lowest penalty
    best_mat: list[list[bool]] | None = None
    best_score = 1 << 60
    for mask_id in range(8):
        cand = [list(row) for row in mat]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_cond(mask_id, r, c):
                    cand[r][c] = not cand[r][c]

        fbits = _format_bits(mask_id)
        # Format bits around top-left finder & mirrored halves
        for i in range(6):
            val = bool((fbits >> (14 - i)) & 1)
            cand[8][i] = val
            cand[size - 1 - i][8] = val
        cand[8][7] = bool((fbits >> 8) & 1)
        cand[size - 7][8] = cand[8][7]
        cand[8][8] = bool((fbits >> 7) & 1)
        cand[8][size - 8] = cand[8][8]
        cand[7][8] = bool((fbits >> 6) & 1)
        cand[8][size - 7] = cand[7][8]
        for i in range(6):
            val = bool((fbits >> (5 - i)) & 1)
            cand[5 - i][8] = val
            cand[8][size - 6 + i] = val

        sc = _penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    assert best_mat is not None
    return best_mat


def render_qr_terminal(payload: str, *, border: int = 2) -> str:
    """Render compact scannable Unicode half-block QR (bright background polarity)."""
    mat = encode_qr_matrix(payload)
    n = len(mat)
    total = n + border * 2

    def _is_dark(r: int, c: int) -> bool:
        mr = r - border
        mc = c - border
        if 0 <= mr < n and 0 <= mc < n:
            return mat[mr][mc]
        return False

    # Light terminals / cameras scan dark modules on light paper best when inverted
    # cleanly using block characters where ' ' = black ink on dark terminal and '█' = white paper.
    # For universal dark-terminal scannability: top/bottom light module => white block!
    lines: list[str] = []
    for r in range(0, total, 2):
        chars: list[str] = []
        for c in range(total):
            top_light = not _is_dark(r, c)
            bot_light = (not _is_dark(r + 1, c)) if (r + 1 < total) else True
            if top_light and bot_light:
                chars.append("█")
            elif top_light and not bot_light:
                chars.append("▀")
            elif not top_light and bot_light:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)


__all__ = ["encode_qr_matrix", "render_qr_terminal"]
