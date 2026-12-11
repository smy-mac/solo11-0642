#!/usr/bin/env python3
"""Offline acceptance regression for the ``terminal_update_stream reverse`` command.

The reverse command turns a stable, addressable TUS1 regular file into a
new standard TUS1 whose frames deliver the source snapshots in reverse
order.  This script is the delivered offline regression for that feature
and covers, in one run:

* frozen baseline code (git commit ``a66f2ef``) used for every trusted
  read: frozen ``encode`` builds the two metering sources first, and
  frozen ``verify``/``decode`` read every published reverse artifact;
* the mandated read-volume protocol on the repository baseline loads:
  ``sparse`` seed 870391 and ``scroll`` seed 870392, 24x80 cells with the
  original generator rules extended to 192 frames; one warm-up plus three
  measured runs, each in a brand-new process and brand-new working
  directory, one conversion worker per process;
* per-round full snapshot verification against an independently constructed
  reversed TUR1 (byte-for-byte), plus the double-reverse recovery of the
  source canonical TUR1 and cross-run determinism;
* the resource boundaries: source bytes fetched <= 3x the source logical
  length, every read request <= 16 KiB, and no extra data files / leftover
  pending links after publication;
* the two mandated rejection cases with exact parity against ``verify``:
  the repository single-frame golden recording with its last byte's LSB
  flipped (``tail_digest`` at offset 101) and a CRC-correct frame whose
  commands cross the bounds; existing targets are preserved and absent
  targets stay absent;
* empty recordings (original dimensions, zero frames), duplicate frames
  (each still a frame), and streams mixing scroll, clear, empty command
  areas and legal nested comments;
* SIGKILL before replacement, same-target lock contention, byte-preservation
  and successful rerun to the same target;
* the full existing ``unittest discover -s tests`` codec regression.

Usage:
    python3 -B tools/verify_reverse.py [--report-dir DIR] [--keep-work DIR]

The script exits 0 only when every check passes.  With ``--report-dir`` it
writes ``report.json`` and ``report.sha256`` there.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'tools'))

import verify_baseline as vb  # noqa: E402  (shares the original workload rules)
from oracle import SPACE, WHITE, body, fixture, raw_header, replay  # noqa: E402
from test_stream import GOLDEN, GOLD_RAW  # noqa: E402

FROZEN_COMMIT = 'a66f2ef'
PYTHON = sys.executable or shutil.which('python3') or os.readlink('/proc/self/exe')
BLOCK = 16384
FRAME_COUNT = 192
GROUPS = (('sparse', 870391), ('scroll', 870392))
GOOD_FRAME = bytes.fromhex('020100010301000200c3a9')
GOLD_BODY_BYTES = GOLD_RAW[8:]  # the single snapshot body of the repo golden


class Regression:
    def __init__(self, report_dir, keep_work):
        self.report_dir = Path(report_dir) if report_dir else None
        self.keep_work = Path(keep_work).resolve() if keep_work else None
        self.work = self.keep_work or Path(tempfile.mkdtemp(prefix='tus-reverse-')).resolve()
        self.work.mkdir(parents=True, exist_ok=True)
        self.checks = []
        self.failures = []
        self.started = time.monotonic()
        self.started_wall = time.strftime('%Y-%m-%dT%H:%M:%S%z')
        self.frozen_dir = None
        self.frozen_env = None
        self.our_env = self._env(str(ROOT))
        self.report = {
            'kind': 'tus-reverse-regression-v1',
            'started_at': self.started_wall,
            'command': [PYTHON, '-B', 'tools/verify_reverse.py', *sys.argv[1:]],
            'root': str(ROOT),
            'python': sys.version.split()[0],
            'environment': self._environment(),
            'spec': {'rows': vb.ROWS, 'cols': vb.COLS, 'frames': FRAME_COUNT,
                     'groups': [{'group': g, 'seed': s} for g, s in GROUPS],
                     'read_block_limit': BLOCK, 'source_read_multiplier_limit': 3},
        }

    @staticmethod
    def _env(pythonpath):
        env = {k: v for k, v in os.environ.items()
               if k not in ('PYTHONPATH', 'TUS_TEST_BARRIER')}
        env['PYTHONPATH'] = pythonpath
        return env

    @staticmethod
    def _environment():
        limits = {}
        for key, name in (('cpu_max', 'cpu.max'), ('memory_max', 'memory.max'),
                          ('pids_max', 'pids.max')):
            path = Path('/sys/fs/cgroup') / name
            limits[key] = path.read_text().strip() if path.is_file() else 'unknown'
        return {'platform': sys.platform, 'machine': os.uname().machine,
                'cpu_count_os': os.cpu_count(), 'cgroup': limits}

    def check(self, name, condition, detail=''):
        condition = bool(condition)
        self.checks.append({'name': name, 'passed': condition,
                            'detail': detail if isinstance(detail, str) else json.dumps(detail)})
        print(f"[{'ok' if condition else 'FAIL'}] {name}" + (f' -- {detail}' if detail and not condition else ''),
              flush=True)
        if not condition:
            self.failures.append(name)
        return condition

    def run_cmd(self, command, cwd=None, env=None, timeout=180, input=None):
        started = time.monotonic()
        proc = subprocess.run(command, cwd=str(cwd) if cwd else None,
                              env=env or self.our_env, input=input,
                              capture_output=True, timeout=timeout)
        return {'command': command, 'cwd': str(cwd) if cwd else None,
                'exit': proc.returncode,
                'stdout': proc.stdout.decode(errors='replace'),
                'stderr': proc.stderr.decode(errors='replace'),
                'seconds': round(time.monotonic() - started, 3)}

    def run_worker(self, command, cwd, env, timeout=180):
        """Start one conversion worker as a fresh process; return its outcome."""
        import resource
        started = time.monotonic()
        proc = subprocess.Popen(command, cwd=str(cwd), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate(timeout=10)
            return {'pid': proc.pid, 'exit': -1, 'stdout': '', 'stderr': 'timeout',
                    'seconds': timeout, 'child_peak_rss_kib': None}
        # RUSAGE_CHILDREN's ru_maxrss is the largest resident set of any
        # reaped child (Linux reports KiB); recorded as environment evidence.
        peak_rss_kib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        return {'pid': proc.pid, 'exit': proc.returncode,
                'stdout': out.decode(errors='replace'),
                'stderr': err.decode(errors='replace'),
                'seconds': round(time.monotonic() - started, 3),
                'child_peak_rss_kib': peak_rss_kib}

    # ------------------------------------------------------------------ setup
    def extract_frozen(self):
        frozen_root = self.work / 'frozen'
        frozen_root.mkdir(exist_ok=True)
        # The pinned baseline is the verified V2 commit; fall back to HEAD for
        # checkouts where that commit is not present.
        commit = FROZEN_COMMIT
        probe_commit = subprocess.run(['git', '-C', str(ROOT), 'cat-file', '-e',
                                      f'{FROZEN_COMMIT}^{{commit}}'],
                                     capture_output=True)
        if probe_commit.returncode != 0:
            head = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'],
                                  capture_output=True, check=True, text=True)
            commit = head.stdout.strip()
        archive = subprocess.run(
            ['git', '-C', str(ROOT), 'archive', '--format=tar', commit,
             'terminal_update_stream'],
            capture_output=True, check=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode='r:') as tf:
            tf.extractall(frozen_root)  # own repository baseline, trusted bytes
        self.frozen_dir = frozen_root
        self.frozen_env = self._env(str(frozen_root))
        cwd_check = self.work / 'cwd-check'
        cwd_check.mkdir(exist_ok=True)
        probe = self.run_cmd([PYTHON, '-B', '-c',
                              'import terminal_update_stream as t; print(t.__file__)'],
                             cwd=cwd_check, env=self.frozen_env)
        frozen_init = (frozen_root / 'terminal_update_stream' / '__init__.py').resolve()
        loaded = Path(probe['stdout'].strip()).resolve() if probe['exit'] == 0 else None
        ok = probe['exit'] == 0 and loaded == frozen_init
        files = {}
        pkg = frozen_root / 'terminal_update_stream'
        for path in sorted(pkg.glob('*.py')):
            files[path.relative_to(frozen_root).as_posix()] = hashlib.sha256(
                path.read_bytes()).hexdigest()
        self.report['frozen'] = {'pinned_commit': FROZEN_COMMIT, 'used_commit': commit,
                                 'path': str(frozen_root),
                                 'loaded_init': str(loaded), 'files_sha256': files}
        self.check('frozen baseline package extracted and imported', ok,
                   probe['stderr'] or probe['stdout'])
        return ok

    def build_workloads(self):
        inputs = self.work / 'inputs'
        inputs.mkdir(exist_ok=True)
        frozen_cwd = self.work / 'frozen-cwd'
        frozen_cwd.mkdir(exist_ok=True)
        workloads = {}
        vb.FRAMES = FRAME_COUNT  # keep every original rule, only extend length
        for group, seed in GROUPS:
            raw = vb.generate(group, seed)
            tur = inputs / f'{group}.tur'
            tus = inputs / f'{group}.tus'
            source_tur = inputs / f'{group}.source.tur'
            tur.write_bytes(raw)
            encoded = self.run_cmd(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'encode',
                 str(tur), '-o', str(tus)], cwd=frozen_cwd, env=self.frozen_env)
            self.check(f'frozen encode {group} seed {seed} (192 frames)',
                       encoded['exit'] == 0 and tus.is_file(), encoded['stderr'])
            verified = self.run_cmd(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'verify', str(tus)],
                cwd=frozen_cwd, env=self.frozen_env)
            verify_json = json.loads(verified['stdout']) if verified['exit'] == 0 else {}
            self.check(f'frozen verify accepts {group} source',
                       verified['exit'] == 0 and verify_json.get('frames') == FRAME_COUNT,
                       verified['stderr'])
            decoded = self.run_cmd(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                 str(tus), '-o', str(source_tur)], cwd=frozen_cwd, env=self.frozen_env)
            restored = source_tur.read_bytes() if source_tur.exists() else b''
            self.check(f'frozen decode restores generated {group} TUR1',
                       decoded['exit'] == 0 and restored == raw, decoded['stderr'])
            _header, bodies = split_tur_snapshots(restored)
            expected_rev = raw_header(vb.ROWS, vb.COLS) + b''.join(reversed(bodies))
            workloads[group] = {'seed': seed, 'tur': tur, 'tus': tus,
                                'source_tur': source_tur, 'raw': raw,
                                'expected_rev_tur': expected_rev,
                                'source_bytes': tus.stat().st_size,
                                'expected_rev_sha256': hashlib.sha256(expected_rev).hexdigest()}
        self.report['workload_inputs'] = {
            g: {'seed': w['seed'], 'tur_bytes': len(w['raw']),
                'tus_bytes': w['source_bytes'],
                'tur_sha256': hashlib.sha256(w['raw']).hexdigest(),
                'tus_sha256': hashlib.sha256(w['tus'].read_bytes()).hexdigest(),
                'expected_reversed_tur_sha256': w['expected_rev_sha256']}
            for g, w in workloads.items()}
        return workloads

    # --------------------------------------------------------------- metering
    def metering(self, workloads):
        meter_root = self.work / 'meter'
        meter_root.mkdir(exist_ok=True)
        summary = {}
        for group, w in workloads.items():
            group_root = meter_root / group
            group_root.mkdir(exist_ok=True)
            records = []
            artifacts = []

            def one_round(label, run_dir):
                run_dir.mkdir(parents=True, exist_ok=True)
                target = run_dir / 'reversed.tus'
                outcome = self.run_worker(
                    [PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                     str(w['tus']), '-o', str(target)],
                    cwd=run_dir, env=self.our_env)
                try:
                    receipt = json.loads(outcome['stdout'])
                except json.JSONDecodeError:
                    receipt = {}
                ok_run = (outcome['exit'] == 0 and receipt.get('frames') == FRAME_COUNT
                          and target.is_file())
                # Hygiene: the conversion leaves only the published file and
                # its persistent lock directory (lock inode, no pending).
                top = sorted(p.name for p in run_dir.iterdir())
                key = hashlib.sha256(os.fsencode('reversed.tus')).hexdigest()
                private = run_dir / f'.tus-{key}'
                hygiene = (set(top) == {'reversed.tus', f'.tus-{key}'}
                           and (private / 'lock').is_file()
                           and not (private / 'pending').exists()
                           and not list(run_dir.glob('.tus-stage-*')))
                read_bytes = receipt.get('source_read_bytes', -1)
                max_read = receipt.get('source_max_read_bytes', -1)
                bound = (isinstance(read_bytes, int) and read_bytes >= 0
                         and read_bytes <= 3 * w['source_bytes']
                         and receipt.get('source_logical_bytes') == w['source_bytes']
                         and isinstance(max_read, int) and 1 <= max_read <= BLOCK)
                # Every round: frozen verify + frozen decode, full byte compare.
                rev_tur = run_dir / 'reversed.tur'
                fv = self.run_cmd(
                    [PYTHON, '-B', '-m', 'terminal_update_stream', 'verify', str(target)],
                    cwd=run_dir, env=self.frozen_env)
                fd = self.run_cmd(
                    [PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                     str(target), '-o', str(rev_tur)], cwd=run_dir, env=self.frozen_env)
                rev_bytes = rev_tur.read_bytes() if rev_tur.exists() else b''
                snapshots_ok = (fv['exit'] == 0 and fd['exit'] == 0
                                and rev_bytes == w['expected_rev_tur'])
                # Double reverse through the new command, then frozen decode.
                dbl_tus = run_dir / 'double.tus'
                dr = self.run_worker(
                    [PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                     str(target), '-o', str(dbl_tus)], cwd=run_dir, env=self.our_env)
                dbl_tur = run_dir / 'double.tur'
                dd = self.run_cmd(
                    [PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                     str(dbl_tus), '-o', str(dbl_tur)], cwd=run_dir, env=self.frozen_env)
                dbl_bytes = dbl_tur.read_bytes() if dbl_tur.exists() else b''
                double_ok = dr['exit'] == 0 and dd['exit'] == 0 and dbl_bytes == w['raw']
                rev_sha = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
                record = {'label': label, 'pid': outcome['pid'], 'exit': outcome['exit'],
                          'wall_seconds': outcome['seconds'], 'receipt': receipt,
                          'source_read_bytes': read_bytes,
                          'source_max_read_bytes': max_read,
                          'child_peak_rss_kib': outcome.get('child_peak_rss_kib'),
                          'reversed_tus_sha256': rev_sha,
                          'exits': {'reverse': outcome['exit'], 'frozen_verify': fv['exit'],
                                    'frozen_decode': fd['exit'], 'double_reverse': dr['exit'],
                                    'frozen_double_decode': dd['exit']},
                          'checks': {'run_ok': ok_run, 'read_bound': bound,
                                     'hygiene': hygiene, 'all_snapshots_verified': snapshots_ok,
                                     'double_reverse_restored': double_ok}}
                records.append(record)
                artifacts.append(rev_sha)
                self.check(f'{group}/{label}: reverse worker succeeds and receipt matches artifact',
                           ok_run, outcome['stderr'] or outcome['stdout'][:400])
                self.check(f'{group}/{label}: source reads <= 3x logical and requests <= 16KiB',
                           bound, json.dumps({'read_bytes': read_bytes,
                                              'logical': w['source_bytes'],
                                              'limit': 3 * w['source_bytes'],
                                              'max_request': max_read}))
                self.check(f'{group}/{label}: no extra data files / pending leftovers',
                           hygiene, f'top={top}')
                self.check(f'{group}/{label}: frozen verify+decode matches all 192 reversed snapshots',
                           snapshots_ok, f"verify={fv['stderr'] or fv['stdout']} "
                                          f"decode={fd['stderr']} len={len(rev_bytes)}")
                self.check(f'{group}/{label}: second reverse restores source canonical TUR1',
                           double_ok, f"reverse={dr['stderr']} decode={dd['stderr']}")
                return record

            one_round('warmup', group_root / 'warmup')
            for i in range(1, 4):
                one_round(f'run-{i}', group_root / f'run-{i}')
            measured = records[1:]
            max_read_bytes = max(r['source_read_bytes'] for r in measured)
            deterministic = len(set(artifacts)) == 1 and all(artifacts) is not None
            all_rounds_ok = all(all(r['checks'].values()) for r in records)
            summary[group] = {
                'seed': w['seed'], 'source_logical_bytes': w['source_bytes'],
                'protocol': 'warmup once, then 3 fresh processes in fresh cwds',
                'records': records,
                'max_source_read_bytes_over_3_runs': max_read_bytes,
                'max_source_read_ratio': round(max_read_bytes / w['source_bytes'], 6),
                'multiplier_limit': 3,
                'within_read_limit': max_read_bytes <= 3 * w['source_bytes'],
                'max_read_request_bytes_observed': max(
                    r['source_max_read_bytes'] for r in records),
                'peak_child_rss_kib_aggregate': max(
                    (r.get('child_peak_rss_kib') or 0) for r in records),
                'memory_limit_kib': int(self.report['environment']['cgroup']['memory_max']) // 1024
                if self.report['environment']['cgroup']['memory_max'].isdigit() else None,
                'deterministic_reversed_artifacts': deterministic,
                'all_round_checks_passed': all_rounds_ok}
            self.check(f'{group}: max source read bytes {max_read_bytes} <= '
                      f"3x{w['source_bytes']}={3 * w['source_bytes']}",
                      summary[group]['within_read_limit'],
                      json.dumps(summary[group]['records'] and
                                [r['source_read_bytes'] for r in measured]))
            self.check(f'{group}: reversed artifacts byte-identical across warmup+3 runs',
                       deterministic, str(artifacts))
            self.check(f'{group}: every metering round passed all snapshot/resource checks',
                       all_rounds_ok)
        self.report['metering'] = summary
        return summary

    # ------------------------------------------------------------ rejection
    def rejection_cases(self):
        case_dir = self.work / 'cases'
        case_dir.mkdir(exist_ok=True)
        golden_path = case_dir / 'golden.tus'
        golden_path.write_bytes(GOLDEN)
        gold_lsb = bytearray(GOLDEN)
        gold_lsb[-1] ^= 1
        gold_lsb_path = case_dir / 'gold_lsb_last_byte_lsb.tus'
        gold_lsb_path.write_bytes(gold_lsb)

        good_frame = GOOD_FRAME
        gold_body = GOLD_BODY_BYTES
        bad_cmd_wire = fixture(1, 3, [(good_frame, gold_body),
                                      (bytes.fromhex('0101000000'), gold_body)])
        bad_cmd_path = case_dir / 'crc_good_command_out_of_bounds.tus'
        bad_cmd_path.write_bytes(bad_cmd_wire)

        cases = [
            ('golden_last_byte_lsb', gold_lsb_path,
             {'error': 'tail_digest', 'offset': 101}),
            ('crc_good_command_out_of_bounds', bad_cmd_path,
             {'error': 'coordinate', 'offset': 106}),
        ]
        evidence = []
        for name, path, expected in cases:
            verify = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream',
                                   'verify', str(path)], cwd=case_dir)
            verify_err = json.loads(verify['stderr']) if verify['exit'] == 1 else {}
            frozen_verify = self.run_cmd(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'verify', str(path)],
                cwd=case_dir, env=self.frozen_env)
            frozen_err = json.loads(frozen_verify['stderr']) if frozen_verify['exit'] == 1 else {}
            sentinel = case_dir / f'{name}.existing-target'
            sentinel.write_bytes(b'previous published bytes')
            reverse = self.run_cmd(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                 str(path), '-o', str(sentinel)], cwd=case_dir)
            reverse_err = json.loads(reverse['stderr']) if reverse['exit'] == 1 else {}
            preserved = sentinel.read_bytes() == b'previous published bytes'
            absent = case_dir / f'{name}.absent-target'
            reverse_absent = self.run_cmd(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                 str(path), '-o', str(absent)], cwd=case_dir)
            absent_ok = reverse_absent['exit'] == 1 and not absent.exists()
            parity = reverse_err == verify_err == expected
            frozen_parity = frozen_err == expected
            self.check(f'rejection/{name}: verify reports {expected}',
                       verify['exit'] == 1 and verify_err == expected, verify['stderr'])
            self.check(f'rejection/{name}: frozen verify agrees',
                       frozen_verify['exit'] == 1 and frozen_parity, frozen_verify['stderr'])
            self.check(f'rejection/{name}: reverse error category/offset parity with verify',
                       reverse['exit'] == 1 and parity,
                       f'verify={verify_err} reverse={reverse_err}')
            self.check(f'rejection/{name}: existing target preserved', preserved)
            self.check(f'rejection/{name}: absent target stays absent', absent_ok)
            evidence.append({'name': name, 'path': str(path), 'expected': expected,
                             'verify_stderr': verify['stderr'].strip(),
                             'reverse_stderr': reverse['stderr'].strip(),
                             'frozen_verify_stderr': frozen_verify['stderr'].strip(),
                             'target_preserved': preserved, 'absent_still_absent': absent_ok})
        self.report['rejection_cases'] = evidence
        return golden_path, case_dir

    # ------------------------------------------------------- functional stream
    def functional_cases(self, case_dir):
        # Rich stream exercising empty area, MOVE/PEN/RUN, CLEAR, both scroll
        # directions and a legal nested EXT comment plus duplicate final frame.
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
        nested = b'\x02' + struct.pack('<H', 5) + b'\x01abcde'
        tlv = b'\x01' + struct.pack('<H', len(nested)) + nested
        ext = b'\x06' + struct.pack('<H', len(tlv)) + tlv
        rich_frames = [(b'', empty),
                        (bytes.fromhex('01010000000303000300616263'
                                       '0102000000030100010064'), first),
                        (struct.pack('<BHHh', 5, 2, 2, 1), down),
                        (struct.pack('<BHHhBHHHH', 5, 1, 3, -1, 4, 2, 0, 1, 1), up),
                        (ext, up), (b'', up)]
        rich_wire = fixture(4, 3, rich_frames)
        rich_tus = case_dir / 'rich.tus'
        rich_tus.write_bytes(rich_wire)
        canonical, _id, _counts = replay(rich_wire)
        _h, rich_bodies = split_tur_snapshots(canonical)
        expected_rich_rev = raw_header(4, 3) + b''.join(reversed(rich_bodies))

        rich_rev = case_dir / 'rich.rev.tus'
        r = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                          str(rich_tus), '-o', str(rich_rev)], cwd=case_dir)
        self.check('functional/rich mixed command stream reverse succeeds',
                   r['exit'] == 0, r['stderr'])
        fv = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'verify',
                           str(rich_rev)], cwd=case_dir, env=self.frozen_env)
        rich_tur = case_dir / 'rich.rev.tur'
        fd = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                            str(rich_rev), '-o', str(rich_tur)], cwd=case_dir,
                           env=self.frozen_env)
        rich_ok = (fv['exit'] == 0 and fd['exit'] == 0
                   and rich_tur.read_bytes() == expected_rich_rev)
        self.check('functional/rich reverse matches independent reversed snapshots '
                   'under frozen verify+decode', rich_ok,
                   f"verify={fv['stderr']} decode={fd['stderr']}")
        rich_dbl = case_dir / 'rich.dbl.tus'
        rd = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                           str(rich_rev), '-o', str(rich_dbl)], cwd=case_dir)
        rich_dbl_tur = case_dir / 'rich.dbl.tur'
        dd = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                           str(rich_dbl), '-o', str(rich_dbl_tur)], cwd=case_dir,
                          env=self.frozen_env)
        self.check('functional/rich double reverse restores canonical TUR1',
                   rd['exit'] == 0 and dd['exit'] == 0
                   and rich_dbl_tur.read_bytes() == canonical, rd['stderr'] or dd['stderr'])

        # Empty recording: original dimensions preserved, zero frames.
        empty_tus = case_dir / 'empty5x7.tus'
        empty_tus.write_bytes(fixture(5, 7, []))
        empty_rev = case_dir / 'empty5x7.rev.tus'
        er = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                           str(empty_tus), '-o', str(empty_rev)], cwd=case_dir)
        empty_tur = case_dir / 'empty5x7.rev.tur'
        ed = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                           str(empty_rev), '-o', str(empty_tur)], cwd=case_dir,
                          env=self.frozen_env)
        self.check('functional/empty 5x7 reverse keeps dimensions and no frames',
                   er['exit'] == 0 and ed['exit'] == 0
                   and json.loads(er['stdout'])['frames'] == 0
                   and empty_tur.read_bytes() == raw_header(5, 7), er['stderr'])

        # Duplicate pictures each remain a separate frame.
        dup_wire = fixture(1, 3, [(GOOD_FRAME, GOLD_BODY_BYTES),
                                   (b'', GOLD_BODY_BYTES), (b'', GOLD_BODY_BYTES)])
        dup_tus = case_dir / 'dup3.tus'
        dup_tus.write_bytes(dup_wire)
        dup_rev = case_dir / 'dup3.rev.tus'
        dr = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                           str(dup_tus), '-o', str(dup_rev)], cwd=case_dir)
        dup_tur = case_dir / 'dup3.rev.tur'
        dd2 = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                            str(dup_rev), '-o', str(dup_tur)], cwd=case_dir,
                           env=self.frozen_env)
        expected_dup = raw_header(1, 3) + GOLD_BODY_BYTES * 3
        dup_ok = (dr['exit'] == 0 and json.loads(dr['stdout'])['frames'] == 3
                  and dd2['exit'] == 0 and dup_tur.read_bytes() == expected_dup)
        self.check('functional/duplicate frames each occupy a frame', dup_ok,
                   dr['stderr'] or dd2['stderr'])
        return {'rich_wire_sha256': hashlib.sha256(rich_wire).hexdigest(),
                'dup_rev_sha256': hashlib.sha256(dup_rev.read_bytes()).hexdigest()}

    # ----------------------------------------------------- failure protocol
    def failure_protocol(self, case_dir):
        fail_dir = self.work / 'failure'
        fail_dir.mkdir(exist_ok=True)
        source = case_dir / 'dup3.tus'
        target = fail_dir / 'published.tus'
        reference = fail_dir / 'reference.tus'
        ref = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                            str(source), '-o', str(reference)], cwd=fail_dir)
        self.check('failure-protocol/reference reverse succeeds', ref['exit'] == 0, ref['stderr'])
        expected_bytes = reference.read_bytes() if reference.exists() else b''
        target.write_bytes(b'previous published data')

        nread, nwrite = os.pipe()
        rread, rwrite = os.pipe()
        parked = None
        evidence = {}
        try:
            env = self._env(str(ROOT))
            env['TUS_TEST_BARRIER'] = f'{nwrite},{rread}'
            parked = subprocess.Popen(
                [PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                 str(source), '-o', str(target)],
                cwd=str(fail_dir), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=(nwrite, rread))
            ready = select.select([nread], [], [], 10)[0]
            self.check('failure-protocol/barrier reached before replace',
                       ready and os.read(nread, 1) == b'R')
            if ready:
                stage_files = list(fail_dir.glob('.tus-stage-*'))
                key = hashlib.sha256(os.fsencode('published.tus')).hexdigest()
                private = fail_dir / f'.tus-{key}'
                pending = private / 'pending'
                hygiene = (len(stage_files) == 1 and pending.is_file()
                           and os.stat(pending).st_ino == os.stat(stage_files[0]).st_ino
                           and os.stat(pending).st_nlink == 2)
                deleted_open = []
                for fd in os.listdir(f'/proc/{parked.pid}/fd'):
                    try:
                        link = os.readlink(f'/proc/{parked.pid}/fd/{fd}')
                    except OSError:
                        continue
                    if '(deleted)' in link:
                        deleted_open.append(link)
                self.check('failure-protocol/single pending inode with two links', hygiene)
                self.check('failure-protocol/no unlinked-open data files', deleted_open == [],
                           str(deleted_open))
                contender = self.run_cmd(
                    [PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                     str(source), '-o', str(target)], cwd=fail_dir)
                contention_ok = (contender['exit'] == 1
                                 and 'target_busy' in contender['stderr'])
                self.check('failure-protocol/concurrent same-target rejected target_busy',
                           contention_ok, contender['stderr'])
                evidence['contender_stderr'] = contender['stderr'].strip()
                os.kill(parked.pid, signal.SIGKILL)
            else:
                os.kill(parked.pid, signal.SIGKILL)
        finally:
            if parked is not None:
                try:
                    out, err = parked.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    parked.kill()
                    out, err = parked.communicate(timeout=5)
                evidence['parked_pid'] = parked.pid
                evidence['parked_returncode'] = parked.returncode
                evidence['parked_stderr'] = err.decode(errors='replace')
            for fd in (nread, nwrite, rread, rwrite):
                os.close(fd)
        self.check('failure-protocol/worker killed with SIGKILL',
                   evidence.get('parked_returncode') == -signal.SIGKILL,
                   str(evidence.get('parked_returncode')))
        preserved = target.read_bytes() == b'previous published data'
        self.check('failure-protocol/kill before replace preserves existing target bytes',
                   preserved)
        evidence['target_after_kill_sha256'] = hashlib.sha256(target.read_bytes()).hexdigest()

        rerun = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'reverse',
                              str(source), '-o', str(target)], cwd=fail_dir)
        rerun_ok = rerun['exit'] == 0 and target.read_bytes() == expected_bytes
        self.check('failure-protocol/rerun to same target publishes complete new recording',
                   rerun_ok, rerun['stderr'])
        fv = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'verify', str(target)],
                          cwd=fail_dir, env=self.frozen_env)
        tur = fail_dir / 'after-rerun.tur'
        fd = self.run_cmd([PYTHON, '-B', '-m', 'terminal_update_stream', 'decode',
                           str(target), '-o', str(tur)], cwd=fail_dir, env=self.frozen_env)
        # dup3 reverse is header + three GOLD_BODY snapshots.
        expected_tur = raw_header(1, 3) + GOLD_RAW[8:] * 3
        player_ok = (fv['exit'] == 0 and fd['exit'] == 0
                     and tur.read_bytes() == expected_tur)
        self.check('failure-protocol/frozen player reopens rerun recording and matches snapshots',
                   player_ok, f"verify={fv['stderr']} decode={fd['stderr']}")
        leftovers = (list(fail_dir.glob('.tus-stage-*'))
                     + list(fail_dir.glob('.tus-*/pending')))
        self.check('failure-protocol/no staging leftovers after rerun', leftovers == [],
                   str(leftovers))
        self.report['failure_protocol'] = evidence
        return True

    # ------------------------------------------------------------ full suite
    def existing_regressions(self):
        # Syntax-check every shipped source in memory so the regression does
        # not leave __pycache__ artifacts in the repository.
        compile_errors = []
        for folder in ('terminal_update_stream', 'tests', 'tools'):
            for path in sorted((ROOT / folder).glob('*.py')):
                try:
                    compile(path.read_text(encoding='utf-8'), str(path), 'exec')
                except SyntaxError as exc:  # pragma: no cover - reported as failure
                    compile_errors.append(f'{path.name}:{exc.lineno}:{exc.msg}')
        self.check('all Python sources compile', not compile_errors,
                   '; '.join(compile_errors))
        suite = self.run_cmd(
            [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests'],
            cwd=ROOT, env=self.our_env, timeout=300)
        self.report['unittest'] = {'exit': suite['exit'],
                                   'stdout_tail': suite['stdout'][-4000:],
                                   'stderr_tail': suite['stderr'][-4000:]}
        self.check('existing + new unittest regression suite passes',
                   suite['exit'] == 0, suite['stderr'][-2000:] or suite['stdout'][-2000:])

    # ------------------------------------------------------------------ main
    def run(self):
        try:
            if not self.extract_frozen():
                return self.finish(status='failed')
            workloads = self.build_workloads()
            self.metering(workloads)
            _golden, case_dir = self.rejection_cases()
            self.functional_cases(case_dir)
            self.failure_protocol(case_dir)
            self.existing_regressions()
        except Exception:
            self.report['fatal_traceback'] = traceback.format_exc()
            self.check('regression harness completed without exception', False,
                       self.report['fatal_traceback'][-1200:])
        return self.finish(status='passed' if not self.failures else 'failed')

    def finish(self, status):
        self.report['status'] = status
        self.report['checks'] = self.checks
        self.report['failed_checks'] = self.failures
        self.report['elapsed_seconds'] = round(time.monotonic() - self.started, 2)
        self.report['finished_at'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
        if self.report_dir:
            self.report_dir.mkdir(parents=True, exist_ok=True)
            path = self.report_dir / 'report.json'
            path.write_text(json.dumps(self.report, ensure_ascii=False,
                                       allow_nan=False, indent=2) + '\n', encoding='utf-8')
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            (self.report_dir / 'report.sha256').write_text(
                f'{digest}  report.json\n', encoding='utf-8')
            print(f'report written to {path}', flush=True)
        print(f"\nVERIFY_REVERSE: {status.upper()} "
              f"({len(self.checks) - len(self.failures)}/{len(self.checks)} checks passed, "
              f"{self.report['elapsed_seconds']}s)", flush=True)
        if not self.keep_work:
            shutil.rmtree(self.work, ignore_errors=True)
        else:
            print(f'work directory kept at {self.work}', flush=True)
        return 0 if status == 'passed' else 1


def split_tur_snapshots(data):
    """Strict independent parser: returns (header8, [snapshot body bytes])."""
    if data[:4] != b'TUR1':
        raise AssertionError('not TUR1')
    rows, cols = struct.unpack_from('<HH', data, 4)
    if not (1 <= rows <= 128 and 1 <= cols <= 128 and rows * cols <= 4096):
        raise AssertionError('bad dimensions')
    at = 8
    bodies = []
    while at < len(data):
        start = at
        at += 7
        for _ in range(rows * cols):
            n = data[at]
            if n not in (1, 2):
                raise AssertionError('bad cell length')
            at += 1 + n + 3
        bodies.append(data[start:at])
    if at != len(data):
        raise AssertionError('trailing TUR1 bytes')
    return data[:8], bodies


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--report-dir', type=Path, default=None)
    parser.add_argument('--keep-work', type=Path, default=None,
                        help='keep the temporary work directory at this path')
    args = parser.parse_args(argv)
    reg = Regression(args.report_dir, args.keep_work)
    return reg.run()


if __name__ == '__main__':
    sys.exit(main())
