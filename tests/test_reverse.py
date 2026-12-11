"""Tests for the offline `reverse` publication command."""
import hashlib
import itertools
import json
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from oracle import SPACE, WHITE, body, fixture, raw_header, replay
from terminal_update_stream import Decoder, StreamError, convert_reverse
from terminal_update_stream.files import convert
from terminal_update_stream.reverse import verify_reverse_sequence

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or os.readlink('/proc/self/exe')
CLI = [PYTHON, '-B', '-m', 'terminal_update_stream']
CLI_ENV = dict(os.environ, PYTHONPATH=str(ROOT))

GOLDEN = bytes.fromhex(
    '545553310100030046000000008d2f722215337369f4fa58c0c38859dc12a4f851f6700b058e346b3817132809'
    '0b000000020100010301000200c3a9eda1c94945010000007951b7141bc6007f41c24bbfaab0a69f695fa513'
    '587706c0e2046df1ba124085d079aad86a2370efd1d57aecdaa5991cad71d11a7bef87e7d417ca65cb3a4a56')
GOLD_BODY = body([[('é', (1, 0, 1)), SPACE, SPACE]], (0, 1), (1, 0, 1))
GOLD_RAW = raw_header(1, 3) + GOLD_BODY


def run_cli(*args, input=None, env=None, cwd=None, timeout=20):
    return subprocess.run(CLI + list(map(str, args)), input=input, capture_output=True,
                          timeout=timeout, env=env or CLI_ENV, cwd=cwd or str(ROOT))


def split_bodies(raw):
    """Independent TUR1 snapshot-body splitter: returns (header, bodies)."""
    assert raw[:4] == b'TUR1'
    rows, cols = struct.unpack_from('<HH', raw, 4)
    at = 8
    bodies = []
    while at < len(raw):
        start = at
        at += 7
        for _ in range(rows * cols):
            n = raw[at]
            assert n in (1, 2)
            at += 1 + n + 3
        bodies.append(raw[start:at])
    return raw[:8], bodies


def reversed_tur_of_wire(wire):
    canonical, _identity, _counts = replay(wire)
    header, bodies = split_bodies(canonical)
    return header + b''.join(reversed(bodies)), canonical


def decode_tus(path):
    screens = []
    with open(path, 'rb', buffering=0) as source:
        decoder = Decoder(screens.append)
        while True:
            block = source.read(16384)
            if not block:
                decoder.finish()
                break
            decoder.feed(block)
    return screens, decoder


class ReverseCorrectness(unittest.TestCase):
    def test_golden_single_frame_reproduces_golden_wire(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'golden.tus'
            target = root / 'reverse.tus'
            source.write_bytes(GOLDEN)
            with open(source, 'rb', buffering=0) as src:
                receipt = convert_reverse(src, target)
            self.assertEqual(receipt['frames'], 1)
            self.assertEqual(target.read_bytes(), GOLDEN)
            restored = root / 'restored.tur'
            with open(target, 'rb', buffering=0) as wire:
                convert(wire, restored, 'decode')
            self.assertEqual(restored.read_bytes(), GOLD_RAW)
            self.assertEqual(receipt['source_read_bytes'], len(GOLDEN))
            self.assertLessEqual(receipt['source_max_read_bytes'], 16384)

    def test_rich_stream_reverse_and_double_reverse(self):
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
        tlv = b'\x01' + struct.pack('<H', 5) + b'hello'
        ext = b'\x06' + struct.pack('<H', len(tlv)) + tlv
        frames = [(b'', empty),
                  (bytes.fromhex('01010000000303000300616263'
                                 '0102000000030100010064'), first),
                  (struct.pack('<BHHh', 5, 2, 2, 1), down),
                  (struct.pack('<BHHhBHHHH', 5, 1, 3, -1, 4, 2, 0, 1, 1), up),
                  (ext, up),
                  (b'', up)]  # duplicate final picture via empty command area
        wire = fixture(4, 3, frames)
        expected_rev, canonical = reversed_tur_of_wire(wire)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'rich.tus'
            rev = root / 'rich.rev.tus'
            dbl = root / 'rich.dbl.tus'
            source.write_bytes(wire)
            with open(source, 'rb', buffering=0) as src:
                receipt = convert_reverse(src, rev,
                                          sizes=itertools.cycle([1, 2, 3, 7, 16384]))
            self.assertEqual(receipt['frames'], len(frames))
            self.assertEqual(receipt['source_read_bytes'], len(wire))
            self.assertLessEqual(receipt['source_max_read_bytes'], 16384)
            # Published reverse decodes to the independently built reversed TUR1.
            rev_tur = root / 'rich.rev.tur'
            with open(rev, 'rb', buffering=0) as src:
                convert(src, rev_tur, 'decode')
            self.assertEqual(rev_tur.read_bytes(), expected_rev)
            screens, _ = decode_tus(rev)
            self.assertEqual(len(screens), len(frames))
            # Double reverse restores the source canonical TUR1 byte for byte.
            with open(rev, 'rb', buffering=0) as src:
                receipt2 = convert_reverse(src, dbl)
            self.assertEqual(receipt2['frames'], len(frames))
            dbl_tur = root / 'rich.dbl.tur'
            with open(dbl, 'rb', buffering=0) as src:
                convert(src, dbl_tur, 'decode')
            self.assertEqual(dbl_tur.read_bytes(), canonical)
            self.assertEqual(canonical, raw + empty + first + down + up + up + up)

    def test_empty_recording_keeps_dimensions_and_no_frames(self):
        wire = fixture(5, 7, [])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'empty.tus'
            target = root / 'empty.rev.tus'
            source.write_bytes(wire)
            with open(source, 'rb', buffering=0) as src:
                receipt = convert_reverse(src, target)
            self.assertEqual(receipt['frames'], 0)
            result = run_cli('verify', target)
            self.assertEqual(result.returncode, 0, result.stderr)
            tur = root / 'empty.rev.tur'
            ok = run_cli('decode', target, '-o', tur)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(tur.read_bytes(), raw_header(5, 7))

    def test_duplicate_frames_each_occupies_a_frame(self):
        wire = fixture(1, 3, [(bytes.fromhex('020100010301000200c3a9'), GOLD_BODY),
                             (b'', GOLD_BODY), (b'', GOLD_BODY)])
        expected_rev, canonical = reversed_tur_of_wire(wire)
        self.assertEqual(len(split_bodies(canonical)[1]), 3)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'dup.tus'
            target = root / 'dup.rev.tus'
            source.write_bytes(wire)
            with open(source, 'rb', buffering=0) as src:
                receipt = convert_reverse(src, target)
            self.assertEqual(receipt['frames'], 3)
            screens, decoder = decode_tus(target)
            self.assertEqual([s.body() for s in screens], [GOLD_BODY] * 3)
            tur = root / 'dup.rev.tur'
            with open(target, 'rb', buffering=0) as src:
                convert(src, tur, 'decode')
            self.assertEqual(tur.read_bytes(), expected_rev)
            self.assertEqual(tur.read_bytes(), raw_header(1, 3) + GOLD_BODY * 3)

    def test_alias_rewind_and_stdin_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'golden.tus'
            target = root / 'alias.tus'
            source.write_bytes(GOLDEN)
            result = run_cli('rewind', source, '-o', target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(target.read_bytes(), GOLDEN)
            stdin_result = run_cli('reverse', '-', '-o', root / 'stdin.tus', input=b'')
            self.assertEqual(stdin_result.returncode, 1)
            self.assertIn(b'input_type', stdin_result.stderr)
            self.assertFalse((root / 'stdin.tus').exists())


class RejectionParity(unittest.TestCase):
    def _bad_files(self, root):
        gold_lsb = bytearray(GOLDEN)
        gold_lsb[-1] ^= 1
        gold_path = root / 'gold_lsb.tus'
        gold_path.write_bytes(gold_lsb)
        badcmd = fixture(1, 3, [(bytes.fromhex('020100010301000200c3a9'), GOLD_BODY),
                                 (bytes.fromhex('0101000000'), GOLD_BODY)])
        cmd_path = root / 'badcmd.tus'
        cmd_path.write_bytes(badcmd)
        return gold_path, cmd_path

    def test_errors_match_verify_and_preserve_targets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            gold_path, cmd_path = self._bad_files(root)
            for path, expected in ((gold_path, {'error': 'tail_digest', 'offset': 101}),
                                  (cmd_path, {'error': 'coordinate', 'offset': 106})):
                verify = run_cli('verify', path)
                self.assertEqual(verify.returncode, 1)
                self.assertEqual(json.loads(verify.stderr), expected)
                sentinel = root / (path.stem + '.existing')
                sentinel.write_bytes(b'previous published bytes')
                reverse = run_cli('reverse', path, '-o', sentinel)
                self.assertEqual(reverse.returncode, 1)
                self.assertEqual(json.loads(reverse.stderr), json.loads(verify.stderr))
                self.assertEqual(sentinel.read_bytes(), b'previous published bytes')
                absent = root / (path.stem + '.absent')
                again = run_cli('reverse', path, '-o', absent)
                self.assertEqual(again.returncode, 1)
                self.assertFalse(absent.exists())
                self.assertEqual(list(root.glob('.tus-stage-*')), [])
                self.assertEqual(list(root.glob('.tus-*/pending')), [])

    def test_readback_sequence_mismatch_refuses_publication(self):
        # A legal TUS1 whose frames differ from the intended sequence must
        # be rejected by the readback verifier.
        wrong_wire = fixture(1, 3, [(b'', body([[SPACE] * 3], (0, 0), WHITE))])
        with tempfile.TemporaryDirectory() as folder:
            stage = Path(folder) / 'stage.tus'
            stage.write_bytes(wrong_wire)
            with open(stage, 'rb+', buffering=0) as output:
                output.seek(0)
                with self.assertRaisesRegex(StreamError, '^readback'):
                    verify_reverse_sequence(output, len(wrong_wire), [GOLD_BODY])
            # Correct sequence passes.
            with open(stage, 'rb+', buffering=0) as output:
                output.seek(0)
                summary = verify_reverse_sequence(
                    output, len(wrong_wire),
                    [body([[SPACE] * 3], (0, 0), WHITE)])
            self.assertEqual(summary['frames'], 1)

            # The orchestration propagates a readback failure and keeps the
            # existing target byte-for-byte.
            source = Path(folder) / 'golden.tus'
            source.write_bytes(GOLDEN)
            target = Path(folder) / 'target.tus'
            target.write_bytes(b'sentinel-target')
            with patch('terminal_update_stream.reverse.verify_reverse_sequence',
                       side_effect=StreamError('readback')):
                with open(source, 'rb', buffering=0) as src:
                    with self.assertRaisesRegex(StreamError, '^readback'):
                        convert_reverse(src, target)
            self.assertEqual(target.read_bytes(), b'sentinel-target')
            self.assertEqual(list(Path(folder).glob('.tus-stage-*')), [])
            self.assertEqual(list(Path(folder).glob('.tus-*/pending')), [])

    def test_write_failure_preserves_existing_target(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'golden.tus'
            target = root / 'target.tus'
            source.write_bytes(GOLDEN)
            target.write_bytes(b'keep-me-on-write-failure')

            def fail_write(_write, _data):
                raise OSError('simulated write failure')

            with patch('terminal_update_stream.reverse.write_all', side_effect=fail_write):
                with open(source, 'rb', buffering=0) as src:
                    with self.assertRaises(StreamError):
                        convert_reverse(src, target)
            self.assertEqual(target.read_bytes(), b'keep-me-on-write-failure')
            self.assertEqual(list(root.glob('.tus-stage-*')), [])
            self.assertEqual(list(root.glob('.tus-*/pending')), [])


class KillContentionRecovery(unittest.TestCase):
    def run_cli_env(self, *args, env_extra=None, pass_fds=(), **kwargs):
        env = dict(CLI_ENV)
        if env_extra:
            env.update(env_extra)
        return subprocess.Popen(CLI + list(map(str, args)), env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 pass_fds=pass_fds, cwd=str(ROOT), **kwargs)

    def test_kill_before_replace_contention_and_rerun(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ref_dir = root / 'ref'
            ref_dir.mkdir()
            source = root / 'golden.tus'
            target = root / 'published.tus'
            reference = ref_dir / 'reference.tus'
            source.write_bytes(GOLDEN)
            good = run_cli('reverse', source, '-o', reference)
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertEqual(
                json.loads(good.stdout)['source_read_bytes'], len(GOLDEN))
            expected = reference.read_bytes()
            target.write_bytes(b'previous published data')

            nread, nwrite = os.pipe()
            rread, rwrite = os.pipe()
            proc = None
            try:
                env_extra = {'TUS_TEST_BARRIER': f'{nwrite},{rread}'}
                proc = self.run_cli_env('reverse', source, '-o', target,
                                       env_extra=env_extra, pass_fds=(nwrite, rread))
                try:
                    self.assertTrue(select.select([nread], [], [], 10)[0])
                    self.assertEqual(os.read(nread, 1), b'R')
                    # While parked before replacement the single pending inode
                    # exists under both links and no deleted data file is open.
                    stage_files = list(root.glob('.tus-stage-*'))
                    self.assertEqual(len(stage_files), 1)
                    key_dirs = [p for p in root.iterdir()
                                if p.is_dir() and p.name.startswith('.tus-')]
                    self.assertEqual(len(key_dirs), 1)
                    pending = key_dirs[0] / 'pending'
                    self.assertTrue(pending.exists())
                    self.assertEqual(os.stat(pending).st_ino,
                                     os.stat(stage_files[0]).st_ino)
                    self.assertEqual(os.stat(pending).st_nlink, 2)
                    deleted = []
                    for fd in os.listdir(f'/proc/{proc.pid}/fd'):
                        try:
                            link = os.readlink(f'/proc/{proc.pid}/fd/{fd}')
                        except OSError:
                            continue
                        if '(deleted)' in link and link.endswith(('.tus', 'pending', 'stage')):
                            deleted.append(link)
                    self.assertEqual(deleted, [])
                    # Contending conversion is rejected by the same lock.
                    busy = run_cli('reverse', source, '-o', target)
                    self.assertEqual(busy.returncode, 1)
                    self.assertIn(b'target_busy', busy.stderr)
                    os.kill(proc.pid, signal.SIGKILL)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                print(f'reverse kill pid={proc.pid} status={proc.returncode} '
                      f'stdout={out!r} stderr={err!r}', flush=True)
                self.assertEqual(target.read_bytes(), b'previous published data')
            finally:
                for fd in (nread, nwrite, rread, rwrite):
                    os.close(fd)

            # Leftover pending links from the killed process are reclaimed and
            # the same target accepts a complete new publication.
            rerun = run_cli('reverse', source, '-o', target)
            self.assertEqual(rerun.returncode, 0, rerun.stderr)
            self.assertEqual(target.read_bytes(), expected)
            verify = run_cli('verify', target)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            tur = root / 'after-rerun.tur'
            decoded = run_cli('decode', target, '-o', tur)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(tur.read_bytes(), GOLD_RAW)
            self.assertEqual(list(root.glob('.tus-*/pending')), [])
            self.assertEqual(list(root.glob('.tus-stage-*')), [])
            published_key = hashlib.sha256(os.fsencode('published.tus')).hexdigest()
            self.assertTrue((root / f'.tus-{published_key}' / 'lock').is_file())
            # The reference artifact lives in its own subdirectory and keeps
            # its own persistent lock directory there.
            reference_key = hashlib.sha256(os.fsencode('reference.tus')).hexdigest()
            self.assertTrue((ref_dir / f'.tus-{reference_key}' / 'lock').is_file())


if __name__ == '__main__':
    unittest.main(verbosity=2)
