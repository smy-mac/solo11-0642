"""Offline window export: crop a validated TUS1 to a shared rectangle.

The exporter drives the ordinary v1 :class:`~terminal_update_stream.stream.Decoder`
so every source frame (including commands and TLV comments that only touch
cells outside the window) goes through the same CRC, identity, command and
limit checks as ``verify``.  Each delivered source screen is cropped to the
requested rectangle and re-encoded with a deterministic window planner.

Only one source grid, one previous window screen and bounded parser/frame
buffers are retained; the whole recording is never accumulated.
"""
from dataclasses import dataclass
from hashlib import sha256
from struct import pack
from zlib import crc32

from .protocol import (
    BLOCK, DEFAULT, MAX_PAYLOAD, BLANK, Screen, StreamError, header, scroll,
    execute,
)
from .stream import Decoder


@dataclass(frozen=True, slots=True)
class Rect:
    """Zero-based window: ``top``/``left`` origin and positive size."""

    top: int
    left: int
    height: int
    width: int

    @classmethod
    def coerce(cls, value):
        if isinstance(value, Rect):
            return value
        if isinstance(value, str):
            import re
            parts = [part for part in re.split(r'[,;:|\s]+', value.strip()) if part]
            if len(parts) != 4:
                raise StreamError('rectangle')
            try:
                return cls(*(int(part, 10) for part in parts))
            except ValueError:
                raise StreamError('rectangle') from None
        if isinstance(value, (tuple, list)) and len(value) == 4:
            try:
                return cls(*(int(part) for part in value))
            except (TypeError, ValueError):
                raise StreamError('rectangle') from None
        raise StreamError('rectangle')

    def validate(self, rows, cols):
        if not (isinstance(self.top, int) and isinstance(self.left, int)
                and isinstance(self.height, int) and isinstance(self.width, int)):
            raise StreamError('rectangle')
        if self.top < 0 or self.left < 0:
            raise StreamError('rectangle')
        if self.height <= 0 or self.width <= 0:
            raise StreamError('rectangle')
        if self.top >= rows or self.left >= cols:
            raise StreamError('rectangle')
        if self.height > rows - self.top or self.width > cols - self.left:
            raise StreamError('rectangle')
        return self

    @property
    def bottom(self):
        return self.top + self.height

    @property
    def right(self):
        return self.left + self.width


def crop_screen(screen, rect):
    """Return the window screen with the mandated cursor/pen rule."""
    rect.validate(screen.rows, screen.cols)
    inside = (rect.top <= screen.row < rect.bottom and
              rect.left <= screen.col < rect.right)
    cells = tuple(
        screen.cells[r * screen.cols + c]
        for r in range(rect.top, rect.bottom)
        for c in range(rect.left, rect.right)
    )
    if inside:
        return Screen(rect.height, rect.width, cells,
                      screen.row - rect.top, screen.col - rect.left, screen.pen)
    return Screen(rect.height, rect.width, cells, 0, 0, DEFAULT)


def _patch_candidate(previous, target, delta):
    """Plan one frame after a full-window scroll candidate ``delta``."""
    rows, cols = previous.rows, previous.cols
    old = list(previous.cells)
    row, col, pen = previous.row, previous.col, previous.pen
    output = bytearray()
    if delta:
        scroll(old, cols, 0, rows, delta)
        output.extend(pack('<BHHh', 5, 0, rows, delta))
    for r in range(rows):
        start = r * cols
        c = 0
        while c < cols:
            index = start + c
            cell = target.cells[index]
            if old[index] == cell:
                c += 1
                continue
            stop = c + 1
            if cell == BLANK:
                while stop < cols and target.cells[start + stop] == BLANK:
                    stop += 1
                output.extend(pack('<BHHHH', 4, r, c, 1, stop - c))
            else:
                color = cell[1]
                while stop < cols:
                    i = start + stop
                    other = target.cells[i]
                    if other == BLANK or old[i] == other or other[1] != color:
                        break
                    stop += 1
                if (row, col) != (r, c):
                    output.extend(pack('<BHH', 1, r, c))
                if pen != color:
                    output.extend(bytes((2, *color)))
                data = ''.join(char for char, _ in
                              target.cells[index:start + stop]).encode('utf-8')
                output.extend(pack('<BHH', 3, stop - c, len(data)))
                output.extend(data)
                row, col, pen = r, min(stop, cols - 1), color
            c = stop
    if (row, col) != (target.row, target.col):
        output.extend(pack('<BHH', 1, target.row, target.col))
    if pen != target.pen:
        output.extend(bytes((2, *target.pen)))
    return bytes(output)


def plan_window(previous, target):
    """Deterministically choose the shortest legal v1 payload for a window.

    Besides the no-scroll patch the planner tries every legal full-window
    scroll shift (``0 < |delta| < height``), ordered by increasing magnitude
    with upward shifts first.  Ties keep the first candidate, so identical
    window snapshots always yield identical bytes.
    """
    candidates = [_patch_candidate(previous, target, 0)]
    if previous.rows > 1:
        for magnitude in range(1, previous.rows):
            candidates.append(_patch_candidate(previous, target, -magnitude))
            candidates.append(_patch_candidate(previous, target, magnitude))
    return min(candidates, key=len)


class Exporter(Decoder):
    """Validate a source TUS1 and stream the cropped window TUS1 to ``sink``.

    ``sink`` receives output byte blocks of at most :data:`BLOCK` bytes.
    The session's own receiver is the per-source-screen handler; source parsing
    and validation are inherited unchanged from :class:`Decoder`.
    """

    def __init__(self, rect, sink):
        self.rect = Rect.coerce(rect)
        self._sink = sink
        self._out_wire_hash = None
        self._out_raw_hash = None
        self._out_identity = None
        self._out_previous = None
        self._out_frames = 0
        self._out_totals = (0, 0)
        super().__init__(self._on_source_screen)

    def _emit(self, data):
        for at in range(0, len(data), BLOCK):
            self._sink(data[at:at + BLOCK])

    def _begin_window(self, rows, cols):
        self.rect.validate(rows, cols)
        window_header = header(b'TUS1', self.rect.height, self.rect.width)
        self._out_wire_hash = sha256()
        self._out_wire_hash.update(window_header)
        self._out_raw_hash = sha256()
        self._out_raw_hash.update(header(b'TUR1', self.rect.height, self.rect.width))
        initial = Screen(self.rect.height, self.rect.width,
                         (BLANK,) * (self.rect.height * self.rect.width))
        self._out_identity = initial.identity()
        self._out_previous = initial
        self._out_frames = 0
        self._out_totals = (0, 0)
        self._emit(window_header)

    def _start(self, magic):
        rows, cols = yield from super()._start(magic)
        self._begin_window(rows, cols)
        return rows, cols

    def _publish_frame(self, window):
        payload = plan_window(self._out_previous, window)
        if len(payload) > MAX_PAYLOAD:
            self._fail('payload_limit')
        # Re-execute against the previous window state to charge the output
        # stream against the same v1 command/write limits and to sanity-check
        # the planner before bytes are published to the stage.
        checked, totals = execute(self._out_previous, payload, 0, self._out_totals)
        if (checked.cells != window.cells or
                (checked.row, checked.col, checked.pen) !=
                (window.row, window.col, window.pen)):
            self._fail('readback')
        self._out_totals = totals
        frame = (b'F' + pack('<I', self._out_frames) + self._out_identity +
                 pack('<I', len(payload)) + payload)
        frame += pack('<I', crc32(frame))
        self._emit(frame)
        self._out_wire_hash.update(frame)
        body = window.body()
        self._out_raw_hash.update(body)
        self._out_identity = window.identity(body)
        self._out_previous = window
        self._out_frames += 1

    def _on_source_screen(self, screen):
        try:
            self._publish_frame(crop_screen(screen, self.rect))
        except StreamError as exc:
            self._fail(exc.code, exc.offset)
        except OSError:
            self._fail('io', self.offset)

    def finish(self):
        # Completes and validates the SOURCE stream (tail checksum and EOF
        # accounting are driven by the caller's EOF read).
        super().finish()
        tail = b'E' + pack('<I', self._out_frames) + self._out_identity
        self._out_wire_hash.update(tail)
        self._emit(tail + self._out_wire_hash.digest())
        return {
            'frames': self._out_frames,
            'final_screen_sha256': self._out_identity.hex(),
            'raw_sha256': self._out_raw_hash.hexdigest(),
        }


def export(input_path, output_path, rect, *, sizes=None, before_replace=None):
    """Path-based entry point: validate a source TUS1 and publish the window.

    ``rect`` accepts a :class:`Rect`, a ``(top, left, height, width)``
    sequence, or a ``'top,left,height,width'`` string.
    """
    from .files import export_convert, open_input

    with open_input(input_path) as source:
        return export_convert(source, output_path, rect,
                              sizes=sizes, before_replace=before_replace)


# Descriptive alias for callers that prefer the verb in the function name.
export_file = export
