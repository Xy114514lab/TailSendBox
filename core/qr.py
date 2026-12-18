"""Zero-dependency ISO/IEC 18004 QR Code (Byte mode, ECC-L, versions 1-10) SVG generator."""
from __future__ import annotations

# Version 1..10 (ECC Level L): (total_codewords, ec_per_block, num_blocks, alignment_centers)
_VERSION_SPEC = {
    1:  (26,  7,  1, ()),
    2:  (44,  10, 1, (6, 18)),
    3:  (70,  15, 1, (6, 22)),
    4:  (100, 20, 1, (6, 26)),
    5:  (134, 26, 1, (6, 30)),
    6:  (172, 18, 2, (6, 34)),
    7:  (196, 20, 2, (6, 22, 38)),
    8:  (242, 24, 2, (6, 24, 42)),
    9:  (292, 30, 2, (6, 26, 46)),
    10: (346, 18, 4, (6, 28, 50)),
}

# Precomputed format info strings (15 bits, masked with 0x5412) for ECC-L (01) and masks 0..7
_FORMAT_BITS_L = (
    0x77C4, 0x72F3, 0x7DAA, 0x789D, 0x662F, 0x6318, 0x6C41, 0x6976
)

# Version info strings (18 bits) for versions 7..10
_VERSION_BITS = {
    7:  0x07C94,
    8:  0x085BC,
    9:  0x09A99,
    10: 0x0A4D3,
}


def _gf_mul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1D
        b >>= 1
    return res


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(poly) + 1)
        for i, coeff in enumerate(poly):
            nxt[i] ^= coeff
            nxt[i + 1] ^= _gf_mul(coeff, root)
        poly = nxt
        root = _gf_mul(root, 2)
    return poly[1:]


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        if factor:
            for i, g in enumerate(gen):
                rem[i] ^= _gf_mul(g, factor)
    return rem


def _choose_version(byte_len: int) -> int:
    for ver in range(1, 11):
        total, ec_per, blocks, _ = _VERSION_SPEC[ver]
        data_cap = total - ec_per * blocks
        count_bits = 8 if ver < 10 else 16
        header_bytes = (4 + count_bits + 7) // 8
        if byte_len + header_bytes <= data_cap:
            return ver
    raise ValueError("QR text too long (max ~270 UTF-8 bytes)")


def _encode_data(raw: bytes, ver: int) -> list[int]:
    total, ec_per, blocks, _ = _VERSION_SPEC[ver]
    data_cap = total - ec_per * blocks
    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(raw), 8 if ver < 10 else 16)
    for b in raw:
        push(b, 8)
    # Terminator (up to 4 zero bits)
    max_bits = data_cap * 8
    for _ in range(min(4, max_bits - len(bits))):
        bits.append(0)
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for bit in bits[i:i + 8]:
            val = (val << 1) | bit
        codewords.append(val)
    pad = (0xEC, 0x11)
    idx = 0
    while len(codewords) < data_cap:
        codewords.append(pad[idx & 1])
        idx += 1

    # Split into blocks and interleave data + ECC
    short_len = data_cap // blocks
    long_blocks = data_cap % blocks
    short_blocks = blocks - long_blocks
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for i in range(blocks):
        blen = short_len + (1 if i >= short_blocks else 0)
        blk = codewords[pos:pos + blen]
        pos += blen
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_per))

    out: list[int] = []
    max_dlen = short_len + (1 if long_blocks else 0)
    for i in range(max_dlen):
        for blk in data_blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_per):
        for blk in ec_blocks:
            out.append(blk[i])
    return out


def make_matrix(text: str) -> list[list[bool]]:
    raw = str(text or "").encode("utf-8")
    ver = _choose_version(len(raw))
    size = ver * 4 + 17
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = val
            is_func[r][c] = True

    # Timing patterns
    for i in range(size):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)

    # Finder patterns + separators
    for cr, cc in ((3, 3), (3, size - 4), (size - 4, 3)):
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                dist = max(abs(dr), abs(dc))
                set_func(cr + dr, cc + dc, dist != 2 and dist != 4)

    # Alignment patterns
    centers = _VERSION_SPEC[ver][3]
    for r in centers:
        for c in centers:
            if (r == 6 and c == 6) or (r == 6 and c == centers[-1]) or (r == centers[-1] and c == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)

    # Reserve format areas + dark module
    for i in range(9):
        set_func(8, i, False)
        set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)
    set_func(size - 8, 8, True)

    # Version info (v7+)
    if ver in _VERSION_BITS:
        vbits = _VERSION_BITS[ver]
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            set_func(a, b, bit)
            set_func(b, a, bit)

    # Place data bits
    codewords = _encode_data(raw, ver)
    bit_idx = 0
    total_bits = len(codewords) * 8
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[row][c]:
                    bit = False
                    if bit_idx < total_bits:
                        bit = bool((codewords[bit_idx >> 3] >> (7 - (bit_idx & 7))) & 1)
                        bit_idx += 1
                    modules[row][c] = bit
        col -= 2
        upward = not upward

    # Apply mask 0 (simple, deterministic, fast) and write format bits
    mask_id = 0
    for r in range(size):
        for c in range(size):
            if not is_func[r][c] and ((r + c) % 2 == 0):
                modules[r][c] = not modules[r][c]

    fbits = _FORMAT_BITS_L[mask_id]
    for i in range(6):
        modules[8][i] = bool((fbits >> (14 - i)) & 1)
    modules[8][7] = bool((fbits >> 8) & 1)
    modules[8][8] = bool((fbits >> 7) & 1)
    modules[7][8] = bool((fbits >> 6) & 1)
    for i in range(6):
        modules[5 - i][8] = bool((fbits >> (5 - i)) & 1)
    for i in range(8):
        modules[8][size - 1 - i] = bool((fbits >> i) & 1)
    for i in range(7):
        modules[size - 1 - i][8] = bool((fbits >> (14 - i)) & 1)
    modules[size - 8][8] = True
    return modules


def render_svg(text: str, border: int = 4) -> str:
    """Render a compact, crisp SVG string for the given text."""
    matrix = make_matrix(text)
    n = len(matrix)
    dim = n + border * 2
    rects = []
    for r, row in enumerate(matrix):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                rects.append(f'<rect x="{start + border}" y="{r + border}" width="{c - start}" height="1"/>')
            else:
                c += 1
    body = "".join(rects)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<g fill="#111827">{body}</g></svg>'
    )
