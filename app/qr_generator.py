"""
Pure-Python QR Code Generator (Version 1-10, Byte mode, Error Correction L/M)
Generates crisp SVG and PNG QR codes without external QR dependencies.
"""
import io
from PIL import Image, ImageDraw

# GF(256) arithmetic with primitive polynomial 0x11D
GF_EXP = [0] * 512
GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    GF_EXP[_i] = _x
    GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    GF_EXP[_i] = GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return GF_EXP[GF_LOG[a] + GF_LOG[b]]


def _rs_generator_poly(nsym: int) -> list[int]:
    g = [1]
    for i in range(nsym):
        ng = [0] * (len(g) + 1)
        a = GF_EXP[i]
        for j, coeff in enumerate(g):
            ng[j] ^= coeff
            ng[j + 1] ^= _gf_mul(coeff, a)
        g = ng
    return g


def _rs_encode(data: list[int], nsym: int) -> list[int]:
    gen = _rs_generator_poly(nsym)
    res = data + [0] * nsym
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


# Version table for EC Level M: (version, total_codewords, ec_per_block, blocks_g1, data_g1, blocks_g2, data_g2)
# Capacities in bytes (subtract ~2 bytes for mode+length header)
VERSION_TABLE_M = [
    (1,  26,  10, 1, 16, 0, 0),
    (2,  44,  16, 1, 28, 0, 0),
    (3,  70,  26, 1, 44, 0, 0),
    (4, 100,  18, 2, 32, 0, 0),
    (5, 134,  24, 2, 43, 0, 0),
    (6, 172,  16, 4, 27, 0, 0),
    (7, 196,  18, 4, 31, 0, 0),
    (8, 242,  22, 2, 38, 2, 39),
    (9, 292,  22, 3, 36, 2, 37),
    (10, 346, 26, 4, 43, 1, 44),
]

ALIGNMENT_POSITIONS = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

# Precomputed 15-bit format info for EC Level M (00) and masks 0..7
FORMAT_INFO_M = [
    0b101010000010010,
    0b101000100100101,
    0b101111001111100,
    0b101101101001011,
    0b100010111110011,
    0b100000011000100,
    0b100111110011101,
    0b100101010101010,
]

# 18-bit version info for versions 7..10
VERSION_INFO = {
    7:  0b000111110010010100,
    8:  0b001000010110111100,
    9:  0b001001101010011001,
    10: 0b001010010011010011,
}


def _select_version(byte_len: int):
    for row in VERSION_TABLE_M:
        ver, total_cw, ec_cw, b1, d1, b2, d2 = row
        total_data_cw = b1 * d1 + b2 * d2
        # Header: 4 bits mode + 8 bits len (for v1-9) or 16 bits (v10+) + 4 bits terminator
        header_bits = 12 if ver <= 9 else 20
        if (header_bits + byte_len * 8 + 4) <= total_data_cw * 8:
            return row
    raise ValueError("Data too long for QR version 1-10")


def _encode_data(data_bytes: bytes) -> tuple[int, list[int]]:
    row = _select_version(len(data_bytes))
    ver, total_cw, ec_cw, b1, d1, b2, d2 = row
    total_data_cw = b1 * d1 + b2 * d2

    bits = []
    # Mode: Byte (0100)
    bits.extend([0, 1, 0, 0])
    len_bits = 8 if ver <= 9 else 16
    n = len(data_bytes)
    for i in range(len_bits - 1, -1, -1):
        bits.append((n >> i) & 1)
    for b in data_bytes:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)

    # Terminator
    max_bits = total_data_cw * 8
    term_len = min(4, max_bits - len(bits))
    bits.extend([0] * term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    # Convert to bytes
    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for j in range(8):
            val = (val << 1) | bits[i + j]
        codewords.append(val)

    pad_bytes = [0xEC, 0x11]
    idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_bytes[idx % 2])
        idx += 1

    # Split into blocks and compute RS error correction
    data_blocks = []
    ec_blocks = []
    pos = 0
    for _ in range(b1):
        blk = codewords[pos:pos + d1]
        pos += d1
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_cw))
    for _ in range(b2):
        blk = codewords[pos:pos + d2]
        pos += d2
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_cw))

    # Interleave data and EC codewords
    final_cw = []
    max_d = max(d1, d2)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                final_cw.append(blk[i])
    for i in range(ec_cw):
        for blk in ec_blocks:
            if i < len(blk):
                final_cw.append(blk[i])

    return ver, final_cw


def _build_matrix(ver: int, codewords: list[int]) -> list[list[int]]:
    size = ver * 4 + 17
    matrix = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int):
        matrix[r][c] = val
        is_func[r][c] = True

    def place_finder(r0: int, c0: int):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    if dr in (-1, 7) or dc in (-1, 7):
                        set_func(r, c, 0)
                    elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                        set_func(r, c, 1)
                    else:
                        set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment patterns
    align_pos = ALIGNMENT_POSITIONS[ver]
    for r_pos in align_pos:
        for c_pos in align_pos:
            if is_func[r_pos][c_pos]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_func(r_pos + dr, c_pos + dc, val)

    # Timing patterns
    for i in range(8, size - 8):
        val = 1 if i % 2 == 0 else 0
        if not is_func[6][i]:
            set_func(6, i, val)
        if not is_func[i][6]:
            set_func(i, 6, val)

    # Dark module
    set_func(4 * ver + 9, 8, 1)

    # Reserve format info areas
    for i in range(9):
        if i != 6:
            is_func[8][i] = True
            is_func[i][8] = True
    for i in range(8):
        is_func[8][size - 1 - i] = True
        is_func[size - 1 - i][8] = True

    # Version info for v >= 7
    if ver >= 7:
        vinfo = VERSION_INFO[ver]
        for i in range(18):
            bit = (vinfo >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Place data bits
    all_bits = []
    for cw in codewords:
        for i in range(7, -1, -1):
            all_bits.append((cw >> i) & 1)

    bit_idx = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not is_func[r][c]:
                    if bit_idx < len(all_bits):
                        matrix[r][c] = all_bits[bit_idx]
                        bit_idx += 1
                    else:
                        matrix[r][c] = 0
        up = not up
        col -= 2

    # Evaluate masks 0..7 and pick lowest penalty
    best_mask = 0
    best_penalty = float("inf")
    best_mat = None

    mask_fns = [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
        lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
        lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
    ]

    for m_idx, fn in enumerate(mask_fns):
        cand = [row[:] for row in matrix]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and fn(r, c):
                    cand[r][c] ^= 1
        _apply_format_info(cand, m_idx, size)
        pen = _calc_penalty(cand, size)
        if pen < best_penalty:
            best_penalty = pen
            best_mask = m_idx
            best_mat = cand

    return best_mat


def _apply_format_info(mat: list[list[int]], mask_idx: int, size: int):
    fmt = FORMAT_INFO_M[mask_idx]
    # Horizontal & vertical around top-left
    coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
               (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    for i, (r, c) in enumerate(coords1):
        mat[r][c] = (fmt >> (14 - i)) & 1

    # Bottom-left & top-right
    for i in range(7):
        mat[size - 1 - i][8] = (fmt >> (14 - i)) & 1
    for i in range(8):
        mat[8][size - 8 + i] = (fmt >> (7 - i)) & 1


def _calc_penalty(mat: list[list[int]], size: int) -> int:
    penalty = 0
    # Rule 1: 5+ consecutive same color
    for r in range(size):
        run_c = 1
        for c in range(1, size):
            if mat[r][c] == mat[r][c - 1]:
                run_c += 1
            else:
                if run_c >= 5:
                    penalty += 3 + (run_c - 5)
                run_c = 1
        if run_c >= 5:
            penalty += 3 + (run_c - 5)
    for c in range(size):
        run_r = 1
        for r in range(1, size):
            if mat[r][c] == mat[r - 1][c]:
                run_r += 1
            else:
                if run_r >= 5:
                    penalty += 3 + (run_r - 5)
                run_r = 1
        if run_r >= 5:
            penalty += 3 + (run_r - 5)

    # Rule 2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                penalty += 3
    return penalty


def generate_qr_matrix(text: str) -> list[list[int]]:
    ver, cw = _encode_data(text.encode("utf-8"))
    return _build_matrix(ver, cw)


def generate_qr_svg(text: str, module_size: int = 8, border: int = 4, fg: str = "#0F172A", bg: str = "#FFFFFF") -> str:
    mat = generate_qr_matrix(text)
    n = len(mat)
    total = (n + 2 * border) * module_size
    rects = []
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x = (c + border) * module_size
                y = (r + border) * module_size
                rects.append(f'<rect x="{x}" y="{y}" width="{module_size}" height="{module_size}"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" width="{total}" height="{total}" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="{bg}"/>'
        f'<g fill="{fg}">{"".join(rects)}</g>'
        f'</svg>'
    )


def generate_qr_png_bytes(text: str, module_size: int = 12, border: int = 4, fg: str = "#0F172A", bg: str = "#FFFFFF") -> bytes:
    mat = generate_qr_matrix(text)
    n = len(mat)
    total = (n + 2 * border) * module_size
    img = Image.new("RGB", (total, total), bg)
    draw = ImageDraw.Draw(img)
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x0 = (c + border) * module_size
                y0 = (r + border) * module_size
                draw.rectangle([x0, y0, x0 + module_size - 1, y0 + module_size - 1], fill=fg)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
