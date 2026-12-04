"""Small QR code generator (byte mode, error correction level M, versions 1–10), drawn as SVG.

A port of Cipherion's public/qr.js (ISO/IEC 18004), so the link QR is identical in both apps."""

from __future__ import annotations

ECC = [10, 16, 26, 18, 24, 16, 18, 22, 22, 26]
BLOCKS = [1, 1, 1, 2, 2, 4, 4, 4, 5, 5]
ALIGN = [[], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34], [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50]]


def _mul(x: int, y: int) -> int:
    z = 0
    for i in range(7, -1, -1):
        z = ((z << 1) ^ ((z >> 7) * 0x11D)) & 0xFFFF
        z ^= ((y >> i) & 1) * x
    return z


def _divisor(degree: int) -> list[int]:
    r = [0] * degree
    r[degree - 1] = 1
    root = 1
    for _ in range(degree):
        for j in range(len(r)):
            r[j] = _mul(r[j], root)
            if j + 1 < len(r):
                r[j] ^= r[j + 1]
        root = _mul(root, 2)
    return r


def _remainder(data: list[int], div: list[int]) -> list[int]:
    r = [0] * len(div)
    for b in data:
        f = b ^ r.pop(0)
        r.append(0)
        for i, c in enumerate(div):
            r[i] ^= _mul(c, f)
    return r


def _raw_modules(v: int) -> int:
    r = (16 * v + 128) * v + 64
    if v >= 2:
        n = v // 7 + 2
        r -= (25 * n - 10) * n - 55
        if v >= 7:
            r -= 36
    return r


def _data_codewords(v: int) -> int:
    return _raw_modules(v) // 8 - ECC[v - 1] * BLOCKS[v - 1]


def qr_matrix(text: str) -> list[list[bool]]:
    data_bytes = list(text.encode("utf-8"))
    version = 1
    while version <= 10:
        count_bits = 8 if version < 10 else 16
        if 4 + count_bits + len(data_bytes) * 8 <= _data_codewords(version) * 8:
            break
        version += 1
    if version > 10:
        raise ValueError("Слишком длинный текст для QR-кода")
    size = version * 4 + 17
    count_bits = 8 if version < 10 else 16
    capacity = _data_codewords(version) * 8
    bits: list[int] = []

    def put(value: int, n: int) -> None:
        for i in range(n - 1, -1, -1):
            bits.append((value >> i) & 1)

    put(4, 4)
    put(len(data_bytes), count_bits)
    for b in data_bytes:
        put(b, 8)
    put(0, min(4, capacity - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pad = 0xEC
    while len(bits) < capacity:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    data = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    blocks, ecc = BLOCKS[version - 1], ECC[version - 1]
    raw = _raw_modules(version) // 8
    short = blocks - raw % blocks
    short_len = raw // blocks
    div = _divisor(ecc)
    parts = []
    k = 0
    for i in range(blocks):
        dat = data[k:k + short_len - ecc + (0 if i < short else 1)]
        k += len(dat)
        e = _remainder(dat, div)
        if i < short:
            dat = dat + [0]
        parts.append(dat + e)
    codewords = []
    for i in range(len(parts[0])):
        for j, p in enumerate(parts):
            if i != short_len - ecc or j >= short:
                codewords.append(p[i])

    modules = [[False] * size for _ in range(size)]
    fixed = [[False] * size for _ in range(size)]

    def setm(x: int, y: int, dark: bool) -> None:
        modules[y][x] = dark
        fixed[y][x] = True

    for i in range(size):
        setm(6, i, i % 2 == 0)
        setm(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    dist = max(abs(dx), abs(dy))
                    setm(x, y, dist not in (2, 4))
    align = ALIGN[version - 1]
    last = len(align) - 1
    for i, ax in enumerate(align):
        for j, ay in enumerate(align):
            if (i == 0 and j == 0) or (i == 0 and j == last) or (i == last and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setm(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def fmt(mask: int) -> None:
        d = (0 << 3) | mask
        r = d
        for _ in range(10):
            r = (r << 1) ^ ((r >> 9) * 0x537)
        b = ((d << 10) | r) ^ 0x5412

        def bit(i: int) -> bool:
            return ((b >> i) & 1) == 1

        for i in range(6):
            setm(8, i, bit(i))
        setm(8, 7, bit(6))
        setm(8, 8, bit(7))
        setm(7, 8, bit(8))
        for i in range(9, 15):
            setm(14 - i, 8, bit(i))
        for i in range(8):
            setm(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setm(8, size - 15 + i, bit(i))
        setm(8, size - 8, True)

    fmt(0)
    if version >= 7:
        r = version
        for _ in range(12):
            r = (r << 1) ^ ((r >> 11) * 0x1F25)
        b = (version << 12) | r
        for i in range(18):
            dark = ((b >> i) & 1) == 1
            a, c = size - 11 + i % 3, i // 3
            setm(a, c, dark)
            setm(c, a, dark)

    index = 0
    right = size - 1
    total_bits = len(codewords) * 8
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                up = ((right + 1) & 2) == 0
                y = size - 1 - vert if up else vert
                if not fixed[y][x] and index < total_bits:
                    modules[y][x] = ((codewords[index >> 3] >> (7 - (index & 7))) & 1) == 1
                    index += 1
        right -= 2

    masks = [
        lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
        lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
        lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
        lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
    ]

    def apply(m: int) -> None:
        for y in range(size):
            for x in range(size):
                if not fixed[y][x] and masks[m](x, y):
                    modules[y][x] = not modules[y][x]

    def penalty() -> int:
        p = 0
        lines = []
        for i in range(size):
            lines.append(modules[i])
            lines.append([row[i] for row in modules])
        for line in lines:
            run = 1
            for i in range(1, size + 1):
                if i < size and line[i] == line[i - 1]:
                    run += 1
                else:
                    if run >= 5:
                        p += run - 2
                    run = 1
            s = "".join("1" if v else "0" for v in line)
            for pattern in ("10111010000", "00001011101"):
                at = s.find(pattern)
                while at >= 0:
                    p += 40
                    at = s.find(pattern, at + 1)
        for y in range(size - 1):
            for x in range(size - 1):
                c = modules[y][x]
                if c == modules[y][x + 1] and c == modules[y + 1][x] and c == modules[y + 1][x + 1]:
                    p += 3
        dark = sum(1 for row in modules for v in row if v)
        return p + abs(dark * 20 - size * size * 10) // (size * size) * 10

    best, best_score = 0, None
    for m in range(8):
        apply(m)
        fmt(m)
        score = penalty()
        if best_score is None or score < best_score:
            best_score, best = score, m
        apply(m)
    apply(best)
    fmt(best)
    return modules


def qr_svg(text: str, label: str = "QR-код") -> str:
    m = qr_matrix(text)
    size, quiet = len(m), 4
    total = size + quiet * 2
    path = "".join(f"M{x + quiet} {y + quiet}h1v1h-1z" for y, row in enumerate(m) for x, dark in enumerate(row) if dark)
    return (f'<svg class="qr-code" viewBox="0 0 {total} {total}" role="img" aria-label="{label}" '
            f'shape-rendering="crispEdges"><rect width="{total}" height="{total}" fill="#fff"/>'
            f'<path d="{path}" fill="#000"/></svg>')
