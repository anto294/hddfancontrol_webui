"""Draw a text as a QR code (ISO/IEC 18004), for the two-factor login (twofactor.py).

The code holds the secret of the login, so no service of somebody else draws
it, and a library would be one more dependency for this alone. Only what is
needed: bytes, error correction level M (15 % of the code may be unreadable),
the versions up to 20 (97 modules a side, 666 bytes).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

# For each version at level M: the error correction bytes of a block, and the blocks.
_CORRECTION = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26)
_BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16)
# Which modules each mask inverts.
_MASKS: tuple[Callable[[int, int], bool], ...] = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)

Grid = list[list[bool]]


# ---------------------------
#   _capacity
# ---------------------------
def _capacity(version: int) -> int:
    """How many bytes, data and error correction, a version holds."""
    modules = (16 * version + 128) * version + 64
    if version >= 2:
        across = version // 7 + 2  # alignment patterns
        modules -= (25 * across - 10) * across - 55
        if version >= 7:
            modules -= 36  # the version, twice
    return modules // 8


# ---------------------------
#   _multiply
# ---------------------------
def _multiply(a: int, b: int) -> int:
    """The product of two numbers of the field that the error correction is computed in, GF(2^8) modulo 0x11d."""
    result = 0
    while b:
        result ^= a * (b & 1)
        a = (a << 1) ^ (a >> 7) * 0x11D
        b >>= 1
    return result


# ---------------------------
#   _correction
# ---------------------------
def _correction(data: bytes, count: int) -> bytes:
    """The count error correction bytes of a block (Reed-Solomon)."""
    divisor = [0] * (count - 1) + [1]
    root = 1
    for _ in range(count):
        divisor = [_multiply(value, root) ^ after for value, after in zip(divisor, [*divisor[1:], 0], strict=True)]
        root = _multiply(root, 2)
    rest = [0] * count
    for byte in data:
        factor = byte ^ rest[0]
        rest = [value ^ _multiply(term, factor) for value, term in zip([*rest[1:], 0], divisor, strict=True)]
    return bytes(rest)


# ---------------------------
#   _codewords
# ---------------------------
def _codewords(data: bytes, version: int) -> bytes:
    """Everything that a version holds: the data as the code writes it, filled up, with the error correction, interleaved."""
    correction, blocks, capacity = _CORRECTION[version - 1], _BLOCKS[version - 1], _capacity(version)
    room = capacity - correction * blocks
    bits = f"0100{len(data):0{8 if version < 10 else 16}b}" + "".join(f"{byte:08b}" for byte in data)
    bits += "0" * min(4, 8 * room - len(bits))
    bits += "0" * (-len(bits) % 8)
    content = bytes(int(bits[i : i + 8], 2) for i in range(0, len(bits), 8))
    content += bytes((0xEC, 0x11)[i % 2] for i in range(room - len(content)))
    # The first blocks are shorter by one, when the bytes do not divide.
    short, longer = room // blocks, room % blocks
    parts, begin = [], 0
    for number in range(blocks):
        end = begin + short + (number >= blocks - longer)
        parts.append(content[begin:end])
        begin = end
    checks = [_correction(part, correction) for part in parts]
    return bytes(part[i] for i in range(short + 1) for part in parts if i < len(part)) + bytes(
        check[i] for i in range(correction) for check in checks
    )


# ---------------------------
#   _patterns
# ---------------------------
def _patterns(version: int) -> tuple[Grid, Grid]:
    """The modules that are the same in every code of a version, and which these are (with the room of the format)."""
    size = 4 * version + 17
    dark: Grid = [[False] * size for _ in range(size)]
    fixed: Grid = [[False] * size for _ in range(size)]

    def draw(x: int, y: int, value: bool) -> None:
        if 0 <= x < size and 0 <= y < size:
            dark[y][x], fixed[y][x] = value, True

    for i in range(size):  # the dotted lines
        draw(6, i, i % 2 == 0)
        draw(i, 6, i % 2 == 0)
    count = version // 7 + 2
    step = (4 * version + 2 * count + 1) // (2 * count - 2) * 2
    places = [6, *sorted(size - 7 - i * step for i in range(count - 1))] if version > 1 else []
    corners = ((6, 6), (6, size - 7), (size - 7, 6))
    for x, y in ((x, y) for x in places for y in places if (x, y) not in corners):  # the small squares
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                draw(x + dx, y + dy, max(abs(dx), abs(dy)) != 1)
    for x, y in ((3, 3), (size - 4, 3), (3, size - 4)):  # the three big ones, with their white edge
        for dx in range(-4, 5):
            for dy in range(-4, 5):
                draw(x + dx, y + dy, max(abs(dx), abs(dy)) not in (2, 4))
    for i in range(9):  # room for the format: which mask it is, _format
        draw(8, i, dark[i][8])
        draw(i, 8, dark[8][i])
        if i < 8:
            draw(size - 1 - i, 8, False)
            draw(8, size - 1 - i, i == 7)
    if version >= 7:
        rest = version
        for _ in range(12):
            rest = (rest << 1) ^ (rest >> 11) * 0x1F25
        for i in range(18):
            bit = bool((version << 12 | rest) >> i & 1)
            draw(size - 11 + i % 3, i // 3, bit)
            draw(i // 3, size - 11 + i % 3, bit)
    return dark, fixed


# ---------------------------
#   _format
# ---------------------------
def _format(dark: Grid, mask: int) -> None:
    """Write which mask a code has, and its level (M), in both places."""
    size, rest = len(dark), mask  # level M is 0
    for _ in range(10):
        rest = (rest << 1) ^ (rest >> 9) * 0x537
    bits = [bool(((mask << 10 | rest) ^ 0x5412) >> i & 1) for i in range(15)]
    first = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8)] + [(14 - i, 8) for i in range(9, 15)]
    second = [(size - 1 - i, 8) for i in range(8)] + [(8, size - 15 + i) for i in range(8, 15)]
    for places in (first, second):
        for (x, y), bit in zip(places, bits, strict=True):
            dark[y][x] = bit


# ---------------------------
#   _path
# ---------------------------
def _path(fixed: Grid) -> Iterator[tuple[int, int]]:
    """The free modules in the order in which the bits fill them: in pairs of columns from the right, up and then down."""
    size = len(fixed)
    for right in [*range(size - 1, 6, -2), 5, 3, 1]:  # the column 6 is a dotted line
        upward = (right + 1) & 2 == 0
        for row in range(size):
            y = size - 1 - row if upward else row
            for x in (right, right - 1):
                if not fixed[y][x]:
                    yield x, y


# ---------------------------
#   _penalty
# ---------------------------
def _penalty(dark: Grid) -> int:
    """How hard a code is to read: long runs, squares, what looks like a corner, more of one colour than of the other."""
    size, result = len(dark), 0
    rows = ["".join("01"[module] for module in row) for row in dark]
    for line in (*rows, *("".join(column) for column in zip(*rows, strict=True))):
        for run in line.replace("01", "0 1").replace("10", "1 0").split():
            result += max(0, len(run) - 2) if len(run) >= 5 else 0
        for corner in ("10111010000", "00001011101"):
            result += 40 * sum(line.startswith(corner, i) for i in range(size - 10))
    for above, below in zip(rows, rows[1:], strict=False):
        result += 3 * sum(above[i : i + 2] + below[i : i + 2] in ("0000", "1111") for i in range(size - 1))
    black = sum(row.count("1") for row in rows)
    return result + 10 * (abs(20 * black - 10 * size * size) // (size * size))


# ---------------------------
#   matrix
# ---------------------------
def matrix(text: str) -> list[str]:
    """The QR code of a text, row by row, "1" for a dark module. Raises ValueError for a text that is too long."""
    data = text.encode()
    for version in range(1, len(_BLOCKS) + 1):
        room = _capacity(version) - _CORRECTION[version - 1] * _BLOCKS[version - 1]
        if len(data) + (2 if version < 10 else 3) <= room:
            break
    else:
        raise ValueError("The text is too long for a QR code")
    dark, fixed = _patterns(version)
    bits = "".join(f"{byte:08b}" for byte in _codewords(data, version))
    path = list(_path(fixed))
    best: tuple[int, Grid] | None = None
    for number, inverts in enumerate(_MASKS):
        grid = [row[:] for row in dark]
        for i, (x, y) in enumerate(path):  # a few modules are left after the last bit
            grid[y][x] = (i < len(bits) and bits[i] == "1") != inverts(x, y)
        _format(grid, number)
        penalty = _penalty(grid)
        if best is None or penalty < best[0]:
            best = penalty, grid
    if best is None:  # there are always masks
        raise ValueError("no mask")
    return ["".join("01"[module] for module in row) for row in best[1]]
