#!/usr/bin/env python3
"""Offline build, complete tests, and two-process conversion benchmark."""
import argparse
from hashlib import sha256
import itertools
import json
import os
from pathlib import Path
import platform
import random
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'tests'))
from oracle import SPACE, WHITE, body, raw_frames, raw_header, replay
import terminal_update_stream
from terminal_update_stream.files import convert

SEED = 870391
ROWS, COLS, FRAMES = 24, 80, 48
GROUPS = ('sparse', 'scroll', 'dense')
RECORDS = 2 * len(GROUPS) * FRAMES
ROUND_LIMIT = 90
SUITE_LIMIT = 600
PYTHON = sys.executable or shutil.which('python3') or os.readlink('/proc/self/exe')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def dump(path, result):
    path.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def generate(group, seed):
    rng = random.Random(seed)
    grid = [[SPACE] * COLS for _ in range(ROWS)]
    frames = [raw_header(ROWS, COLS)]
    colors = [WHITE, (1, 0, 1), (4, 2, 0), (15, 0, 2)]
    alphabet = 'abcdefXYZéàñ0123456789'
    for frame in range(FRAMES):
        row, col = rng.randrange(ROWS), rng.randrange(COLS)
        pen = rng.choice(colors)
        if group == 'sparse':
            for _ in range(7):
                r, c = rng.randrange(ROWS), rng.randrange(COLS)
                grid[r][c] = (rng.choice(alphabet), pen) if rng.randrange(4) else SPACE
        elif group == 'scroll':
            grid.pop(0)
            line = f'{frame:04d} ' + ''.join(rng.choices(alphabet, k=60))
            grid.append([SPACE] * (COLS - len(line)) + [(char, pen) for char in line])
            row, col = ROWS - 1, COLS - 1
        else:
            grid = [[(rng.choice(alphabet), rng.choice(colors)) for _ in range(COLS)]
                    for _ in range(ROWS)]
        frames.append(body(grid, (row, col), pen))
    return b''.join(frames)


def block_plan(worker, group, direction):
    rng = random.Random(SEED + 1000 * worker + 10 * group + direction)
    return [1, 3, 7] + [rng.randint(16, 16384) for _ in range(61)]


def prepare(root):
    manifest = []
    for worker in range(2):
        home = root / str(worker)
        home.mkdir()
        for index, group in enumerate(GROUPS):
            seed = SEED + worker * len(GROUPS) + index
            raw = generate(group, seed)
            (home / (group + '.tur')).write_bytes(raw)
            manifest.append({'worker': worker, 'group': group, 'seed': seed, 'bytes': len(raw),
                             'sha256': sha256(raw).hexdigest(),
                             'encode_read_sizes': block_plan(worker, index, 0),
                             'decode_read_sizes': block_plan(worker, index, 1)})
    return manifest


def worker_main(home, worker, ready, gate, manifest):
    expected = {}
    for info in manifest:
        if info['worker'] != worker:
            continue
        group = info['group']
        raw = (home / (group + '.tur')).read_bytes()
        snapshots = list(raw_frames(raw))
        require(len(snapshots) == FRAMES and sha256(raw).hexdigest() == info['sha256'], 'input manifest')
        expected[group] = (raw, sha256(raw[:8] + body(*snapshots[-1])).hexdigest())
    os.write(ready, b'R')
    os.close(ready)
    require(os.read(gate, 1) == b'', 'invalid start gate')
    os.close(gate)
    results = {}
    for index, group in enumerate(GROUPS):
        wire = home / (group + '.tus')
        with (home / (group + '.tur')).open('rb', buffering=0) as source:
            encoded = convert(source, wire, 'encode', sizes=itertools.cycle(block_plan(worker, index, 0)))
        with wire.open('rb', buffering=0) as source:
            decoded = convert(source, home / (group + '.output'), 'decode',
                              sizes=itertools.cycle(block_plan(worker, index, 1)))
        results[group] = (encoded, decoded)
    completed = time.monotonic_ns()
    evidence = {}
    for group, (encoded, decoded) in results.items():
        raw, identity = expected[group]
        wire = (home / (group + '.tus')).read_bytes()
        reference, reference_id, counts = replay(wire)
        require(reference == raw == (home / (group + '.output')).read_bytes(), 'full snapshot comparison')
        require(encoded == decoded and decoded == {'frames': FRAMES, 'final_screen_sha256': identity,
                'raw_sha256': sha256(raw).hexdigest()} and reference_id == identity, 'summary comparison')
        require(group != 'scroll' or counts[4] > 0, 'scroll candidate never selected')
        evidence[group] = {'summary': decoded, 'command_counts_1_to_6': counts,
                           'wire_sha256': sha256(wire).hexdigest()}
    dump(home / 'worker.json', {'completed_ns': completed, 'groups': evidence,
                                'module': terminal_update_stream.__file__})


def kb_rss(usage):
    system = platform.system()
    require(system in ('Linux', 'Darwin'), f'unknown RSS units for {system}')
    value = usage.ru_maxrss / (1024 if system == 'Darwin' else 1)
    require(value > 0, 'missing process RSS')
    return value


def run_round(root, suite_deadline, manifest):
    deadline = min(suite_deadline, time.monotonic() + ROUND_LIMIT)
    reader, writer = os.pipe()
    gate_read, gate_write = os.pipe()
    pids = {}
    exited = {}
    evidence = {'workers': []}
    try:
        for worker in range(2):
            home = root / str(worker)
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    os.close(reader)
                    os.close(gate_write)
                    with (home / 'stdout').open('w') as out, (home / 'stderr').open('w') as err:
                        os.dup2(out.fileno(), 1)
                        os.dup2(err.fileno(), 2)
                        try:
                            worker_main(home, worker, writer, gate_read, manifest)
                            code = 0
                        except BaseException:
                            traceback.print_exc(file=err)
                finally:
                    os._exit(code)
            pids[pid] = home
        os.close(writer)
        writer = None
        os.close(gate_read)
        gate_read = None
        ready = b''
        while len(ready) < 2:
            require(select.select([reader], [], [], max(0, deadline - time.monotonic()))[0], 'start gate timeout')
            chunk = os.read(reader, 2 - len(ready))
            require(chunk != b'', 'worker exited before start')
            ready += chunk
        require(ready == b'RR', 'invalid ready signal')
        started = time.monotonic_ns()
        os.close(gate_write)
        gate_write = None
        while len(exited) < len(pids):
            require(time.monotonic() < deadline, 'workload deadline exceeded')
            for pid in pids.keys() - exited.keys():
                got, status, usage = os.wait4(pid, os.WNOHANG)
                if got:
                    exited[pid] = (os.waitstatus_to_exitcode(status), usage)
            if len(exited) < len(pids):
                time.sleep(0.01)
        finished = []
        for pid, home in pids.items():
            code, usage = exited[pid]
            require(code == 0, f'worker {pid} failed with status {code}')
            output = json.loads((home / 'worker.json').read_text())
            require(output['completed_ns'] >= started, 'completion preceded common start')
            finished.append(output['completed_ns'])
            evidence['workers'].append({'pid': pid, 'exit_status': code, 'peak_rss_kib': kb_rss(usage), **output})
        evidence['seconds'] = (max(finished) - started) / 1e9
        require(evidence['seconds'] > 0, 'empty measurement window')
        evidence['throughput'] = RECORDS / evidence['seconds']
        return evidence
    finally:
        for pid in pids.keys() - exited.keys():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, status, usage = os.wait4(pid, 0)
            exited[pid] = (os.waitstatus_to_exitcode(status), usage)
        for fd in (reader, writer, gate_read, gate_write):
            if fd is not None:
                os.close(fd)
        evidence['process_logs'] = []
        for pid, home in pids.items():
            logs = {'pid': pid, 'exit_status': exited[pid][0]}
            for name in ('stdout', 'stderr'):
                path = home / name
                logs[name] = path.read_text(errors='replace') if path.exists() else ''
            evidence['process_logs'].append(logs)
        dump(root / 'round.json', evidence)


def run_logged(command, cwd, deadline):
    child = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
    try:
        stdout, stderr = child.communicate(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        stdout, stderr = child.communicate(timeout=10)
    return {'command': command, 'exit_status': child.returncode, 'stdout': stdout.decode(errors='replace'),
            'stderr': stderr.decode(errors='replace')}


def environment():
    limits = {}
    for key, name in [('cpu', 'cpu.max'), ('memory', 'memory.max'), ('pids', 'pids.max')]:
        path = Path('/sys/fs/cgroup') / name
        limits[key] = path.read_text().strip() if path.is_file() else 'unknown'
    route = Path('/proc/net/route')
    interfaces = Path('/proc/net/dev')
    return {'machine': platform.node(), 'execution_platform': platform.platform(), 'architecture': platform.machine(),
            'host_platform': 'unknown', 'python': platform.python_version(), 'python_executable': PYTHON,
            'image': os.environ.get('BASELINE_IMAGE', 'unknown'),
            'image_digest': os.environ.get('BASELINE_IMAGE_DIGEST', 'unknown'), 'cgroup': limits,
            'ip_routes': route.read_text() if route.is_file() else 'unknown',
            'network_interfaces': interfaces.read_text() if interfaces.is_file() else 'unknown'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    deadline = time.monotonic() + SUITE_LIMIT
    report = {'kind': 'systems-baseline-v1', 'environment': environment(), 'command':
              ['python3', '-B', 'tools/verify_baseline.py', *sys.argv[1:]], 'checks': [], 'measurements': [],
              'workload': {'records': RECORDS, 'concurrency': 2, 'warmup': 1, 'repetitions': 3, 'seed': SEED,
                           'rows': ROWS, 'cols': COLS, 'frames_per_recording': FRAMES,
                           'recordings_per_worker': list(GROUPS)}, 'rounds': [], 'build_and_test': [],
              'rss_scope': 'wait4 lifecycle ru_maxrss, maximum single measured workload PID in KiB'}
    status = 0
    with tempfile.TemporaryDirectory(prefix='tus-baseline-') as temporary:
        workspace = Path(temporary)
        try:
            module = Path(terminal_update_stream.__file__).resolve()
            require(module.is_relative_to(ROOT / 'terminal_update_stream'), 'unexpected production import')
            report['import_path'] = str(module)
            sources = [path for folder in ('terminal_update_stream', 'tests', 'tools')
                       for path in (ROOT / folder).glob('*.py')]
            report['source_sha256'] = {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest()
                                       for path in sorted(sources)}
            for source in sources:
                path = workspace / source.relative_to(ROOT)
                path.parent.mkdir(exist_ok=True)
                shutil.copyfile(source, path)
            commands = [[PYTHON, '-B', '-m', 'compileall', '-q', 'terminal_update_stream', 'tests', 'tools'],
                        [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v']]
            for command in commands:
                log = run_logged(command, workspace, deadline)
                report['build_and_test'].append(log)
                sys.stdout.write(log['stdout'])
                sys.stderr.write(log['stderr'])
                require(log['exit_status'] == 0, f'failed command: {command}')
            report['checks'].extend({'name': name, 'passed': True} for name in (
                'offline compilation and all unit tests', 'golden bytes and independent matrix replay',
                'invalid streams, bounds, EOF and session reset', 'short I/O and atomic publication',
                'real encode and decode SIGKILL, lock contention, prior output and recovery',
                'sealed archive locate, damage locality and publication recovery'))
            for index in range(4):
                folder = workspace / f'round-{index}'
                folder.mkdir()
                inputs = prepare(folder)
                recorded = report['workload'].setdefault('inputs', inputs)
                require(inputs == recorded, 'workload inputs changed across repeats')
                try:
                    run_round(folder, deadline, inputs)
                finally:
                    path = folder / 'round.json'
                    if path.exists():
                        report['rounds'].append({'warmup': index == 0, **json.loads(path.read_text())})
            measured = report['rounds'][1:]
            require(len(measured) == 3 and sum(len(item['workers']) for item in measured) == 6,
                    'missing measured workers')
            report['checks'].append({'name': 'two workers per round, full snapshot and SCROLL validation', 'passed': True})
            report['measurements'] = [
                {'name': 'throughput', 'value': statistics.median(item['throughput'] for item in measured),
                 'unit': 'frames/s'},
                {'name': 'peak_rss', 'value': max(worker['peak_rss_kib'] for item in measured
                                                 for worker in item['workers']), 'unit': 'KiB'},
            ]
        except Exception:
            report['failure'] = traceback.format_exc()
            status = 1
    if args.report_dir:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        path = args.report_dir / 'report.json'
        dump(path, report)
        (args.report_dir / 'report.sha256').write_text(sha256(path.read_bytes()).hexdigest() + '  report.json\n')
    print(json.dumps(report, ensure_ascii=False, allow_nan=False), flush=True)
    return status


if __name__ == '__main__':
    sys.exit(main())
