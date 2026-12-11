"""Command line for conversion and verification."""
import argparse
import json
import os
import select
import sys

from . import Decoder, StreamError
from .files import convert, open_input, pump, write_all
from .reverse import convert_reverse


def test_barrier():
    """Opt-in inherited-FD handshake with a finite wait before publication."""
    notify, release = (int(part) for part in os.environ['TUS_TEST_BARRIER'].split(','))
    write_all(lambda data: os.write(notify, data), b'R')
    if not select.select([release], [], [], 15)[0] or os.read(release, 1) != b'G':
        raise StreamError('publication_barrier')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='terminal_update_stream')
    commands = parser.add_subparsers(dest='mode', required=True)
    for mode in ('encode', 'decode', 'verify', 'reverse'):
        command = commands.add_parser(
            mode, aliases=('rewind', 'invert') if mode == 'reverse' else (),
            help='publish a TUS1 with decoded snapshots in reverse order' if mode == 'reverse' else None)
        command.add_argument('input')
        if mode != 'verify':
            command.add_argument('-o', '--output', required=True)
    args = parser.parse_args(argv)
    mode = 'reverse' if args.mode in ('reverse', 'rewind', 'invert') else args.mode
    try:
        with open_input(args.input) as source:
            if mode == 'verify':
                result = pump(source, Decoder())
            elif mode == 'reverse':
                barrier = test_barrier if 'TUS_TEST_BARRIER' in os.environ else None
                result = convert_reverse(source, args.output, before_replace=barrier)
            else:
                barrier = test_barrier if 'TUS_TEST_BARRIER' in os.environ else None
                result = convert(source, args.output, mode, before_replace=barrier)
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
