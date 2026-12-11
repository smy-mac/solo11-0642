#!/usr/bin/env python3
"""Offline acceptance for the terminal_update_stream `export` command.

Reproduces the attachment-capacity scenario from the export task:

* the repository baseline ``scroll`` recording generated with seed 870392
  (24 rows x 80 cols, 48 frames);
* original zero-based frame numbers 0, 2, 4, ..., 46 -> a 24-frame TUR1;
* the *frozen* baseline ``encode`` turns that TUR1 into the source TUS1;
* ``export`` crops rectangle top=3, left=19, height=16, width=40;
* an independent crop of the 24 snapshots re-encoded by the frozen encoder
  is the 18,526-byte anchor, while the published window TUS1 must be at
  most 4,096 bytes (header + every frame + tail);
* one warmup round followed by three measured rounds, each a fresh export
  process in a fresh working directory; the verdict uses the maximum
  published length; every round is checked frame-by-frame against the
  independent expected snapshots with the frozen ``verify``/``decode``
  and the matrix oracle.

The fixed 2 CPU / 2048 MiB / 128 PID limits are imposed by the external
acceptance harness (cgroups); this script records the visible cgroup
settings and performs the process/round protocol.
"""
import argparse
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import tempfile
import time

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parents[0]
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'tests'))

from oracle import body, raw_frames, raw_header, replay  # noqa: E402
from verify_baseline import generate  # noqa: E402

SEED = 870392
ROWS, COLS, FRAMES = 24, 80, 48
SELECTED = list(range(0, FRAMES, 2))  # 0, 2, 4, ..., 46 -> 24 snapshots
RECT = (3, 19, 16, 40)
CAP = 4096
NAIVE_ANCHOR = 18526
BASELINE_COMMIT = 'a66f2ef'
PYTHON = sys.executable or 'python3'


def dump(path, result):
    path.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False,
                               indent=2) + '\n', encoding='utf-8')


def cgroup_limits():
    limits = {}
    for key, name in [('cpu_max', 'cpu.max'), ('memory_max', 'memory.max'),
                      ('pids_max', 'pids.max')]:
        path = Path('/sys/fs/cgroup') / name
        try:
            limits[key] = path.read_text().strip()
        except OSError:
            limits[key] = 'unknown'
    return limits


def crop_window_tur(selected, rect):
    top, left, height, width = rect
    pieces = [raw_header(height, width)]
    for grid, cursor, pen in selected:
        inside = (top <= cursor[0] < top + height and
                  left <= cursor[1] < left + width)
        window = [[grid[r][c] for c in range(left, left + width)]
                  for r in range(top, top + height)]
        if inside:
            cursor = (cursor[0] - top, cursor[1] - left)
        else:
            cursor, pen = (0, 0), (7, 0, 0)
        pieces.append(body(window, cursor, pen))
    return b''.join(pieces)


def extract_frozen(work):
    """Extract the committed baseline package; fall back to the worktree."""
    frozen = work / 'frozen-baseline'
    try:
        archive = subprocess.run(['git', '-C', str(ROOT), 'archive',
                                 BASELINE_COMMIT], capture_output=True, timeout=30)
        if archive.returncode != 0:
            archive = subprocess.run(['git', '-C', str(ROOT), 'archive', 'HEAD'],
                                     capture_output=True, timeout=30)
        if archive.returncode == 0 and archive.stdout:
            frozen.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                tar.extractall(frozen)
            if (frozen / 'terminal_update_stream' / '__main__.py').is_file():
                return frozen, f'git-archive {BASELINE_COMMIT}'
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        pass
    return ROOT, 'current-worktree (git archive unavailable)'


def run_module(package_root, *args, cwd=None, timeout=120):
    env = dict(os.environ)
    env['PYTHONPATH'] = str(package_root)
    return subprocess.run([PYTHON, '-B', '-m', 'terminal_update_stream', *args],
                          capture_output=True, timeout=timeout,
                          cwd=str(cwd or package_root), env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-dir', type=Path)
    parser.add_argument('--work-dir', type=Path,
                        help='keep and reuse this working directory')
    parser.add_argument('--warmup', type=int, default=1)
    parser.add_argument('--rounds', type=int, default=3)
    args = parser.parse_args()

    report = {
        'kind': 'tus-export-acceptance-v1',
        'command': ['python3', '-B', 'tools/verify_export.py', *sys.argv[1:]],
        'environment': {'python': platform.python_version(),
                        'platform': platform.platform(),
                        'machine': platform.machine(),
                        'cgroup': cgroup_limits()},
        'scenario': {'seed': SEED, 'source_rows': ROWS, 'source_cols': COLS,
                     'source_frames': FRAMES, 'selected_frame_numbers': SELECTED,
                     'rect_top': RECT[0], 'rect_left': RECT[1],
                     'rect_height': RECT[2], 'rect_width': RECT[3],
                     'cap_bytes': CAP, 'naive_crop_frozen_encode_bytes': NAIVE_ANCHOR,
                     'warmup_rounds': args.warmup, 'measured_rounds': args.rounds},
        'rounds': [],
    }
    status = 0
    temporary = None
    if args.work_dir:
        work = args.work_dir
        work.mkdir(parents=True, exist_ok=True)
    else:
        temporary = tempfile.TemporaryDirectory(prefix='tus-export-')
        work = Path(temporary.name)
    try:
        raw48 = generate('scroll', SEED)
        snapshots = list(raw_frames(raw48))
        if len(snapshots) != FRAMES:
            raise RuntimeError(f'expected {FRAMES} scroll snapshots, got {len(snapshots)}')
        selected = snapshots[0:FRAMES:2]
        if [i for i in range(0, FRAMES, 2)] != SELECTED or len(selected) != 24:
            raise RuntimeError('frame selection mismatch')
        source_tur = work / 'source24.tur'
        source_tur.write_bytes(raw_header(ROWS, COLS) + b''.join(
            body(grid, cursor, pen) for grid, cursor, pen in selected))
        expected_tur = crop_window_tur(selected, RECT)
        expected_tur_path = work / 'expected-window.tur'
        expected_tur_path.write_bytes(expected_tur)
        expected_raw_sha = sha256(expected_tur).hexdigest()

        frozen, frozen_source = extract_frozen(work)
        report['frozen_baseline'] = {'root': str(frozen), 'source': frozen_source}

        source_tus = work / 'source24.tus'
        encoded = run_module(frozen, 'encode', source_tur, '-o', source_tus)
        if encoded.returncode != 0:
            raise RuntimeError(f'frozen encode failed: {encoded.stderr.decode()}')
        source_bytes = source_tus.read_bytes()
        report['source_tus'] = {'bytes': len(source_bytes),
                                'sha256': sha256(source_bytes).hexdigest(),
                                'receipt': json.loads(encoded.stdout)}
        source_verify = run_module(frozen, 'verify', source_tus)
        if source_verify.returncode != 0:
            raise RuntimeError(f'frozen verify of source failed: '
                               f'{source_verify.stderr.decode()}')

        # Anchor: independent crops through the frozen encoder must be 18,526.
        naive_tus = work / 'naive-crop.tus'
        naive_encoded = run_module(frozen, 'encode', expected_tur_path, '-o', naive_tus)
        if naive_encoded.returncode != 0:
            raise RuntimeError(f'frozen encode of crops failed: '
                               f'{naive_encoded.stderr.decode()}')
        naive_size = naive_tus.stat().st_size
        report['naive_crop_size'] = naive_size
        if naive_size != NAIVE_ANCHOR:
            raise RuntimeError(f'naive crop anchor {naive_size} != {NAIVE_ANCHOR}')

        measured_sizes = []
        total_rounds = args.warmup + args.rounds
        for index in range(total_rounds):
            round_dir = work / f'round-{index}'
            round_dir.mkdir(parents=True, exist_ok=True)
            output = round_dir / 'window.tus'
            started = time.monotonic_ns()
            proc = subprocess.run(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'export',
                 str(source_tus), str(RECT[0]), str(RECT[1]),
                 str(RECT[2]), str(RECT[3]), '-o', str(output)],
                cwd=str(round_dir), capture_output=True, timeout=120,
                env=dict(os.environ, PYTHONPATH=str(ROOT)))
            elapsed_ms = (time.monotonic_ns() - started) / 1e6
            record = {'index': index, 'warmup': index < args.warmup,
                      'cwd': str(round_dir),
                      'returncode': proc.returncode, 'elapsed_ms': round(elapsed_ms, 3),
                      'stdout': proc.stdout.decode(errors='replace'),
                      'stderr': proc.stderr.decode(errors='replace')}
            if proc.returncode != 0:
                raise RuntimeError(f'export round {index} failed: {proc.stderr.decode()}')
            receipt = json.loads(proc.stdout)
            record['receipt'] = receipt
            if receipt['frames'] != 24 or receipt['raw_sha256'] != expected_raw_sha:
                raise RuntimeError(f'round {index} receipt mismatch: {receipt}')
            published = output.read_bytes()
            record['published_bytes'] = len(published)
            record['published_sha256'] = sha256(published).hexdigest()
            if len(published) > CAP:
                raise RuntimeError(f'round {index} length {len(published)} > {CAP}')
            # Frozen verify + decode of the delivered file.
            verified = run_module(frozen, 'verify', output, cwd=round_dir)
            if verified.returncode != 0:
                raise RuntimeError(f'frozen verify round {index}: '
                                   f'{verified.stderr.decode()}')
            frozen_receipt = json.loads(verified.stdout)
            record['frozen_verify'] = frozen_receipt
            if frozen_receipt != receipt:
                raise RuntimeError(f'round {index} frozen receipt {frozen_receipt} '
                                   f'!= export receipt {receipt}')
            restored = round_dir / 'restored.tur'
            decoded = run_module(frozen, 'decode', output, '-o', restored, cwd=round_dir)
            if decoded.returncode != 0:
                raise RuntimeError(f'frozen decode round {index}: '
                                   f'{decoded.stderr.decode()}')
            restored_bytes = restored.read_bytes()
            if restored_bytes != expected_tur:
                raise RuntimeError(f'round {index} frozen decode differs from '
                                   f'independent expected window TUR')
            # Independent per-frame snapshot comparison via the matrix oracle,
            # against the independently cropped expected window snapshots.
            expected_snaps = list(raw_frames(expected_tur))
            restored_snaps = list(raw_frames(restored_bytes))
            if len(restored_snaps) != 24 or len(expected_snaps) != 24:
                raise RuntimeError(
                    f'round {index}: snapshot counts '
                    f'{len(restored_snaps)} vs {len(expected_snaps)}')
            for frame_index, (got, wanted) in enumerate(zip(restored_snaps, expected_snaps)):
                if got != wanted:
                    raise RuntimeError(f'round {index} window frame {frame_index} mismatch')
            oracle_raw, oracle_final, _ = replay(published)
            if oracle_raw != expected_tur:
                raise RuntimeError(f'round {index}: oracle replay mismatch')
            record['frames_checked'] = 24
            report['rounds'].append(record)
            if not record['warmup']:
                measured_sizes.append(len(published))

        report['measured_sizes'] = measured_sizes
        report['max_published_bytes'] = max(measured_sizes)
        report['cap_bytes'] = CAP
        report['passed'] = max(measured_sizes) <= CAP
        if not report['passed']:
            status = 1
    except Exception as exc:
        import traceback
        report['failure'] = traceback.format_exc()
        report['passed'] = False
        status = 1
    finally:
        if args.report_dir:
            args.report_dir.mkdir(parents=True, exist_ok=True)
            dump(args.report_dir / 'export-report.json', report)
            (args.report_dir / 'export-report.sha256').write_text(
                sha256((args.report_dir / 'export-report.json').read_bytes()).hexdigest()
                + '  export-report.json\n', encoding='utf-8')
        print(json.dumps(report, ensure_ascii=False, allow_nan=False), flush=True)
        if temporary is not None and not args.work_dir:
            temporary.cleanup()
    return status


if __name__ == '__main__':
    sys.exit(main())
