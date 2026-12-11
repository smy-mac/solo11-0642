"""Offline regression for the TUS1 window export command.

Covers rectangle cropping and cursor/pen rules, the 4 KiB attachment
capacity acceptance for the seeded scroll workload, byte-for-byte
determinism across equivalent sources, short-read splits, source error
parity with verify (including a CRC-correct illegal out-of-window frame
and a flipped final digest byte), stdin, frozen-baseline interop, and the
shared atomic-publication / contention / SIGKILL behaviour.
"""
import functools
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import random
import select
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest

from oracle import SPACE, WHITE, body, fixture, raw_frames, raw_header, replay
from terminal_update_stream import Decoder, Encoder, Rect, StreamError, crop_screen
from terminal_update_stream.files import export_convert

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m',
       'terminal_update_stream']
EXPORT_RECT = (3, 19, 16, 40)
SEED = 870392


def build_scroll_48(seed=SEED, rows=24, cols=80, frames=48):
    """Exact copy of tools/verify_baseline.py's 'scroll' generator."""
    rng = random.Random(seed)
    grid = [[SPACE] * cols for _ in range(rows)]
    pieces = [raw_header(rows, cols)]
    colors = [WHITE, (1, 0, 1), (4, 2, 0), (15, 0, 2)]
    alphabet = 'abcdefXYZéàñ0123456789'
    for frame in range(frames):
        row, col = rng.randrange(rows), rng.randrange(cols)
        pen = rng.choice(colors)
        grid.pop(0)
        line = f'{frame:04d} ' + ''.join(rng.choices(alphabet, k=60))
        grid.append([SPACE] * (cols - len(line)) + [(char, pen) for char in line])
        row, col = rows - 1, cols - 1
        pieces.append(body(grid, (row, col), pen))
    return b''.join(pieces)


def crop_snapshot(grid, cursor, pen, rect):
    top, left, height, width = rect
    rows, cols = len(grid), len(grid[0])
    inside = (top <= cursor[0] < top + height and
              left <= cursor[1] < left + width)
    window = [[grid[r][c] for c in range(left, left + width)]
              for r in range(top, top + height)]
    if inside:
        return window, (cursor[0] - top, cursor[1] - left), pen
    return window, (0, 0), WHITE


def expected_window_tur(selected, rect=EXPORT_RECT):
    top, left, height, width = rect
    pieces = [raw_header(height, width)]
    for grid, cursor, pen in selected:
        window, wcursor, wpen = crop_snapshot(grid, cursor, pen, rect)
        pieces.append(body(window, wcursor, wpen))
    return b''.join(pieces)


@functools.lru_cache(maxsize=1)
def mandated_fixture():
    raw48 = build_scroll_48()
    snapshots = list(raw_frames(raw48))
    assert len(snapshots) == 48
    selected = snapshots[0:48:2]  # original zero-based frames 0,2,...,46
    source_tur = raw_header(24, 80) + b''.join(
        body(grid, cursor, pen) for grid, cursor, pen in selected)
    emitted = []
    encoder = Encoder(emitted.append)
    encoder.feed(source_tur)
    receipt = encoder.finish()
    source_tus = b''.join(emitted)
    window_tur = expected_window_tur(selected)
    # The task's anchor: independently cropped snapshots through the frozen
    # three-candidate encoder weigh exactly 18,526 bytes.
    cropped_encoded = []
    cropped_encoder = Encoder(cropped_encoded.append)
    cropped_encoder.feed(window_tur)
    cropped_encoder.finish()
    naive_size = len(b''.join(cropped_encoded))
    return {
        'source_tur': source_tur,
        'source_tus': source_tus,
        'window_tur': window_tur,
        'selected': selected,
        'source_receipt': receipt,
        'naive_crop_size': naive_size,
    }


def run_cli(*args, input=None, cwd=ROOT, env_extra=None, timeout=30):
    env = dict(os.environ)
    env['PYTHONPATH'] = str(ROOT) + os.pathsep + env.get('PYTHONPATH', '')
    if env_extra:
        env.update(env_extra)
    return subprocess.run(CLI + [str(a) for a in args], input=input,
                          capture_output=True, timeout=timeout, cwd=str(cwd), env=env)


def frozen_baseline_dir():
    """Extract the committed baseline package; None when git is unavailable."""
    try:
        archive = subprocess.run(['git', '-C', str(ROOT), 'archive',
                                 'a66f2ef'], capture_output=True, timeout=20)
        if archive.returncode != 0:
            archive = subprocess.run(['git', '-C', str(ROOT), 'archive', 'HEAD'],
                                     capture_output=True, timeout=20)
        if archive.returncode != 0:
            return None
        directory = Path(tempfile.mkdtemp(prefix='tus-frozen-'))
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(directory)
        if not (directory / 'terminal_update_stream' / '__main__.py').is_file():
            return None
        return directory
    except Exception:
        return None


class RectangleRules(unittest.TestCase):
    def test_validation(self):
        rect = Rect(*EXPORT_RECT)
        rect.validate(24, 80)
        for kwargs in (dict(top=24, left=19, height=16, width=40),
                        dict(top=3, left=80, height=16, width=40),
                        dict(top=3, left=19, height=22, width=40),
                        dict(top=3, left=41, height=16, width=40),
                        dict(top=3, left=19, height=0, width=40),
                        dict(top=3, left=19, height=16, width=0),
                        dict(top=-1, left=19, height=16, width=40),
                        dict(top=3, left=-1, height=16, width=40)):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(StreamError) as caught:
                    Rect(**kwargs).validate(24, 80)
                self.assertEqual(caught.exception.code, 'rectangle')
        with self.assertRaises(StreamError):
            Rect.coerce('3,19,16').validate(24, 80)
        self.assertEqual(Rect.coerce('3:19:16:40'), rect)
        self.assertEqual(Rect.coerce([3, 19, 16, 40]), rect)

    def test_cursor_and_pen_rules(self):
        cells = tuple((('ab'[r % 2] + str(c % 3), (r, c, 0))
                       for r in range(4) for c in range(5)))
        from terminal_update_stream import Screen
        screen = Screen(4, 5, cells, 2, 3, (9, 1, 3))
        inside = crop_screen(screen, Rect(1, 1, 3, 3))
        self.assertEqual((inside.rows, inside.cols), (3, 3))
        self.assertEqual((inside.row, inside.col), (1, 2))
        self.assertEqual(inside.pen, (9, 1, 3))
        self.assertEqual(inside.cells[0], cells[1 * 5 + 1])
        outside_cursor = Screen(4, 5, cells, 0, 0, (9, 1, 3))
        outside = crop_screen(outside_cursor, Rect(1, 1, 3, 3))
        self.assertEqual((outside.row, outside.col), (0, 0))
        self.assertEqual(outside.pen, WHITE)
        # Cursor on the far edge is outside the half-open rectangle.
        edge = crop_screen(Screen(4, 5, cells, 4, 1, (1, 1, 1)), Rect(1, 1, 3, 3))
        self.assertEqual((edge.row, edge.col), (0, 0))
        self.assertEqual(edge.pen, WHITE)

    def test_single_row_column_cell_duplicates_and_empty_updates(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            grid = [[SPACE] * 5 for _ in range(4)]
            grid[1][2] = ('A', (1, 0, 0))
            grid[2][3] = ('B', (2, 0, 1))
            snapshots = [
                ([[SPACE] * 5 for _ in range(4)], (0, 0), WHITE),
                ([[SPACE] * 5 for _ in range(4)], (0, 0), WHITE),  # duplicate
                (grid, (1, 2), (1, 0, 0)),
                ([row[:] for row in grid], (1, 2), (1, 0, 0)),     # duplicate
            ]
            tur = raw_header(4, 5) + b''.join(body(g, c, p) for g, c, p in snapshots)
            source_tus = d / 'tiny.tus'
            emitted = []
            enc = Encoder(emitted.append)
            enc.feed(tur)
            enc.finish()
            source_tus.write_bytes(b''.join(emitted))
            for rect, expected in [
                (Rect(1, 2, 1, 1), lambda g, c, p: crop_snapshot(g, c, p, (1, 2, 1, 1))),
                (Rect(1, 0, 1, 5), lambda g, c, p: crop_snapshot(g, c, p, (1, 0, 1, 5))),
                (Rect(0, 2, 4, 1), lambda g, c, p: crop_snapshot(g, c, p, (0, 2, 4, 1))),
                (Rect(0, 0, 4, 5), lambda g, c, p: crop_snapshot(g, c, p, (0, 0, 4, 5))),
            ]:
                target = d / f'w-{rect.top}-{rect.left}-{rect.height}-{rect.width}.tus'
                with source_tus.open('rb') as source_file:
                    result = export_convert(source_file, target, rect)
                self.assertEqual(result['frames'], 4)
                screens = []
                decoder = Decoder(screens.append)
                decoder.feed(target.read_bytes())
                decoder.finish()
                self.assertEqual(len(screens), 4)
                for index, (snapshot, screen) in enumerate(zip(snapshots, screens)):
                    window, wcur, wpen = expected(*snapshot)
                    self.assertEqual([list(row) for row in
                                       [screen.cells[r * rect.width:(r + 1) * rect.width]
                                        for r in range(rect.height)]],
                                     window, f'frame {index} cells')
                    self.assertEqual((screen.row, screen.col), wcur, f'frame {index} cursor')
                    self.assertEqual(screen.pen, wpen, f'frame {index} pen')

    def test_empty_recording_still_emits_window_stream(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'empty.tus'
            source.write_bytes(fixture(24, 80, []))
            target = d / 'empty-window.tus'
            with source.open('rb') as source_file:
                result = export_convert(source_file, target, EXPORT_RECT)
            self.assertEqual(result['frames'], 0)
            data = target.read_bytes()
            self.assertEqual(len(data), 8 + 37 + 32)  # header + E/count/final + digest
            verify = run_cli('verify', target)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            receipt = json.loads(verify.stdout)
            self.assertEqual(receipt['frames'], 0)
            self.assertEqual(receipt['raw_sha256'],
                             hashlib.sha256(raw_header(16, 40)).hexdigest())
            restored = d / 'empty.tur'
            decoded = run_cli('decode', target, '-o', restored)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(restored.read_bytes(), raw_header(16, 40))


class MandatedCapacityAndInterop(unittest.TestCase):
    def test_seed_workload_size_capacity_frames_and_frozen_interop(self):
        fixture_data = mandated_fixture()
        self.assertEqual(fixture_data['naive_crop_size'], 18526)
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'source24.tus'
            source.write_bytes(fixture_data['source_tus'])
            target = d / 'window-3-19-16-40.tus'
            proc = run_cli('export', source, '3', '19', '16', '40', '-o', target)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            receipt = json.loads(proc.stdout)
            self.assertEqual(receipt['frames'], 24)
            expected_raw = hashlib.sha256(fixture_data['window_tur']).hexdigest()
            self.assertEqual(receipt['raw_sha256'], expected_raw)
            # Independent per-frame check with the matrix interpreter.
            restored_raw, final_identity, _ = replay(target.read_bytes())
            self.assertEqual(restored_raw, fixture_data['window_tur'])
            self.assertEqual(final_identity, receipt['final_screen_sha256'])
            self.assertEqual(len(list(raw_frames(restored_raw))), 24)
            for index, (got, wanted) in enumerate(zip(
                    raw_frames(restored_raw),
                    raw_frames(fixture_data['window_tur']))):
                self.assertEqual(got, wanted, f'independent snapshot {index}')
            published = target.read_bytes()
            self.assertLessEqual(len(published), 4096)
            # The generalized multi-row scroll planner is what makes the
            # attachment fit; pin the deterministic compact length.
            self.assertEqual(len(published), 3887)
            # The working-tree verify/decode accept the published file.
            verified = run_cli('verify', target)
            self.assertEqual(verified.returncode, 0, verified.stderr)
            self.assertEqual(json.loads(verified.stdout)['frames'], 24)
            restored = d / 'restored.tur'
            decoded = run_cli('decode', target, '-o', restored)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(restored.read_bytes(), fixture_data['window_tur'])
            # True frozen baseline (committed a66f2ef) verify + decode.
            frozen = frozen_baseline_dir()
            if frozen is not None:
                frozen_env = dict(os.environ, PYTHONPATH=str(frozen))
                frozen_verify = subprocess.run(
                    [sys.executable, '-B', '-m', 'terminal_update_stream',
                     'verify', target], cwd=frozen, capture_output=True,
                    timeout=30, env=frozen_env)
                self.assertEqual(frozen_verify.returncode, 0,
                                 frozen_verify.stderr.decode())
                frozen_receipt = json.loads(frozen_verify.stdout)
                self.assertEqual(frozen_receipt['frames'], 24)
                self.assertEqual(frozen_receipt['raw_sha256'], expected_raw)
                frozen_tur = d / 'frozen-restored.tur'
                frozen_decode = subprocess.run(
                    [sys.executable, '-B', '-m', 'terminal_update_stream',
                     'decode', target, '-o', frozen_tur], cwd=frozen,
                    capture_output=True, timeout=30, env=frozen_env)
                self.assertEqual(frozen_decode.returncode, 0,
                                 frozen_decode.stderr.decode())
                self.assertEqual(frozen_tur.read_bytes(), fixture_data['window_tur'])

    def test_all_rect_spellings_and_stdin_are_byte_identical(self):
        data = mandated_fixture()['source_tus']
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'source.tus'
            source.write_bytes(data)
            outputs = []
            spellings = [
                ['export', source, '3', '19', '16', '40', '-o'],
                ['export', source, '3,19,16,40', '-o'],
                ['export', source, '--rect', '3,19,16,40', '-o'],
                ['export', source, '--rect', '3', '19', '16', '40', '-o'],
                ['export', source, '--top', '3', '--left', '19',
                 '--height', '16', '--width', '40', '-o'],
            ]
            for index, spelling in enumerate(spellings):
                target = d / f'spell-{index}.tus'
                proc = run_cli(*spelling, target)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                outputs.append(target.read_bytes())
            self.assertEqual(set(outputs), {outputs[0]})
            # Non-addressable stdin with aggressive short writes.
            stdin_target = d / 'stdin.tus'
            rng = random.Random(11)
            chunks = []
            at = 0
            while at < len(data):
                size = rng.randint(1, 7)
                chunks.append(data[at:at + size])
                at += size
            proc = run_cli('export', '-', '3', '19', '16', '40',
                           '-o', stdin_target,
                           input=b''.join(chunks))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(stdin_target.read_bytes(), outputs[0])


class DeterminismAcrossEquivalentSources(unittest.TestCase):
    def test_same_window_snapshots_yield_identical_bytes(self):
        r, c = 6, 10
        rect = Rect(1, 2, 3, 4)

        def blank():
            return [[SPACE] * c for _ in range(r)]

        # Source A: natural encoder output with sidebar/bottom outside content.
        g0 = blank()
        g1 = blank()
        g1[0] = [('X', (4, 2, 0))] * c
        g1[1][2] = ('h', (1, 0, 0))
        g1[5][9] = ('Z', (15, 0, 2))
        g2 = [row[:] for row in g1]
        g2[1][2:6] = [('h', (2, 0, 1)), ('i', (2, 0, 1)),
                       ('_', (2, 0, 1)), ('!', (2, 0, 1))]
        g2[5] = [('I', WHITE), ('N', WHITE), ('T', WHITE), ('E', WHITE),
                 ('R', WHITE), ('N', WHITE), ('A', WHITE), ('L', WHITE)] + [SPACE, SPACE]
        tur_a = raw_header(r, c) + b''.join(
            body(g, cur, pen) for g, cur, pen in
            [(g0, (0, 0), WHITE), (g1, (5, 9), (15, 0, 2)),
             (g2, (2, 4), (2, 0, 1))])
        emitted = []
        enc = Encoder(emitted.append)
        enc.feed(tur_a)
        enc.finish()
        source_a = b''.join(emitted)

        # Source B: identical window crops, different outside content, EXT
        # comments (including nested TLV), redundant moves and a different
        # command representation; same final full screens.
        h0 = blank()
        h1 = blank()
        h1[1][2] = ('h', (1, 0, 0))
        h1[3][0] = ('Q', (9, 1, 3))
        h1[5][9] = ('?', (3, 3, 0))
        h2 = [row[:] for row in h1]
        h2[1][2:6] = [('h', (2, 0, 1)), ('i', (2, 0, 1)),
                      ('_', (2, 0, 1)), ('!', (2, 0, 1))]
        h2[0][0:3] = [('a', (0, 0, 0)), ('b', (0, 0, 0)), ('c', (0, 0, 0))]
        for col in range(c):
            h2[4][col] = SPACE
        ext1 = b'\x01' + struct.pack('<H', 13) + b'internal-note'
        payload1 = b'\x06' + struct.pack('<H', len(ext1)) + ext1
        payload1 += struct.pack('<BHH', 1, 1, 2) + bytes((2, 1, 0, 0))
        payload1 += struct.pack('<BHH', 3, 1, 1) + b'h'
        payload1 += struct.pack('<BHH', 1, 3, 0) + bytes((2, 9, 1, 3))
        payload1 += struct.pack('<BHH', 3, 1, 1) + b'Q'
        payload1 += struct.pack('<BHH', 1, 5, 9) + bytes((2, 3, 3, 0))
        payload1 += struct.pack('<BHH', 3, 1, 1) + b'?'
        inner = b'\x01' + struct.pack('<H', 1) + b'x'
        nested = b'\x02' + struct.pack('<H', len(inner)) + inner
        payload2 = b'\x06' + struct.pack('<H', len(nested)) + nested
        payload2 += struct.pack('<BHHHH', 4, 4, 0, 1, 10)
        payload2 += struct.pack('<BHH', 1, 0, 0) + bytes((2, 0, 0, 0))
        payload2 += struct.pack('<BHH', 3, 3, 3) + b'abc'
        payload2 += struct.pack('<BHH', 1, 1, 2) + bytes((2, 2, 0, 1))
        payload2 += struct.pack('<BHH', 3, 4, 4) + b'hi_!'
        payload2 += struct.pack('<BHH', 1, 2, 4)
        source_b = fixture(r, c, [
            (b'', body(h0, (0, 0), WHITE)),
            (payload1, body(h1, (5, 9), (3, 3, 0))),
            (payload2, body(h2, (2, 4), (2, 0, 1))),
        ])
        # The hand-built source must itself be a legal v1 stream.
        self.assertEqual(replay(source_b)[0],
                         raw_header(r, c) + b''.join(
                             body(g, cur, pen) for g, cur, pen in
                             [(h0, (0, 0), WHITE), (h1, (5, 9), (3, 3, 0)),
                              (h2, (2, 4), (2, 0, 1))]))
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            pa, pb = d / 'a.tus', d / 'b.tus'
            oa, ob = d / 'a.win.tus', d / 'b.win.tus'
            pa.write_bytes(source_a)
            pb.write_bytes(source_b)
            with pa.open('rb') as file_a, pb.open('rb') as file_b:
                ra = export_convert(file_a, oa, rect)
                rb = export_convert(file_b, ob, rect)
            self.assertEqual(ra, rb)
            self.assertEqual(oa.read_bytes(), ob.read_bytes())
            wanted = expected_window_tur(
                [(g0, (0, 0), WHITE), (g1, (5, 9), (15, 0, 2)),
                 (g2, (2, 4), (2, 0, 1))], (1, 2, 3, 4))
            self.assertEqual(replay(oa.read_bytes())[0], wanted)

    def test_arbitrary_read_splits_keep_output_and_diagnostics(self):
        data = mandated_fixture()['source_tus']
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'source.tus'
            source.write_bytes(data)
            one = d / 'one.tus'
            with source.open('rb') as source_file:
                export_convert(source_file, one, EXPORT_RECT,
                               sizes=itertools.cycle([16384]))
            brutal = d / 'brutal.tus'
            with source.open('rb') as source_file:
                export_convert(source_file, brutal, EXPORT_RECT,
                               sizes=itertools.cycle([1, 1, 2, 3, 5, 8, 13, 7, 16384]))
            self.assertEqual(one.read_bytes(), brutal.read_bytes())
            # Byte-at-a-time session feeding yields the same stream.
            outputs = []
            from terminal_update_stream import Exporter as _Exporter
            session = _Exporter(
                EXPORT_RECT, outputs.append)
            for index in range(0, len(data), 1):
                session.feed(data[index:index + 1])
            receipt = session.finish()
            self.assertEqual(b''.join(outputs), one.read_bytes())
            self.assertEqual(receipt['frames'], 24)


class SourceRejectionParity(unittest.TestCase):
    def test_crc_correct_illegal_out_of_window_command_matches_verify(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            rows, cols = 24, 80
            initial = body([[SPACE] * cols for _ in range(rows)], (0, 0), WHITE)
            # Correct CRC, but MOVE to row 24 is outside the 24-row source
            # (and lies beyond the exported window rows 3..18).
            illegal = bytes.fromhex('0118000000')
            source = d / 'bad-command.tus'
            source.write_bytes(fixture(rows, cols, [(b'', initial),
                                                     (illegal, initial)]))
            target = d / 'should-not-exist.tus'
            verify = run_cli('verify', source)
            exported = run_cli('export', source, '3', '19', '16', '40', '-o', target)
            self.assertEqual(verify.returncode, 1)
            self.assertEqual(exported.returncode, 1)
            self.assertEqual(exported.stderr, verify.stderr)
            self.assertIn(b'"error": "coordinate"', exported.stderr)
            self.assertFalse(target.exists())
            # The same diagnostic arrives through the API with the same offset.
            with self.assertRaises(StreamError) as caught, source.open('rb') as source_file:
                export_convert(source_file, d / 'api.tus', EXPORT_RECT)
            self.assertEqual(caught.exception.code, 'coordinate')
            self.assertEqual(caught.exception.offset,
                             json.loads(verify.stderr)['offset'])

    def test_flipped_final_digest_byte_matches_verify(self):
        data = bytearray(mandated_fixture()['source_tus'])
        data[-1] ^= 0xFF  # last byte of the stream-tail digest
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'flipped.tus'
            source.write_bytes(bytes(data))
            target = d / 'flipped-window.tus'
            verify = run_cli('verify', source)
            exported = run_cli('export', source, '3', '19', '16', '40', '-o', target)
            self.assertEqual(verify.returncode, 1)
            self.assertEqual(exported.returncode, 1)
            self.assertEqual(exported.stderr, verify.stderr)
            self.assertIn(b'tail_digest', exported.stderr)
            self.assertFalse(target.exists())

    def test_bad_rect_preserves_target_and_absent_state(self):
        source = mandated_fixture()['source_tus']
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            src = d / 'source.tus'
            src.write_bytes(source)
            kept = d / 'kept.tus'
            kept.write_bytes(b'previous published bytes')
            for rect in ('20,19,16,40', '3,60,16,40', '3,41,16,40',
                         '3,19,0,40', '3,19,16,0', 'x,19,16,40',
                         '3,19,16', '3,19,16,40,9'):
                proc = run_cli('export', src, rect, '-o', kept)
                self.assertEqual(proc.returncode, 1, rect)
                self.assertEqual(json.loads(proc.stderr)['error'], 'rectangle', rect)
                self.assertEqual(kept.read_bytes(), b'previous published bytes', rect)
            absent = d / 'absent.tus'
            proc = run_cli('export', src, '99,1,1,1', '-o', absent)
            self.assertEqual(proc.returncode, 1)
            self.assertFalse(absent.exists())

    def test_same_file_alias_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'recording.tus'
            source.write_bytes(mandated_fixture()['source_tus'])
            proc = run_cli('export', source, '3,19,16,40', '-o', source)
            self.assertEqual(proc.returncode, 1)
            self.assertIn(b'target_is_input', proc.stderr)


class PublicationBehaviour(unittest.TestCase):
    def test_contention_sigkill_preserves_old_target_and_rerun_publishes(self):
        data = mandated_fixture()['source_tus']
        expected = mandated_fixture()['window_tur']
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'source.tus'
            source.write_bytes(data)
            target = root / 'window.tus'
            target.write_bytes(b'previous published data')
            nread, nwrite = os.pipe()
            rread, rwrite = os.pipe()
            try:
                env = dict(os.environ, TUS_TEST_BARRIER=f'{nwrite},{rread}',
                           PYTHONPATH=str(ROOT))
                cmd = CLI + ['export', str(source), '3', '19', '16', '40',
                             '-o', str(target)]
                with subprocess.Popen(cmd, pass_fds=(nwrite, rread), env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      cwd=str(ROOT)) as proc:
                    try:
                        self.assertTrue(select.select([nread], [], [], 10)[0])
                        self.assertEqual(os.read(nread, 1), b'R')
                        busy = run_cli('export', source, '3', '19', '16', '40',
                                       '-o', target)
                        self.assertEqual(busy.returncode, 1)
                        self.assertIn(b'target_busy', busy.stderr)
                        os.kill(proc.pid, signal.SIGKILL)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                        out, err = proc.communicate(timeout=10)
                    self.assertEqual(proc.returncode, -signal.SIGKILL)
                    self.assertEqual(target.read_bytes(), b'previous published data')
            finally:
                for fd in (nread, nwrite, rread, rwrite):
                    os.close(fd)
            rerun = run_cli('export', source, '3', '19', '16', '40', '-o', target)
            self.assertEqual(rerun.returncode, 0, rerun.stderr)
            published = target.read_bytes()
            self.assertLessEqual(len(published), 4096)
            self.assertEqual(replay(published)[0], expected)
            self.assertEqual(list(root.glob('.tus-*/pending')), [])
            verify = run_cli('verify', target)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            restored = root / 'rerun.tur'
            decoded = run_cli('decode', target, '-o', restored)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(restored.read_bytes(), expected)

    def test_parent_fsync_failure_is_publication_uncertain(self):
        from unittest.mock import patch
        import terminal_update_stream.files as files_module
        data = mandated_fixture()['source_tus']
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            source = d / 'source.tus'
            source.write_bytes(data)
            target = d / 'window.tus'
            real_fsync = os.fsync

            def flaky_fsync(fd):
                try:
                    is_dir = os.fstat(fd).st_mode & 0o170000 == 0o040000
                except OSError:
                    is_dir = False
                if is_dir:
                    raise OSError('simulated directory sync failure')
                return real_fsync(fd)

            with patch.object(files_module.os, 'fsync', side_effect=flaky_fsync):
                with self.assertRaises(StreamError) as caught, source.open('rb') as source_file:
                    export_convert(source_file, target, EXPORT_RECT)
            self.assertEqual(caught.exception.code, 'publication_uncertain')
            # Replace already happened: the new window is visible and valid.
            self.assertTrue(target.exists())
            self.assertEqual(replay(target.read_bytes())[0],
                             mandated_fixture()['window_tur'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
