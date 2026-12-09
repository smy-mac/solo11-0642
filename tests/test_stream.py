import hashlib
import os
from pathlib import Path
import random
import select
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

from oracle import SPACE, WHITE, body, fixture, raw_header, replay
from terminal_update_stream import Decoder, Encoder, StreamError
from terminal_update_stream.files import PipeInput, pump, write_all

GOLDEN = bytes.fromhex(
    '545553310100030046000000008d2f722215337369f4fa58c0c38859dc12a4f851f6700b058e346b3817132809'
    '0b000000020100010301000200c3a9eda1c94945010000007951b7141bc6007f41c24bbfaab0a69f695fa513'
    '587706c0e2046df1ba124085d079aad86a2370efd1d57aecdaa5991cad71d11a7bef87e7d417ca65cb3a4a56')
GOLD_BODY = body([[('é', (1, 0, 1)), SPACE, SPACE]], (0, 1), (1, 0, 1))
GOLD_RAW = raw_header(1, 3) + GOLD_BODY
CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m', 'terminal_update_stream']


def feed(session, data):
    session.feed(data)
    return session.finish()


def crc_repair(wire):
    stop = 49 + int.from_bytes(wire[45:49], 'little')
    wire[stop:stop + 4] = zlib.crc32(wire[8:stop]).to_bytes(4, 'little')
    return wire


class Streams(unittest.TestCase):
    def test_golden_and_every_split(self):
        self.assertEqual(GOLDEN, fixture(1, 3, [(bytes.fromhex('020100010301000200c3a9'), GOLD_BODY)]))
        self.assertEqual(replay(GOLDEN)[0], GOLD_RAW)
        for cls, data in ((Encoder, GOLD_RAW), (Decoder, GOLDEN)):
            for at in range(len(data) + 1):
                outputs = []
                session = cls(outputs.append)
                session.feed(data[:at])
                result = feed(session, data[at:])
                self.assertEqual(result['raw_sha256'], hashlib.sha256(GOLD_RAW).hexdigest())
                if cls is Encoder:
                    self.assertEqual(b''.join(outputs), GOLDEN)
                else:
                    self.assertEqual(outputs[0].cells, (('é', (1, 0, 1)), SPACE, SPACE))
                    self.assertEqual((outputs[0].row, outputs[0].col), (0, 1))

    def test_matrix_scroll_clear_and_empty(self):
        raw = raw_header(4, 3)
        grid = [[SPACE] * 3 for _ in range(4)]
        empty = body(grid, (0, 0), WHITE)
        grid[1] = [('a', WHITE), ('b', WHITE), ('c', WHITE)]
        grid[2][0] = ('d', WHITE)
        first = body(grid, (2, 1), WHITE)
        grid[2], grid[3] = [SPACE] * 3, grid[2][:]
        down = body(grid, (2, 1), WHITE)
        grid[1], grid[2], grid[3] = grid[2][:], grid[3][:], [SPACE] * 3
        grid[2][0] = SPACE
        up = body(grid, (2, 1), WHITE)
        frames = [(b'', empty), (bytes.fromhex('01010000000303000300616263'
                   '0102000000030100010064'), first),
                  (struct.pack('<BHHh', 5, 2, 2, 1), down),
                  (struct.pack('<BHHhBHHHH', 5, 1, 3, -1, 4, 2, 0, 1, 1), up)]
        wire = fixture(4, 3, frames)
        screens = []
        decoder = Decoder(screens.append)
        for octet in wire:
            decoder.feed(bytes([octet]))
        decoder.finish()
        expected = raw + empty + first + down + up
        self.assertEqual(replay(wire)[0], expected)
        self.assertEqual(raw + b''.join(s.body() for s in screens), expected)
        for data in (raw, expected):
            outputs = []
            feed(Encoder(outputs.append), data)
            self.assertEqual(replay(b''.join(outputs))[0], data)

    def test_each_truncation_and_bad_outer_fields(self):
        for at in range(len(GOLDEN)):
            with self.subTest(at=at), self.assertRaisesRegex(StreamError, f'^truncated at {at}$'):
                feed(Decoder(), GOLDEN[:at])
        for at in range(len(GOLD_RAW)):
            if at == 8:
                continue
            with self.subTest(at=at), self.assertRaisesRegex(StreamError, f'^truncated at {at}$'):
                feed(Encoder(), GOLD_RAW[:at])
        for at, code, repair in ((0, 'magic', False), (9, 'sequence', False),
                                 (13, 'previous_screen', True), (13, 'crc', False),
                                 (48, 'payload_limit', False), (60, 'crc', False),
                                 (65, 'tail_count', False), (69, 'tail_screen', False),
                                 (101, 'tail_digest', False)):
            with self.subTest(code=code):
                changed = bytearray(GOLDEN)
                changed[at] ^= 128
                if repair:
                    crc_repair(changed)
                with self.assertRaisesRegex(StreamError, '^' + code):
                    feed(Decoder(), changed)
        with self.assertRaisesRegex(StreamError, f'^trailing at {len(GOLDEN)}$'):
            feed(Decoder(), GOLDEN + b'X')

    def test_malicious_commands_never_deliver(self):
        nested = b'\x01\0\0'
        for _ in range(4):
            nested = b'\x02' + struct.pack('<H', len(nested)) + nested
        for payload, code in [
            (bytes.fromhex('0101000000'), 'coordinate'),
            (struct.pack('<BHHh', 5, 0, 1, -1), 'scroll'),
            (bytes.fromhex('0301000100c3'), 'utf8'),
            (bytes.fromhex('0301000200cc81'), 'scalar'),
            (bytes.fromhex('0302000300e4b8ad'), 'scalar'),
            (bytes.fromhex('06040002010001'), 'command_boundary'),
            (bytes.fromhex('060300010100'), 'extension_length'),
            (b'\x06' + struct.pack('<H', len(nested)) + nested, 'extension_depth'),
            (bytes.fromhex('040000000001000400'), 'rectangle'),
            (b'\x02\x07\x00\x00' * 16385, 'command_limit'),
        ]:
            with self.subTest(code=code):
                screens = []
                wire = fixture(1, 3, [(bytes.fromhex('020100010301000200c3a9'), GOLD_BODY),
                                      (payload, GOLD_BODY)])
                decoder = Decoder(screens.append)
                with self.assertRaisesRegex(StreamError, '^' + code):
                    feed(decoder, wire)
                self.assertEqual(len(screens), 1)
                self.assertIs(decoder.screen, screens[0])
                self.assertEqual(screens[0].body(), GOLD_BODY)

    def test_real_cumulative_write_limit_and_valid_extension(self):
        initial = body([[SPACE] * 64 for _ in range(64)], (0, 0), WHITE)
        clear = struct.pack('<BHHHH', 4, 0, 0, 64, 64)
        wire = fixture(64, 64, [(clear * 16, initial)] * 129)
        session = Decoder()
        with self.assertRaisesRegex(StreamError, '^write_limit'):
            feed(session, wire)
        self.assertEqual(session.frames, 128)
        initial = body([[SPACE] * 3], (0, 0), WHITE)
        self.assertEqual(feed(Decoder(), fixture(1, 3, [(bytes.fromhex('060600020300010000'), initial)]))['frames'], 1)
        with patch('terminal_update_stream.stream.MAX_BYTES', 200):
            with self.assertRaisesRegex(StreamError, '^output_limit'):
                feed(Decoder(), fixture(8, 8, [(b'', body([[SPACE] * 8 for _ in range(8)], (0, 0), WHITE))]))

    def test_callback_failure_reentry_reset_and_isolation(self):
        def fail(_):
            raise OSError('sink')

        decoder = Decoder(fail)
        other = Decoder()
        other.feed(GOLDEN[:10])
        with self.assertRaisesRegex(StreamError, '^receiver'):
            feed(decoder, GOLDEN)
        self.assertEqual(decoder.frames, 0)
        with self.assertRaisesRegex(StreamError, '^receiver'):
            decoder.finish()
        self.assertEqual(feed(other, GOLDEN[10:])['frames'], 1)
        def reenter(_):
            with self.assertRaisesRegex(StreamError, '^reentry'):
                decoder.reset()
        decoder.reset(reenter)
        with self.assertRaisesRegex(StreamError, '^reentry'):
            feed(decoder, GOLDEN)
        self.assertEqual(decoder.frames, 0)
        decoder.reset()
        self.assertIsNone(decoder.screen)
        self.assertEqual(feed(decoder, GOLDEN)['frames'], 1)
        encoder = Encoder(fail)
        with self.assertRaisesRegex(StreamError, '^receiver'):
            feed(encoder, GOLD_RAW)
        encoder.reset()
        self.assertEqual(feed(encoder, GOLD_RAW)['frames'], 1)

    def test_short_reads_and_missing_eof_on_live_pipe(self):
        read, write = os.pipe()
        try:
            os.write(write, GOLDEN[:3])
            source = PipeInput(read, idle_seconds=0.02)
            prefix = source.read(16384)
            self.assertEqual(prefix, GOLDEN[:3])
            decoder = Decoder()
            decoder.feed(prefix)
            os.write(write, GOLDEN[3:])
            with self.assertRaisesRegex(StreamError, f'^input_idle at {len(GOLDEN)}$'):
                pump(source, decoder)
            self.assertEqual(decoder.frames, 1)
            with self.assertRaisesRegex(StreamError, '^input_idle'):
                decoder.finish()
        finally:
            os.close(read)
            os.close(write)

    def test_real_pipe_short_writes_and_zero_progress(self):
        read, write = os.pipe()
        with os.fdopen(read, 'rb', buffering=0) as source, os.fdopen(write, 'wb', buffering=0) as dest:
            counts = []
            def short(data):
                counts.append(len(data))
                return dest.write(data[:3])
            write_all(short, GOLDEN)
            self.assertGreater(len(counts), 2)
            dest.close()
            self.assertEqual(source.read(4096), GOLDEN)
        with self.assertRaisesRegex(StreamError, '^write_progress'):
            write_all(lambda _: 0, b'a')


class Files(unittest.TestCase):
    def run_cli(self, *args, **kwargs):
        return subprocess.run(CLI + list(map(str, args)), capture_output=True, timeout=10, **kwargs)

    def test_actual_file_kill_contention_and_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw, wire, restored = (root / name for name in ('raw', 'wire', 'restored'))
            raw.write_bytes(GOLD_RAW)
            for mode, source, target, expected in (('encode', raw, wire, GOLDEN),
                                                    ('decode', wire, restored, GOLD_RAW)):
                target.write_bytes(b'previous published data')
                nread, nwrite = os.pipe()
                rread, rwrite = os.pipe()
                try:
                    env = dict(os.environ, TUS_TEST_BARRIER=f'{nwrite},{rread}')
                    cmd = CLI + [mode, str(source), '-o', str(target)]
                    with subprocess.Popen(cmd, pass_fds=(nwrite, rread), env=env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                        try:
                            self.assertTrue(select.select([nread], [], [], 8)[0])
                            self.assertEqual(os.read(nread, 1), b'R')
                            busy = self.run_cli(mode, source, '-o', target)
                            self.assertEqual(busy.returncode, 1)
                            self.assertIn(b'target_busy', busy.stderr)
                            os.kill(proc.pid, signal.SIGKILL)
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                            out, err = proc.communicate(timeout=5)
                        print(f'kill command={cmd!r} pid={proc.pid} status={proc.returncode} '
                              f'stdout={out!r} stderr={err!r} contention={busy.stderr!r}', flush=True)
                        self.assertEqual(proc.returncode, -signal.SIGKILL)
                    self.assertEqual(target.read_bytes(), b'previous published data')
                finally:
                    for fd in (nread, nwrite, rread, rwrite):
                        os.close(fd)
                result = self.run_cli(mode, source, '-o', target)
                print(f'recovery mode={mode} status={result.returncode} '
                      f'stdout={result.stdout!r} stderr={result.stderr!r}', flush=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_bytes(), expected)
                if mode == 'encode':
                    self.assertEqual(replay(target.read_bytes())[0], GOLD_RAW)
                self.assertEqual(list(root.glob('.tus-*/pending')), [])

    def test_real_pipe_input_and_atomic_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'target'
            with subprocess.Popen(CLI + ['encode', '-', '-o', str(target)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0) as proc:
                try:
                    rng = random.Random(37)
                    at = 0
                    while at < len(GOLD_RAW):
                        size = rng.randint(1, 3)
                        write_all(proc.stdin.write, GOLD_RAW[at:at + size])
                        at += size
                    proc.stdin.close()
                    proc.stdin = None
                    _, stderr = proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(target.read_bytes(), GOLDEN)
            bad = self.run_cli('decode', '-', '-o', target, input=GOLDEN + b'garbage')
            self.assertEqual(bad.returncode, 1)
            self.assertIn(b'trailing', bad.stderr)
            self.assertEqual(target.read_bytes(), GOLDEN)
            absent = Path(folder) / 'absent'
            self.assertEqual(self.run_cli('decode', '-', '-o', absent, input=GOLDEN[:-1]).returncode, 1)
            self.assertFalse(absent.exists())
            link = Path(folder) / 'symlink'
            link.symlink_to(target)
            self.assertIn(b'target_type', self.run_cli('decode', target, '-o', link).stderr)
            hard = Path(folder) / 'hardlink'
            hard.hardlink_to(target)
            self.assertIn(b'target_is_input', self.run_cli('decode', target, '-o', hard).stderr)
            self.assertEqual(self.run_cli('verify', '-', input=GOLDEN).returncode, 0)
