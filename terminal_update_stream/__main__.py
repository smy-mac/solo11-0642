"""Command line for conversion, verification, sealing and replay."""
import argparse
import json
import os
import select
import sys

from . import ArchivedRecording, Decoder, StreamError
from .files import convert, open_input, pump, seal, write_all


def test_barrier():
    """Opt-in inherited-FD handshake with a finite wait before publication."""
    notify, release = (int(part) for part in os.environ['TUS_TEST_BARRIER'].split(','))
    write_all(lambda data: os.write(notify, data), b'R')
    if not select.select([release], [], [], 15)[0] or os.read(release, 1) != b'G':
        raise StreamError('publication_barrier')


def write_replay(recording, frame, dest):
    """Locate one frame, then stream it and its successors as canonical TUR1."""
    screen = recording.locate(frame)
    write_all(dest.write, b'TUR1' + screen.rows.to_bytes(2, 'little')
              + screen.cols.to_bytes(2, 'little'))
    count = 0
    while screen is not None:
        write_all(dest.write, screen.body())
        count += 1
        screen = recording.step()
    return {'frames': count, 'start': frame, 'end': frame + count - 1,
            'rows': recording.rows, 'cols': recording.cols}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='terminal_update_stream')
    commands = parser.add_subparsers(dest='mode', required=True)
    for mode in ('encode', 'decode', 'verify'):
        command = commands.add_parser(mode)
        command.add_argument('input')
        if mode != 'verify':
            command.add_argument('-o', '--output', required=True)
    seal_command = commands.add_parser('seal')
    seal_command.add_argument('input')
    seal_command.add_argument('-o', '--output', required=True)
    replay_command = commands.add_parser('replay')
    replay_command.add_argument('input')
    replay_command.add_argument('--frame', type=int, required=True)
    replay_command.add_argument('-o', '--output')
    args = parser.parse_args(argv)
    try:
        if args.mode == 'replay':
            with ArchivedRecording(args.input) as recording:
                if args.output is None:
                    result = write_replay(recording, args.frame,
                                          open(sys.stdout.fileno(), 'wb', buffering=0,
                                               closefd=False))
                else:
                    with open(args.output, 'wb', buffering=0) as dest:
                        result = write_replay(recording, args.frame, dest)
        else:
            with open_input(args.input) as source:
                barrier = test_barrier if 'TUS_TEST_BARRIER' in os.environ else None
                if args.mode == 'seal':
                    result = seal(source, args.output, before_replace=barrier)
                elif args.mode == 'verify':
                    result = pump(source, Decoder())
                else:
                    result = convert(source, args.output, args.mode, before_replace=barrier)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, StreamError) as exc:
        error = {'error': exc.code if isinstance(exc, StreamError) else 'io'}
        if isinstance(exc, StreamError) and exc.offset is not None:
            error['offset'] = exc.offset
        print(json.dumps(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
