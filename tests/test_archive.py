"""Offline regression for sealed archives and bounded random-access replay."""
import hashlib
import os
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

from oracle import SPACE, WHITE, body, fixture, raw_header, replay
from terminal_update_stream import ArchivedRecording, Decoder, Encoder, StreamError
from terminal_update_stream.archive import (HEADER, HEADER_SIZE, MAGIC,
                                           PAGE_ENTRY, PAGE_HEADER, PAGE_SIZE,
                                           RECORD, VERSION)
from terminal_update_stream.files import seal

CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m',
       'terminal_update_stream']
ROWS, COLS, FRAMES = 24, 80, 48
MAX_ARCHIVE = 20000
MAX_LOCATE = 4096


def encode(raw):
    out = []
    session = Encoder(out.append)
    session.feed(raw)
    session.finish()
    return b''.join(out)


def decode(wire):
    screens = []
    session = Decoder(screens.append)
    session.feed(wire)
    session.finish()
    return screens


def baseline_workload(name, seed):
    """The repository baseline generator, loaded off the real import path."""
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('baseline_generator',
                                                  root / 'tools' / 'verify_baseline.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.generate(name, seed)


def workload(name, seed):
    """The two budget inputs, generated with the frozen baseline algorithm."""
    if name == 'sparse':
        return baseline_workload(name, seed)
    rng = random.Random(seed)
    grid = [[SPACE] * COLS for _ in range(ROWS)]
    frames = [raw_header(ROWS, COLS)]
    colors = [WHITE, (1, 0, 1), (4, 2, 0), (15, 0, 2)]
    alphabet = 'abcdefXYZéàñ0123456789'
    for frame in range(FRAMES):
        row, col = rng.randrange(ROWS), rng.randrange(COLS)
        pen = rng.choice(colors)
        if name == 'sparse':
            for _ in range(7):
                r, c = rng.randrange(ROWS), rng.randrange(COLS)
                grid[r][c] = (rng.choice(alphabet), pen) if rng.randrange(4) else SPACE
        else:
            grid.pop(0)
            line = f'{frame:04d} ' + ''.join(rng.choices(alphabet, k=60))
            grid.append([SPACE] * (COLS - len(line)) + [(char, pen) for char in line])
            row, col = ROWS - 1, COLS - 1
        frames.append(body(grid, (row, col), pen))
    return b''.join(frames)


class Sealed(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def publish(self, raw, name='source.tus'):
        source = self.root / name
        target = self.root / (name + '.tua')
        source.write_bytes(raw)
        with source.open('rb', buffering=0) as handle:
            result = seal(handle, target)
        return source, target, result

    def test_workload_budgets_locate_and_step(self):
        for name, seed in (('sparse', 870391), ('scroll', 870392)):
            with self.subTest(workload=name):
                raw = workload(name, seed)
                screens = decode(encode(raw))
                self.assertEqual(len(screens), FRAMES)
                source, target, result = self.publish(encode(raw), name + '.tus')
                self.assertEqual(result['frames'], FRAMES)
                self.assertLessEqual(target.stat().st_size, MAX_ARCHIVE)
                for frame in range(FRAMES):
                    with ArchivedRecording(target) as recording:
                        screen = recording.locate(frame)
                    self.assertEqual(screen.body(), screens[frame].body())
                    self.assertLessEqual(recording.bytes_read, MAX_LOCATE)
                with ArchivedRecording(target) as recording:
                    screen = recording.locate(FRAMES - 1)
                    self.assertEqual(screen.body(), screens[-1].body())
                    self.assertIsNone(recording.step())
                with ArchivedRecording(target) as recording:
                    start = 17
                    screen = recording.locate(start)
                    for frame in range(start, FRAMES):
                        self.assertEqual(screen.body(), screens[frame].body())
                        screen = recording.step()
                    self.assertIsNone(screen)

    def test_empty_repeat_and_comment_streams(self):
        cases = {
            'empty': fixture(2, 3, []),
            'repeats': fixture(1, 3, [(b'', body([[SPACE] * 3], (0, 0), WHITE))] * 3),
            'extension': fixture(1, 3, [(bytes.fromhex('060600020300010000'),
                                         body([[SPACE] * 3], (0, 0), WHITE))]),
        }
        for name, wire in cases.items():
            with self.subTest(name=name):
                screens = decode(wire)
                _, target, result = self.publish(wire, name)
                self.assertEqual(result['frames'], len(screens))
                with ArchivedRecording(target) as recording:
                    self.assertEqual(recording.frames, len(screens))
                    for frame, expected in enumerate(screens):
                        screen = recording.locate(frame)
                        self.assertEqual(screen.body(), expected.body())
                        self.assertEqual((screen.row, screen.col, screen.pen),
                                         (expected.row, expected.col, expected.pen))
                    for frame in (-1, len(screens), 1 << 20):
                        with self.assertRaisesRegex(StreamError, '^frame_range$'):
                            recording.locate(frame)

    def test_locate_failure_keeps_previous_picture(self):
        raw = workload('sparse', 870391)
        wire = encode(raw)
        _, target, _ = self.publish(wire)
        screens = decode(wire)
        held = screens[2]
        with ArchivedRecording(target) as recording:
            first = recording.locate(0)
            with self.assertRaisesRegex(StreamError, '^frame_range$'):
                recording.locate(FRAMES)
            recovered = recording.locate(1)
            self.assertEqual(recovered.body(), screens[1].body())
            del held, first

    def test_multi_page_archive(self):
        rng = random.Random(11)
        count = 100
        grid = [[SPACE] * COLS for _ in range(ROWS)]
        raw = raw_header(ROWS, COLS)
        for _ in range(count):
            for _ in range(8):
                r, c = rng.randrange(ROWS), rng.randrange(COLS)
                grid[r][c] = (rng.choice('abé'), (rng.randrange(16), 0, 0))
            raw += body([line[:] for line in grid], (0, 0), WHITE)
        wire = encode(raw)
        screens = decode(wire)
        self.assertEqual(len(screens), count)
        _, target, result = self.publish(wire, 'many.tus')
        self.assertEqual(result['frames'], count)
        with ArchivedRecording(target) as recording:
            for frame in range(0, count, 7):
                self.assertEqual(recording.locate(frame).body(), screens[frame].body())
            screen = recording.locate(0)
            for frame in range(1, count):
                screen = recording.step()
                self.assertEqual(screen.body(), screens[frame].body())
            self.assertIsNone(recording.step())

    def test_source_errors_keep_the_old_target(self):
        good = fixture(1, 3, [(b'', body([[SPACE] * 3], (0, 0), WHITE))])
        broken = bytearray(good)
        broken[0] ^= 0x80
        target = self.root / 'target.tua'
        target.write_bytes(b'prior published archive bytes')
        source = self.root / 'broken.tus'
        source.write_bytes(broken)
        with source.open('rb', buffering=0) as handle, self.assertRaises(StreamError) as caught:
            seal(handle, target)
        self.assertEqual(caught.exception.code, 'magic')
        self.assertEqual(caught.exception.offset, 0)
        self.assertEqual(target.read_bytes(), b'prior published archive bytes')
        absent = self.root / 'absent.tua'
        truncated = good[:-1]
        source.write_bytes(truncated)
        with source.open('rb', buffering=0) as handle, self.assertRaises(StreamError) as caught:
            seal(handle, absent)
        self.assertEqual(caught.exception.code, 'truncated')
        self.assertEqual(caught.exception.offset, len(truncated))
        self.assertFalse(absent.exists())

    def test_symlink_hardlink_and_same_file(self):
        good = fixture(1, 3, [(b'', body([[SPACE] * 3], (0, 0), WHITE))])
        source, target, _ = self.publish(good)
        link = self.root / 'link.tua'
        link.symlink_to(target)
        with source.open('rb', buffering=0) as handle, self.assertRaises(StreamError) as caught:
            seal(handle, link)
        self.assertEqual(caught.exception.code, 'target_type')
        hard = self.root / 'hard.tua'
        hard.hardlink_to(source)
        with source.open('rb', buffering=0) as handle, self.assertRaises(StreamError) as caught:
            seal(handle, hard)
        self.assertEqual(caught.exception.code, 'target_is_input')

    def test_cli_seal_and_replay_continue_after_damage(self):
        wire = encode(workload('scroll', 870392))
        screens = decode(wire)
        source = self.root / 'stream.tus'
        archive = self.root / 'stream.tua'
        source.write_bytes(wire)
        sealed = subprocess.run(CLI + ['seal', str(source), '-o', str(archive)],
                                capture_output=True, timeout=30)
        self.assertEqual(sealed.returncode, 0, sealed.stderr)
        for frame in (0, 23, 47):
            out = self.root / f'replay-{frame}.tur'
            run = subprocess.run(CLI + ['replay', str(archive), '--frame', str(frame),
                                        '-o', str(out)], capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            data = out.read_bytes()
            self.assertEqual(data[:8], raw_header(ROWS, COLS))
            expected = raw_header(ROWS, COLS) + b''.join(
                screen.body() for screen in screens[frame:])
            self.assertEqual(data, expected)
        out_of_range = subprocess.run(CLI + ['replay', str(archive), '--frame', '48',
                                             '-o', str(self.root / 'none.tur')],
                                      capture_output=True, timeout=30)
        self.assertEqual(out_of_range.returncode, 1)
        self.assertIn(b'frame_range', out_of_range.stderr)


class Damage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.wire = encode(workload('sparse', 870391))
        cls.screens = decode(cls.wire)
        cls.source = cls.root / 'source.tus'
        cls.archive = cls.root / 'source.tua'
        cls.source.write_bytes(cls.wire)
        with cls.source.open('rb', buffering=0) as handle:
            seal(handle, cls.archive)
        cls.data = cls.archive.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def probe(self, position):
        damaged = bytearray(self.data)
        damaged[position] ^= 0x01
        path = self.root / 'damaged.tua'
        path.write_bytes(damaged)
        try:
            recording = ArchivedRecording(path)
        except StreamError:
            return None, 'rejected'
        bad = []
        try:
            for frame in range(FRAMES):
                try:
                    if recording.locate(frame).body() != self.screens[frame].body():
                        return recording, 'silent'
                except StreamError:
                    bad.append(frame)
            # Frames outside every unreadable group must resolve unaffected.
            if bad:
                groups = {frame // 8 for frame in bad}
                for frame in range(FRAMES):
                    if frame // 8 not in groups:
                        self.assertEqual(recording.locate(frame).body(),
                                         self.screens[frame].body())
        finally:
            recording.close()
        return bad, 'ok'

    def test_one_bit_flip_is_local_and_explicit(self):
        rng = random.Random(7)
        positions = sorted(rng.sample(range(HEADER_SIZE, len(self.data)), 24))
        positions += [HEADER_SIZE, len(self.data) - 1, len(self.data) - 100]
        for position in positions:
            with self.subTest(position=position):
                bad, verdict = self.probe(position)
                self.assertNotEqual(verdict, 'silent')
                if verdict == 'rejected':
                    continue
                self.assertLessEqual(len(bad), 8)
                if bad:
                    self.assertEqual(max(bad) - min(bad) + 1, len(bad))
                    self.assertLessEqual(max(bad) - min(bad) + 1, 8)

    def test_session_stops_before_damage_and_can_resume(self):
        path = self.root / 'damaged.tua'
        # Pick a record inside the third group and break exactly that frame.
        damaged = bytearray(self.data)
        for frame, tag, rows, cols, raw_size, stored, crc, offset in self._records():
            if frame == 19:
                damaged[offset + RECORD.size + stored // 2] ^= 0x01
                break
        else:
            self.fail('frame 19 record missing')
        path.write_bytes(damaged)
        with ArchivedRecording(path) as recording:
            screen = recording.locate(8)
            for frame in range(8, 19):
                self.assertEqual(screen.body(), self.screens[frame].body())
                if frame < 18:
                    screen = recording.step()
            with self.assertRaises(StreamError):
                recording.step()
            recovered = recording.locate(24)
            self.assertEqual(recovered.body(), self.screens[24].body())
            self.assertEqual(recording.step().body(), self.screens[25].body())

    def _records(self):
        at = HEADER_SIZE  # the first record follows the header
        limit = len(self.data) - ((FRAMES + 7) // 8) * PAGE_SIZE
        while at < limit:
            tag, frame, rows, cols, raw_size, stored = struct.unpack_from('<BHHHII', self.data, at)
            yield frame, tag, rows, cols, raw_size, stored, \
                struct.unpack_from('<I', self.data, at + RECORD.size + stored)[0], at
            at += RECORD.size + stored + 4

    def test_valid_crc_but_illegal_body_is_rejected(self):
        """A record whose CRC checks out may still violate v1 constraints."""
        def rebuild(records):
            blob = bytearray(HEADER_SIZE)
            entries = []
            for tag, frame, raw_size, stored in records:
                offset = len(blob)
                blob += RECORD.pack(tag, frame, ROWS, COLS, raw_size, len(stored))
                blob += stored + struct.pack('<I', zlib.crc32(stored))
                entries.append((frame, tag, raw_size, len(stored),
                                zlib.crc32(stored), offset))
            pages = (FRAMES + 7) // 8
            for group in range(pages):
                page = list(entries[group * 8:(group + 1) * 8])
                body_bytes = PAGE_HEADER.pack(0, group * 8, len(page), ROWS, COLS, 8, 1)
                body_bytes += b''.join(PAGE_ENTRY.pack(*entry) for entry in page)
                body_bytes += bytes(PAGE_SIZE - len(body_bytes))
                blob += struct.pack('<I', zlib.crc32(body_bytes[4:])) + body_bytes[4:]
            fields = struct.pack('<4sHHBH32s', MAGIC, ROWS, COLS, VERSION, FRAMES,
                                hashlib.sha256(blob[HEADER_SIZE:]).digest())
            blob[0:HEADER_SIZE] = fields + struct.pack('<I', zlib.crc32(fields))
            return bytes(blob)

        records = []
        for frame, tag, rows, cols, raw_size, stored, crc, offset in self._records():
            records.append((tag, frame, raw_size, self.data[offset + RECORD.size:
                                                           offset + RECORD.size + stored]))
        body = bytearray(zlib.decompress(records[0][3]))
        body[9] = 99  # pen/attribute byte out of range; CRC still matches
        records[0] = (records[0][0], records[0][1], len(body), zlib.compress(bytes(body), 9))
        path = self.root / 'illegal.tua'
        path.write_bytes(rebuild(records))
        with ArchivedRecording(path) as recording:
            with self.assertRaisesRegex(StreamError, '^archive_frame$'):
                recording.locate(0)
            self.assertEqual(recording.locate(8).body(), self.screens[8].body())

    def test_global_damage_is_rejected_at_open(self):
        cases = {
            'magic': b'XUA1' + self.data[4:],
            'version': self.data[:8] + b'\x09' + self.data[9:],
            'frames': self.data[:9] + struct.pack('<H', 4096) + self.data[11:],
            'short': self.data[:20],
            'dims': self.data[:4] + struct.pack('<HH', 0, 80) + self.data[8:],
        }
        for name, blob in cases.items():
            with self.subTest(name=name):
                path = self.root / f'{name}.tua'
                path.write_bytes(blob)
                with self.assertRaises(StreamError):
                    ArchivedRecording(path)

    def test_truncated_and_inconsistent_index(self):
        pages = (FRAMES + 7) // 8
        index = len(self.data) - pages * PAGE_SIZE
        for name, mutate, fixcrc in (
                ('spacing', lambda b: struct.pack_into('<B', b, index + 8, 4), True),
                ('first', lambda b: struct.pack_into('<H', b, index + 5, 9), True),
                ('entry', lambda b: struct.pack_into('<H', b, index + 13, 77), True),
                ('offset', lambda b: struct.pack_into('<I', b, index + 13 + 15, 10 ** 6), True),
                ('crc', lambda b: b.__setitem__(index + 40, b[index + 40] ^ 1), False)):
            with self.subTest(name=name):
                blob = bytearray(self.data)
                mutate(blob)
                if fixcrc:
                    page = bytes(blob[index:index + PAGE_SIZE])
                    blob[index:index + 4] = struct.pack('<I', zlib.crc32(page[4:]))
                path = self.root / f'bad-{name}.tua'
                path.write_bytes(blob)
                with self.assertRaises(StreamError):
                    recording = ArchivedRecording(path)
                    try:
                        recording.locate(0)
                    finally:
                        recording.close()


if __name__ == '__main__':
    unittest.main()
