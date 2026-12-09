"""Wire definitions and bounded command execution for version 1."""
from dataclasses import dataclass
from hashlib import sha256
from struct import pack, unpack_from

BLOCK = 16384
MAX_BYTES = 64 << 20
MAX_FRAMES = 512
MAX_PAYLOAD = 128 << 10
MAX_COMMANDS = 16384
MAX_WRITES = 65536
MAX_TOTAL = 1 << 23
DEFAULT = (7, 0, 0)
BLANK = (' ', DEFAULT)


class StreamError(ValueError):
    def __init__(self, code, offset=None):
        self.code, self.offset = code, offset
        super().__init__(code if offset is None else f'{code} at {offset}')


@dataclass(frozen=True, slots=True)
class Screen:
    rows: int
    cols: int
    cells: tuple
    row: int = 0
    col: int = 0
    pen: tuple = DEFAULT

    def body(self):
        result = bytearray(pack('<HHBBB', self.row, self.col, *self.pen))
        for char, attr in self.cells:
            text = char.encode('utf-8')
            result.append(len(text))
            result.extend(text)
            result.extend(attr)
        return bytes(result)

    def identity(self, body=None):
        return sha256(header(b'TUR1', self.rows, self.cols) +
                      (self.body() if body is None else body)).digest()


def header(magic, rows, cols):
    return pack('<4sHH', magic, rows, cols)


def u16(data, at=0):
    return unpack_from('<H', data, at)[0]


def u32(data, at=0):
    return unpack_from('<I', data, at)[0]


def attr(data, offset):
    for index, maximum in enumerate((15, 15, 3)):
        if data[index] > maximum:
            raise StreamError('attribute', offset + index)
    return tuple(data)


def text(data, count, offset):
    try:
        decoded = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise StreamError('utf8', offset + exc.start) from exc
    at = offset
    for char in decoded:
        if not (' ' <= char <= '~' or '\u00c0' <= char <= '\u00ff'):
            raise StreamError('scalar', at)
        at += 1 if char <= '~' else 2
    if len(decoded) != count:
        raise StreamError('text_count', offset)
    return decoded


def scroll(cells, cols, top, height, delta):
    start, end = top * cols, (top + height) * cols
    region = cells[start:end]
    fill = [BLANK] * (abs(delta) * cols)
    if delta > 0:
        cells[start:end] = fill + region[:-len(fill)]
    else:
        cells[start:end] = region[len(fill):] + fill


def execute(previous, payload, base, totals):
    """Apply to a private grid, checking each command before any of its writes."""
    rows, cols = previous.rows, previous.cols
    cells = list(previous.cells)
    row, col, pen = previous.row, previous.col, previous.pen
    commands = writes = items = ext_bytes = 0
    end = len(payload)

    def require(at, size, boundary):
        if size > boundary - at:
            raise StreamError('command_boundary', base + at)

    def charge(amount, at):
        nonlocal writes
        if writes + amount > MAX_WRITES or totals[1] + writes + amount > MAX_TOTAL:
            raise StreamError('write_limit', base + at)
        writes += amount

    def tlv(at, boundary, depth):
        nonlocal items
        while at < boundary:
            require(at, 3, boundary)
            tag, length = payload[at], u16(payload, at + 1)
            value = at + 3
            if tag not in (1, 2):
                raise StreamError('extension_tag', base + at)
            if length > boundary - value:
                raise StreamError('extension_length', base + at + 1)
            items += 1
            if items > 64:
                raise StreamError('extension_items', base + at)
            if tag == 2:
                if not length:
                    raise StreamError('extension_length', base + at + 1)
                if depth == 4:
                    raise StreamError('extension_depth', base + at)
                tlv(value, value + length, depth + 1)
            at = value + length

    at = 0
    sizes = {1: 4, 2: 3, 3: 4, 4: 8, 5: 6, 6: 2}
    while at < end:
        opcode = payload[at]
        start = at
        at += 1
        commands += 1
        if commands > MAX_COMMANDS or totals[0] + commands > MAX_TOTAL:
            raise StreamError('command_limit', base + start)
        if opcode not in sizes:
            raise StreamError('opcode', base + start)
        size = sizes[opcode]
        require(at, size, end)
        if opcode == 1:
            row, col = unpack_from('<HH', payload, at)
            if row >= rows or col >= cols:
                raise StreamError('coordinate', base + at + (2 if row < rows else 0))
        elif opcode == 2:
            pen = attr(payload[at:at + size], base + at)
        elif opcode == 3:
            count, length = unpack_from('<HH', payload, at)
            if not 1 <= count <= cols - col:
                raise StreamError('run_count', base + at)
            if not count <= length <= 2 * count or length > end - at - size:
                raise StreamError('run_length', base + at + 2)
            charge(count, start)
            begin = at + size
            decoded = text(payload[begin:begin + length], count, base + begin)
            index = row * cols + col
            cells[index:index + count] = [(char, pen) for char in decoded]
            col = min(col + count, cols - 1)
            size += length
        elif opcode == 4:
            top, left, height, width = unpack_from('<HHHH', payload, at)
            for i, valid in enumerate((top < rows, left < cols,
                                       1 <= height <= rows - top, 1 <= width <= cols - left)):
                if not valid:
                    raise StreamError('rectangle', base + at + 2 * i)
            charge(height * width, start)
            blanks = [BLANK] * width
            for r in range(top, top + height):
                index = r * cols + left
                cells[index:index + width] = blanks
        elif opcode == 5:
            top, height, delta = unpack_from('<HHh', payload, at)
            for i, valid in enumerate((top < rows, 1 <= height <= rows - top,
                                       0 < abs(delta) < height)):
                if not valid:
                    raise StreamError('scroll', base + at + 2 * i)
            charge(height * cols, start)
            scroll(cells, cols, top, height, delta)
        else:
            length = u16(payload, at)
            if length > end - at - size:
                raise StreamError('extension_length', base + at)
            ext_bytes += length
            if ext_bytes > 1024:
                raise StreamError('extension_bytes', base + at)
            tlv(at + size, at + size + length, 1)
            size += length
        at += size
    return Screen(rows, cols, tuple(cells), row, col, pen), (totals[0] + commands, totals[1] + writes)


def plan(previous, target):
    rows, cols = previous.rows, previous.cols

    def candidate(delta):
        old = previous.cells
        row, col, pen = previous.row, previous.col, previous.pen
        output = bytearray()
        if delta:
            old = list(old)
            scroll(old, cols, 0, rows, delta)
            output.extend(pack('<BHHh', 5, 0, rows, delta))
        for r in range(rows):
            start = r * cols
            c = 0
            while c < cols:
                index = start + c
                cell = target.cells[index]
                if old[index] == cell:
                    c += 1
                    continue
                stop = c + 1
                if cell == BLANK:
                    while stop < cols and target.cells[start + stop] == BLANK:
                        stop += 1
                    output.extend(pack('<BHHHH', 4, r, c, 1, stop - c))
                else:
                    color = cell[1]
                    while stop < cols:
                        i = start + stop
                        other = target.cells[i]
                        if other == BLANK or old[i] == other or other[1] != color:
                            break
                        stop += 1
                    if (row, col) != (r, c):
                        output.extend(pack('<BHH', 1, r, c))
                    if pen != color:
                        output.extend(bytes((2, *color)))
                    data = ''.join(char for char, _ in target.cells[index:start + stop]).encode()
                    output.extend(pack('<BHH', 3, stop - c, len(data)))
                    output.extend(data)
                    row, col, pen = r, min(stop, cols - 1), color
                c = stop
        if (row, col) != (target.row, target.col):
            output.extend(pack('<BHH', 1, target.row, target.col))
        if pen != target.pen:
            output.extend(bytes((2, *target.pen)))
        return output

    return min((candidate(delta) for delta in ((0, -1, 1) if rows > 1 else (0,))), key=len)
