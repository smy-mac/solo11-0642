"""Offline regression for the compact encoder on the two-pane log sample.

The expected snapshot and write counts come from an independently written TUS1
interpreter in this file, not from the production decoder.
"""
import hashlib
import io
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile
import unittest

from oracle import SPACE, WHITE, body, raw_frames, raw_header, replay
from terminal_update_stream import Decoder, Encoder, StreamError

ROWS, COLS, FRAMES = 24, 80, 48
SEED = 870391
PANE = (3, 1, 1)
SAMPLE_COMPACT_BYTES = 31762
SAMPLE_COMPACT_SHA256 = '700fcbce31675437d6b4f066333b13091cf3e73d8dee65c1469c86a526d11adf'
SAMPLE_COMPACT_WRITES = 55168
SAMPLE_DEFAULT_BYTES = 62859
SAMPLE_DEFAULT_WRITES = 118685
CLI = [sys.executable or '/usr/bin/python3', '-B', '-m', 'terminal_update_stream']


def pane_line(rng, label, count):
    alphabet = 'aé' if label % 2 == 0 else 'Zñ'
    return [(rng.choice(alphabet), PANE) for _ in range(count)]


def generate_sample():
    """The documented 48-frame recording, row and frame labels from zero."""
    rng = random.Random(SEED)
    upper = [pane_line(rng, label, COLS) for label in range(8)]
    lower = [pane_line(rng, label, 40) for label in range(8)]
    frames = [raw_header(ROWS, COLS)]
    for index in range(FRAMES):
        if index:
            upper = upper[1:] + [pane_line(rng, index + 7, COLS)]
            lower = [pane_line(rng, index, 40)] + lower[:-1]
        grid = [[SPACE] * COLS for _ in range(ROWS)]
        grid[0] = [('S', WHITE)] * COLS
        for offset, line in enumerate(upper):
            grid[2 + offset][:COLS] = line
        for offset, line in enumerate(lower):
            grid[12 + offset][:40] = line
        grid[23][0] = ('0' if index % 2 == 0 else '1', WHITE)
        pen = WHITE if index % 2 == 0 else PANE
        frames.append(body(grid, (23, 79), pen))
    return b''.join(frames)


def replay_counts(wire):
    """Independent TUS1 interpreter: snapshots, write cells, commands."""
    source = io.BytesIO(wire)
    magic, rows, cols = struct.unpack('<4sHH', source.read(8))
    assert magic == b'TUS1'
    grid = [[SPACE] * cols for _ in range(rows)]
    row = col = 0
    pen = WHITE
    snapshots = [raw_header(rows, cols)]
    writes = commands = 0
    while True:
        tag = source.read(1)
        seq = int.from_bytes(source.read(4), 'little')
        source.read(32)
        if tag == b'E':
            source.read(32)
            assert source.read() == b''
            return b''.join(snapshots), writes, commands
        assert tag == b'F' and seq == len(snapshots) - 1
        length = int.from_bytes(source.read(4), 'little')
        payload = source.read(length)
        source.read(4)
        at = 0
        while at < len(payload):
            opcode = payload[at]
            at += 1
            commands += 1
            if opcode == 1:
                row, col = struct.unpack_from('<HH', payload, at)
                at += 4
            elif opcode == 2:
                pen = tuple(payload[at:at + 3])
                at += 3
            elif opcode == 3:
                count, size = struct.unpack_from('<HH', payload, at)
                at += 4
                for offset, char in enumerate(payload[at:at + size].decode('utf8')):
                    grid[row][col + offset] = (char, pen)
                at += size
                col = min(cols - 1, col + count)
                writes += count
            elif opcode == 4:
                top, left, height, width = struct.unpack_from('<HHHH', payload, at)
                at += 8
                for line in range(top, top + height):
                    grid[line][left:left + width] = [SPACE] * width
                writes += height * width
            elif opcode == 5:
                top, height, delta = struct.unpack_from('<HHh', payload, at)
                at += 6
                saved = [line[:] for line in grid[top:top + height]]
                for line in range(height):
                    for column in range(cols):
                        grid[top + line][column] = saved[line - delta][column] \
                            if 0 <= line - delta < height else SPACE
                writes += height * cols
            elif opcode == 6:
                size = struct.unpack_from('<H', payload, at)[0]
                at += 2 + size
            else:
                raise AssertionError(opcode)
        snapshots.append(body(grid, (row, col), pen))


def encode(raw, encoding, cuts=None):
    outputs = []
    session = Encoder(outputs.append, encoding=encoding)
    if cuts is None:
        session.feed(raw)
    else:
        at = 0
        for size in cuts:
            session.feed(raw[at:at + size])
            at += size
        session.feed(raw[at:])
    summary = session.finish()
    return b''.join(outputs), summary


class Sample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = generate_sample()
        cls.compact, cls.compact_summary = encode(cls.raw, 'compact')
        cls.default, cls.default_summary = encode(cls.raw, 'default')

    def restored(self):
        output = []
        decoder = Decoder(output.append)
        decoder.feed(self.compact)
        decoder.finish()
        return raw_header(ROWS, COLS) + b''.join(screen.body() for screen in output)

    def test_expected_snapshot_and_wire(self):
        expected, writes, _ = replay_counts(self.compact)
        self.assertEqual(expected, self.raw)
        self.assertEqual(replay(self.compact)[0], self.raw)
        self.assertEqual(len(self.compact), SAMPLE_COMPACT_BYTES)
        self.assertEqual(hashlib.sha256(self.compact).hexdigest(), SAMPLE_COMPACT_SHA256)
        self.assertLessEqual(len(self.compact), 33000)
        self.assertEqual(writes, SAMPLE_COMPACT_WRITES)
        self.assertLessEqual(writes, 56000)

    def test_expected_constants_are_discriminating(self):
        # A byte appended to or removed from the stream, a corpus-level write
        # miscount, or a stale digest must not satisfy the regression.
        self.assertNotEqual(hashlib.sha256(self.compact + b'\0').hexdigest(), SAMPLE_COMPACT_SHA256)
        self.assertNotEqual(len(self.compact) + 1, SAMPLE_COMPACT_BYTES)
        self.assertNotEqual(replay_counts(self.compact)[1] + 1, SAMPLE_COMPACT_WRITES)
        changed = bytearray(self.compact)
        changed[40] ^= 1  # inside the first frame payload
        self.assertNotEqual(bytes(changed), self.compact)

    def test_default_unchanged_and_compact_not_worse(self):
        baseline, baseline_writes, _ = replay_counts(self.default)
        compact, compact_writes, _ = replay_counts(self.compact)
        self.assertEqual(len(self.default), SAMPLE_DEFAULT_BYTES)
        self.assertEqual(baseline_writes, SAMPLE_DEFAULT_WRITES)
        self.assertEqual(baseline, compact)
        self.assertLessEqual(len(self.compact), len(self.default))
        self.assertLessEqual(compact_writes, baseline_writes)

    def test_snapshot_contains_characters_attributes_cursor_and_pen(self):
        frames = list(raw_frames(self.restored()))
        self.assertEqual(len(frames), FRAMES)
        rows, cols = ROWS, COLS
        for index, (grid, cursor, pen) in enumerate(frames):
            self.assertEqual(len(grid), rows)
            self.assertTrue(all(len(line) == cols for line in grid))
            self.assertEqual(cursor, (23, 79))
            self.assertEqual(pen, WHITE if index % 2 == 0 else PANE)
            self.assertEqual(grid[0][0], ('S', WHITE))
            self.assertEqual(grid[23][0], (('0' if index % 2 == 0 else '1'), WHITE))
            self.assertTrue(all(cell == SPACE for cell in grid[23][1:]))

    def test_split_invariance(self):
        plans = ([len(self.raw)], [1, 3, 7] + [16384] * 40, [17] * 400,
                 [16384, 1, 8192, 2, 4096, 3], [1000, 20000, 3, 16384, 500, 9000, 1] * 8)
        for plan in plans:
            with self.subTest(plan=plan[:4]):
                self.assertEqual(encode(self.raw, 'compact', plan)[0], self.compact)

    def test_summary_matches_decode_and_replay(self):
        output = []
        decoder = Decoder(output.append)
        for at in range(0, len(self.compact), 997):
            decoder.feed(self.compact[at:at + 997])
        summary = decoder.finish()
        self.assertEqual(summary, self.compact_summary)
        self.assertEqual(summary['frames'], FRAMES)
        self.assertEqual(summary['raw_sha256'], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(raw_header(ROWS, COLS) + b''.join(
            screen.body() for screen in output), self.raw)


class Publication(unittest.TestCase):
    def run_cli(self, *args, **kwargs):
        return subprocess.run(CLI + [str(arg) for arg in args], capture_output=True,
                              timeout=120, **kwargs)

    def test_cli_compact_verify_decode_and_recovery(self):
        raw = generate_sample()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, target, restored = root / 'raw', root / 'wire', root / 'restored'
            source.write_bytes(raw)
            target.write_bytes(b'previous published data')
            result = self.run_cli('encode', source, '-o', target, '--compact')
            self.assertEqual(result.returncode, 0, result.stderr)
            wire = target.read_bytes()
            self.assertEqual(wire, encode(raw, 'compact')[0])
            self.assertEqual(len(wire), SAMPLE_COMPACT_BYTES)
            self.assertEqual(self.run_cli('verify', target).returncode, 0)
            decoded = self.run_cli('decode', target, '-o', restored)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(restored.read_bytes(), raw)
            # Rejecting input keeps the published target byte-for-byte.
            truncated = self.run_cli('encode', '-', '-o', target, '--compact', input=raw[:-1])
            self.assertEqual(truncated.returncode, 1)
            self.assertIn(b'truncated', truncated.stderr)
            self.assertEqual(target.read_bytes(), wire)
            # Corrected input rerun to the same target republishes and replays.
            again = self.run_cli('encode', source, '-o', target, '--compact')
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(target.read_bytes(), wire)
            self.assertEqual(self.run_cli('verify', target).returncode, 0)
            self.assertEqual(list(root.glob('.tus-*/pending')), [])


class Bounds(unittest.TestCase):
    def test_compact_never_worse_across_shapes(self):
        rng = random.Random(11)
        alphabet = 'abZñé'
        for rows, cols, count in ((1, 1, 3), (1, 9, 5), (3, 1, 4), (4, 3, 6),
                                  (8, 16, 9), (12, 40, 12)):
            grid = [[SPACE] * cols for _ in range(rows)]
            frames = [raw_header(rows, cols)]
            for index in range(count):
                for _ in range(rng.randint(0, rows * cols)):
                    grid[rng.randrange(rows)][rng.randrange(cols)] = (
                        rng.choice(alphabet), (rng.randrange(4), rng.randrange(4), rng.randrange(3)))
                if index % 3:
                    grid.pop(0)
                    grid.append([(rng.choice(alphabet), (1, 0, 0)) if rng.randrange(3)
                                 else SPACE for _ in range(cols)])
                frames.append(body(grid, (rng.randrange(rows), rng.randrange(cols)),
                                   (rng.randrange(4), 0, 0)))
            raw = b''.join(frames)
            with self.subTest(rows=rows, cols=cols):
                compact, _ = encode(raw, 'compact')
                default, _ = encode(raw, 'default')
                self.assertEqual(replay_counts(compact)[0], raw)
                self.assertLessEqual(len(compact), len(default))
                self.assertLessEqual(replay_counts(compact)[1], replay_counts(default)[1])
                self.assertLessEqual(replay_counts(compact)[2], replay_counts(default)[2])

    def test_empty_single_row_and_frame_limit(self):
        empty = raw_header(1, 1)
        wire, summary = encode(empty, 'compact')
        self.assertEqual(summary['frames'], 0)
        self.assertEqual(replay(wire)[0], empty)
        one = raw_header(1, 3) + body([[('a', WHITE), SPACE, SPACE]], (0, 1), WHITE)
        wire, _ = encode(one, 'compact')
        self.assertEqual(replay(wire)[0], one)
        raw = raw_header(1, 1) + body([[SPACE]], (0, 0), WHITE) * 512
        wire, summary = encode(raw, 'compact')
        self.assertEqual(summary['frames'], 512)
        self.assertEqual(replay(wire)[0], raw)
        overflow = raw_header(1, 1) + body([[SPACE]], (0, 0), WHITE) * 513
        with self.assertRaisesRegex(StreamError, '^frame_limit'):
            encode(overflow, 'compact')

    def test_truncation_offset_from_stream_start(self):
        whole = raw_header(1, 3) + body([[('a', WHITE), SPACE, SPACE]], (0, 1), WHITE)
        for length in (1, 4, 9, 16, len(whole) - 1):
            with self.subTest(length=length):
                with self.assertRaisesRegex(StreamError, f'^truncated at {length}$'):
                    encode(whole[:length], 'compact')

    def test_bad_input_still_rejected(self):
        raw = bytearray(raw_header(1, 3) + body([[('é', WHITE), SPACE, SPACE]], (0, 1), WHITE))
        self.assertEqual(raw[15], 2)  # first cell length (header 8 + cursor 4 + pen 3)
        raw[15] = 3
        with self.assertRaisesRegex(StreamError, '^cell_length'):
            encode(bytes(raw), 'compact')
        with self.assertRaises(ValueError):
            Encoder(encoding='bogus')


if __name__ == '__main__':
    unittest.main()
