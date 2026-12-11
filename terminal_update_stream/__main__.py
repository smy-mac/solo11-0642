"""Command line for conversion, verification and window export."""
import argparse
import json
import os
import re
import select
import sys

from . import Decoder, StreamError
from .export import Rect
from .files import convert, export_convert, open_input, pump, write_all


def test_barrier():
    """Opt-in inherited-FD handshake with a finite wait before publication."""
    notify, release = (int(part) for part in os.environ['TUS_TEST_BARRIER'].split(','))
    write_all(lambda data: os.write(notify, data), b'R')
    if not select.select([release], [], [], 15)[0] or os.read(release, 1) != b'G':
        raise StreamError('publication_barrier')


def build_parser():
    parser = argparse.ArgumentParser(prog='terminal_update_stream')
    commands = parser.add_subparsers(dest='mode', required=True)
    for mode in ('encode', 'decode', 'verify'):
        command = commands.add_parser(mode)
        command.add_argument('input')
        if mode != 'verify':
            command.add_argument('-o', '--output', required=True)

    export = commands.add_parser(
        'export',
        help='publish a standard TUS1 containing only a rectangular window')
    export.add_argument('input', help='source TUS1 path, or - for stdin')
    export.add_argument(
        'rect_pos', nargs='*', metavar='RECT',
        help='four integers TOP LEFT HEIGHT WIDTH, or one TOP,LEFT,HEIGHT,WIDTH token')
    export.add_argument('-o', '--output', required=True, help='destination TUS1 path')
    export.add_argument('--rect', '--window', dest='rect_opt', nargs='+',
                        metavar='RECT',
                        help='rectangle as TOP,LEFT,HEIGHT,WIDTH or four integers')
    export.add_argument('--top', type=int, default=None)
    export.add_argument('--left', type=int, default=None)
    export.add_argument('--height', type=int, default=None)
    export.add_argument('--width', type=int, default=None)
    return parser


def parse_rect(args):
    """Resolve the rectangle from any supported CLI spelling.

    Semantic validation against the source dimensions happens later, once the
    TUS1 header has been read; syntax/shape problems are stream-style errors
    with the existing JSON envelope and exit code 1.
    """
    if all(value is not None for value in (args.top, args.left, args.height, args.width)):
        return Rect(args.top, args.left, args.height, args.width)
    tokens = list(args.rect_pos or [])
    if args.rect_opt:
        tokens.extend(args.rect_opt)
    values = []
    for token in tokens:
        for part in re.split(r'[,;:|\s]+', str(token).strip()):
            if part:
                values.append(part)
    if len(values) != 4:
        raise StreamError('rectangle')
    try:
        top, left, height, width = (int(value, 10) for value in values)
    except (TypeError, ValueError):
        raise StreamError('rectangle') from None
    return Rect(top, left, height, width)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with open_input(args.input) as source:
            if args.mode == 'verify':
                result = pump(source, Decoder())
            elif args.mode == 'export':
                rect = parse_rect(args)
                barrier = test_barrier if 'TUS_TEST_BARRIER' in os.environ else None
                result = export_convert(source, args.output, rect, before_replace=barrier)
            else:
                barrier = test_barrier if 'TUS_TEST_BARRIER' in os.environ else None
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
