"""Command line for conversion and verification."""
import argparse
import json
import os
import select
import sys

from . import Decoder, StreamError
from .files import convert, open_input, pump, write_all


def test_barrier():
    """Opt-in inherited-FD handshake with a finite wait before publication."""
    notify, release = (int(part) for part in os.environ['TUS_TEST_BARRIER'].split(','))
    write_all(lambda data: os.write(notify, data), b'R')
    if not select.select([release], [], [], 15)[0] or os.read(release, 1) != b'G':
        raise StreamError('publication_barrier')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='terminal_update_stream')
    commands = parser.add_subparsers(dest='mode', required=True)
    for mode in ('encode', 'decode', 'verify'):
        command = commands.add_parser(mode)
        command.add_argument('input')
        if mode != 'verify':
            command.add_argument('-o', '--output', required=True)
        if mode == 'encode':
            command.add_argument('--compact', action='store_true',
                                 help='smaller deterministic frames (same TUS1 format)')
    args = parser.parse_args(argv)
    try:
        with open_input(args.input) as source:
            if args.mode == 'verify':
                result = pump(source, Decoder())
            else:
                barrier = test_barrier if 'TUS_TEST_BARRIER' in os.environ else None
                encoding = 'compact' if getattr(args, 'compact', False) else 'default'
                result = convert(source, args.output, args.mode, before_replace=barrier,
                                 encoding=encoding)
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
