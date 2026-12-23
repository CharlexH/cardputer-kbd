"""Zero-dependency ISO/IEC 18004 QR Code generator (Byte mode, ECC Level L, Versions 1-6).

Generates exact scannable QR bit matrices and Pillow Images for local URLs up to 134 bytes
with no external packages required.
"""

from typing import List, Tuple
from PIL import Image, ImageDraw

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
_EXP = [0] * 512
_LOG = [0] * 256


def _init_gf() -> None:
    x = 1
    for i in range(255):
        _EXP[i] = x
        _LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _EXP[i] = _EXP[i - 255]


_init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        root = _EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_remainder(data: List[int], ec_len: int) -> List[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


# (version, size, total_data_codewords, ec_per_block, num_blocks, align_centers)
# All Level L, single-group versions 1..6 (handles URLs up to 134 bytes cleanly)
_VERSION_SPECS: List[Tuple[int, int, int, int, int, Tuple[int, ...]]] = [
    (1, 21,  19,  7, 1, ()),
    (2, 25,  34, 10, 1, (6, 18)),
    (3, 29,  55, 15, 1, (6, 22)),
    (4, 33,  80, 20, 1, (6, 26)),
    (5, 37, 108, 26, 1, (6, 30)),
    (6, 41, 136, 18, 2, (6, 34)),
]


def _select_version(byte_len: int):
    for spec in _VERSION_SPECS:
        # Byte mode overhead: 4-bit mode + 8-bit length + 4-bit terminator = 2 bytes max
        if byte_len + 2 <= spec[2]:
            return spec
    raise ValueError(f'QR payload too long ({byte_len} bytes, max 134)')


def _encode_codewords(payload: bytes, data_cw: int, ec_cw: int, blocks: int) -> List[int]:
    bits: List[int] = []

    def push_bits(val: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    cap_bits = data_cw * 8
    term = min(4, cap_bits - len(bits))
    push_bits(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)

    cws: List[int] = []
    for i in range(0, len(bits), 8):
        v = 0
        for j in range(8):
            v = (v << 1) | bits[i + j]
        cws.append(v)

    pad_bytes = (0xEC, 0x11)
    pi = 0
    while len(cws) < data_cw:
        cws.append(pad_bytes[pi & 1])
        pi += 1

    # Split into blocks and interleave (all versions 1..6 Level L have equal-sized blocks)
    blk_len = data_cw // blocks
    data_blocks = [cws[i * blk_len : (i + 1) * blk_len] for i in range(blocks)]
    ec_blocks = [_rs_remainder(b, ec_cw) for b in data_blocks]

    out: List[int] = []
    for i in range(blk_len):
        for b in data_blocks:
            out.append(b[i])
    for i in range(ec_cw):
        for eb in ec_blocks:
            out.append(eb[i])
    return out


def _format_bits(mask: int) -> int:
    # ECC Level L = 0b01
    data = (0b01 << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _mask_cond(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _penalty(mat: List[List[int]]) -> int:
    n = len(mat)
    score = 0
    # Rule 1: runs of >=5 same color in rows and cols
    for r in range(n):
        run = 1
        for c in range(1, n):
            if mat[r][c] == mat[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    for c in range(n):
        run = 1
        for r in range(1, n):
            if mat[r][c] == mat[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    # Rule 4: dark ratio balance
    dark = sum(sum(row) for row in mat)
    pct = (dark * 100) // (n * n)
    score += (abs(pct - 50) // 5) * 10
    return score


def make_qr_matrix(text: str) -> List[List[int]]:
    """Return a 2D list of 0 (light) / 1 (dark) QR modules for `text`."""
    payload = text.encode('utf-8')
    ver, size, data_cw, ec_cw, blocks, aligns = _select_version(len(payload))
    codewords = _encode_codewords(payload, data_cw, ec_cw, blocks)

    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = 1 if dark else 0
            func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_center))

    # Timing patterns
    for i in range(8, size - 8):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)

    # Alignment patterns
    for ar in aligns:
        for ac in aligns:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    set_func(ar + dr, ac + dc, dark)

    # Reserve format info areas & dark module
    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)
    set_func(size - 8, 8, True)

    # Place data bits in upward/downward 2-column zigzag
    data_bits: List[int] = []
    for cw in codewords:
        for s in range(7, -1, -1):
            data_bits.append((cw >> s) & 1)

    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = data_bits[bit_idx] if bit_idx < len(data_bits) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    def apply_format(grid: List[List[int]], mask: int) -> None:
        fb = _format_bits(mask)
        # Around top-left finder
        coords1 = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        # Bottom-left & top-right
        coords2 = [
            (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
            (size - 5, 8), (size - 6, 8), (size - 7, 8),
            (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
            (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
        ]
        for i in range(15):
            bit = (fb >> (14 - i)) & 1
            r1, c1 = coords1[i]
            r2, c2 = coords2[i]
            grid[r1][c1] = bit
            grid[r2][c2] = bit

    best_grid = None
    best_score = 10**9
    for mask in range(8):
        cand = [row[:] for row in mat]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_cond(mask, r, c):
                    cand[r][c] ^= 1
        apply_format(cand, mask)
        sc = _penalty(cand)
        if sc < best_score:
            best_score = sc
            best_grid = cand

    return best_grid  # type: ignore[return-value]


def render_qr_image(text: str, box_size: int = 124, quiet: int = 3) -> Image.Image:
    """Render a crisp centered QR code image with pure-white quiet zone."""
    mat = make_qr_matrix(text)
    n = len(mat)
    total_mods = n + quiet * 2
    scale = max(1, box_size // total_mods)
    qr_px = total_mods * scale
    img = Image.new('RGB', (box_size, box_size), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    ox = (box_size - qr_px) // 2
    oy = (box_size - qr_px) // 2
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x0 = ox + (c + quiet) * scale
                y0 = oy + (r + quiet) * scale
                draw.rectangle([x0, y0, x0 + scale - 1, y0 + scale - 1], fill=(0, 0, 0))
    return img
