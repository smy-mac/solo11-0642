"""Independent matrix interpreter for valid fixture and workload streams."""
import hashlib
import io
import struct
import zlib

WHITE = (7, 0, 0)
SPACE = (' ', WHITE)


def raw_header(rows, cols):
    return struct.pack('<4sHH', b'TUR1', rows, cols)


def body(grid, cursor, pen):
    pieces = [struct.pack('<HH', *cursor), bytes(pen)]
    for line in grid:
        for char, color in line:
            encoded = char.encode('utf-8')
            pieces.extend((bytes([len(encoded)]), encoded, bytes(color)))
    return b''.join(pieces)


def raw_frames(raw):
    source = io.BytesIO(raw)
    magic, rows, cols = struct.unpack('<4sHH', source.read(8))
    assert magic == b'TUR1'
    while source.tell() < len(raw):
        row, col, fg, bg, flags = struct.unpack('<HHBBB', source.read(7))
        grid = []
        for _ in range(rows):
            line = []
            for _ in range(cols):
                n = source.read(1)[0]
                char = source.read(n).decode('utf8')
                color = tuple(source.read(3))
                assert n in (1, 2) and len(char) == 1 and len(color) == 3
                line.append((char, color))
            grid.append(line)
        yield grid, (row, col), (fg, bg, flags)


def fixture(rows, cols, frames):
    """Build a handwritten update stream from (commands, expected body) pairs."""
    prefix = struct.pack('<4sHH', b'TUS1', rows, cols)
    raw = raw_header(rows, cols)
    current = body([[SPACE] * cols for _ in range(rows)], (0, 0), WHITE)
    pieces = [prefix]
    for index, (commands, expected) in enumerate(frames):
        data = b'F' + index.to_bytes(4, 'little') + hashlib.sha256(raw + current).digest()
        data += len(commands).to_bytes(4, 'little') + commands
        pieces.extend((data, zlib.crc32(data).to_bytes(4, 'little')))
        current = expected
    pieces.append(b'E' + len(frames).to_bytes(4, 'little') + hashlib.sha256(raw + current).digest())
    stream = b''.join(pieces)
    return stream + hashlib.sha256(stream).digest()


def replay(wire):
    source = io.BytesIO(wire)
    magic, rows, cols = struct.unpack('<4sHH', source.read(8))
    assert magic == b'TUS1'
    grid = [[SPACE for _ in range(cols)] for _ in range(rows)]
    row = col = 0
    pen = WHITE
    raw = raw_header(rows, cols)
    previous = body(grid, (row, col), pen)
    snapshots = [raw]
    counts = [0] * 7
    while True:
        start = source.tell()
        tag = source.read(1)
        index = int.from_bytes(source.read(4), 'little')
        assert index == len(snapshots) - 1
        identity = hashlib.sha256(raw + previous).digest()
        assert source.read(32) == identity
        if tag == b'E':
            assert source.read(32) == hashlib.sha256(wire[:source.tell() - 32]).digest()
            assert source.read() == b''
            return b''.join(snapshots), identity.hex(), counts[1:]
        assert tag == b'F'
        length = int.from_bytes(source.read(4), 'little')
        cmd = io.BytesIO(source.read(length))
        boundary = source.tell()
        assert source.read(4) == zlib.crc32(wire[start:boundary]).to_bytes(4, 'little')
        while op := cmd.read(1):
            counts[op[0]] += 1
            if op == b'\x01':
                row, col = struct.unpack('<HH', cmd.read(4))
            elif op == b'\x02':
                pen = tuple(cmd.read(3))
            elif op == b'\x03':
                n, length = struct.unpack('<HH', cmd.read(4))
                run = cmd.read(length).decode('utf8')
                assert len(run) == n and col + n <= cols
                for i, char in enumerate(run):
                    grid[row][col + i] = (char, pen)
                col = min(cols - 1, col + n)
            elif op == b'\x04':
                top, left, height, width = struct.unpack('<HHHH', cmd.read(8))
                for r in range(top, top + height):
                    for c in range(left, left + width):
                        grid[r][c] = SPACE
            elif op == b'\x05':
                top, height, delta = struct.unpack('<HHh', cmd.read(6))
                saved = [grid[r][:] for r in range(top, top + height)]
                for r in range(height):
                    for c in range(cols):
                        grid[top + r][c] = saved[r - delta][c] if 0 <= r - delta < height else SPACE
            elif op == b'\x06':
                length = int.from_bytes(cmd.read(2), 'little')
                assert len(cmd.read(length)) == length
            else:
                raise AssertionError(op)
        previous = body(grid, (row, col), pen)
        snapshots.append(previous)
