"""Synchronous incremental sessions. Each parser requests one bounded field."""
from hashlib import sha256
from struct import pack
from zlib import crc32

from .compact import CompactState, plan_frame
from .protocol import (
    BLANK, BLOCK, MAX_BYTES, MAX_FRAMES, MAX_PAYLOAD, Screen, StreamError,
    attr, execute, header, plan, text, u16, u32,
)


class Session:
    def __init__(self, receiver=None, *, encoding='default'):
        if encoding not in ('default', 'compact'):
            raise ValueError('expected default or compact encoding')
        self._encoding = encoding
        self._busy = False
        self.reset(receiver)

    def _fail(self, code, offset=None):
        if self.error is None:
            self.error = StreamError(code, offset)
        raise StreamError(self.error.code, self.error.offset)

    def reset(self, receiver=None):
        if self._busy:
            self._fail('reentry', self.offset)
        self.receiver = receiver
        self.error = None
        self.screen = None
        self.frames = self.offset = self.output_bytes = 0
        self.totals = (0, 0)
        self._raw_hash = sha256()
        self._wire_hash = sha256()
        self._identity = None
        self._buffer = bytearray()
        self._parser = self._parse()
        self._need, self._eof_ok = next(self._parser)
        self._done = self._finished = False
        self._compact = None

    def _start(self, magic):
        prefix = yield 4, False
        if prefix != magic:
            self._fail('magic', 0)
        dimensions = yield 4, False
        rows, cols = u16(dimensions), u16(dimensions, 2)
        if not 1 <= rows <= 128:
            self._fail('dimensions', 4)
        if not 1 <= cols <= 128 or rows * cols > 4096:
            self._fail('dimensions', 6)
        self.screen = Screen(rows, cols, (BLANK,) * (rows * cols))
        self._raw_hash.update(header(b'TUR1', rows, cols))
        self._identity = self.screen.identity()
        self._wire_hash.update(header(b'TUS1', rows, cols))
        return rows, cols

    def _deliver(self, value):
        if self.receiver is not None:
            try:
                self.receiver(value)
            except BaseException:
                if self.error is None:
                    self.error = StreamError('receiver', self.offset)
                raise StreamError(self.error.code, self.error.offset)
            if self.error is not None:
                raise StreamError(self.error.code, self.error.offset)

    def _reserve(self, size, offset):
        if size > MAX_BYTES - self.output_bytes:
            self._fail('output_limit', offset)
        self.output_bytes += size

    def _commit(self, screen, body, identity, totals):
        self.screen, self._identity, self.totals = screen, identity, totals
        self._raw_hash.update(body)
        self.frames += 1

    def _advance(self, value):
        try:
            self._need, self._eof_ok = self._parser.send(value)
        except StopIteration:
            self._done = True

    def _enter(self):
        if self._busy:
            self._fail('reentry', self.offset)
        if self.error is not None:
            raise StreamError(self.error.code, self.error.offset)
        if self._finished:
            self._fail('finished', self.offset)
        self._busy = True

    def feed(self, data):
        self._enter()
        try:
            view = memoryview(data).cast('B')
            at = 0
            while at < len(view):
                if self._done:
                    self._fail('trailing', self.offset)
                available = MAX_BYTES - self.offset
                if not available:
                    self._fail('input_limit', self.offset)
                take = min(self._need - len(self._buffer), len(view) - at, available, BLOCK)
                self._buffer.extend(view[at:at + take])
                self.offset += take
                at += take
                if len(self._buffer) == self._need:
                    field = bytes(self._buffer)
                    self._buffer.clear()
                    self._advance(field)
        except BaseException as exc:
            if self.error is None:
                self.error = (StreamError(exc.code, exc.offset) if isinstance(exc, StreamError)
                              else StreamError('input', self.offset))
            raise StreamError(self.error.code, self.error.offset)
        finally:
            self._busy = False

    def finish(self):
        self._enter()
        try:
            if not self._done:
                if not self._eof_ok or self._buffer:
                    self._fail('truncated', self.offset)
                self._advance(None)
            self._finished = True
            return {'frames': self.frames, 'final_screen_sha256': self._identity.hex(),
                    'raw_sha256': self._raw_hash.hexdigest()}
        except BaseException as exc:
            if self.error is None:
                self.error = (StreamError(exc.code, exc.offset) if isinstance(exc, StreamError)
                              else StreamError('input', self.offset))
            raise StreamError(self.error.code, self.error.offset)
        finally:
            self._busy = False


class Decoder(Session):
    """Receiver gets one immutable Screen per validated frame, synchronously."""

    def _parse(self):
        rows, cols = yield from self._start(b'TUS1')
        self._reserve(8, 0)
        while True:
            start = self.offset
            tag = yield 1, False
            if tag == b'E':
                count = yield 4, False
                if u32(count) != self.frames:
                    self._fail('tail_count', start + 1)
                identity = yield 32, False
                if identity != self._identity:
                    self._fail('tail_screen', start + 5)
                digest = yield 32, False
                self._wire_hash.update(tag + count + identity)
                if digest != self._wire_hash.digest():
                    self._fail('tail_digest', start + 37)
                return
            if tag != b'F':
                self._fail('tag', start)
            if self.frames >= MAX_FRAMES:
                self._fail('frame_limit', start)
            seq = yield 4, False
            if u32(seq) != self.frames:
                self._fail('sequence', start + 1)
            before = yield 32, False
            length_field = yield 4, False
            length = u32(length_field)
            if length > MAX_PAYLOAD or length + 4 > MAX_BYTES - self.offset:
                self._fail('payload_limit', start + 37)
            minimum = 7 + rows * cols * 5
            if minimum > MAX_BYTES - self.output_bytes:
                self._fail('output_limit', start)
            payload = (yield length, False) if length else b''
            check = yield 4, False
            frame_header = tag + seq + before + length_field
            if crc32(payload, crc32(frame_header)) != u32(check):
                self._fail('crc', start + 41 + length)
            if before != self._identity:
                self._fail('previous_screen', start + 5)
            screen, totals = execute(self.screen, payload, start + 41, self.totals)
            # Size is exact before materializing the next raw snapshot.
            self._reserve(minimum + sum(char > '~' for char, _ in screen.cells), start)
            body = screen.body()
            identity = screen.identity(body)
            self._deliver(screen)
            self._commit(screen, body, identity, totals)
            self._wire_hash.update(frame_header)
            self._wire_hash.update(payload)
            self._wire_hash.update(check)
            del payload


class RawReader(Session):
    """Validate canonical raw snapshots and summarize them without encoding."""

    def _begin(self, rows, cols):
        pass

    def _end(self):
        pass

    def _snapshot(self, screen, start):
        self._deliver(screen)
        return self.totals

    def _parse(self):
        rows, cols = yield from self._start(b'TUR1')
        self._begin(rows, cols)
        while True:
            start = self.offset
            first = yield 1, True
            if first is None:
                self._end()
                return
            if self.frames >= MAX_FRAMES:
                self._fail('frame_limit', start)
            coordinates = first + (yield 3, False)
            row, col = u16(coordinates), u16(coordinates, 2)
            if row >= rows or col >= cols:
                self._fail('coordinate', start + (2 if row < rows else 0))
            pen = attr((yield 3, False), start + 4)
            cells = []
            for _ in range(rows * cols):
                at = self.offset
                length = (yield 1, False)[0]
                if length not in (1, 2):
                    self._fail('cell_length', at)
                char = text((yield length, False), 1, at + 1)
                color = attr((yield 3, False), at + 1 + length)
                cells.append((char, color))
            screen = Screen(rows, cols, tuple(cells), row, col, pen)
            body = screen.body()
            identity = screen.identity(body)
            totals = self._snapshot(screen, start)
            self._commit(screen, body, identity, totals)


class Encoder(RawReader):
    """Receiver gets the TUS1 bytes in blocks of at most 16 KiB."""

    def _emit(self, data):
        for at in range(0, len(data), BLOCK):
            self._deliver(data[at:at + BLOCK])

    def _begin(self, rows, cols):
        self._reserve(8 + 69, 0)
        self._emit(header(b'TUS1', rows, cols))
        if self._encoding == 'compact':
            self._compact = CompactState()

    def _end(self):
        tail = b'E' + pack('<I', self.frames) + self._identity
        self._wire_hash.update(tail)
        self._emit(tail + self._wire_hash.digest())

    def _snapshot(self, screen, start):
        payload = plan(self.screen, screen)
        if self._encoding == 'compact':
            payload = plan_frame(self.screen, screen, payload, self._compact)
        if len(payload) > MAX_PAYLOAD:
            self._fail('payload_limit', start)
        self._reserve(45 + len(payload), start)
        try:
            _, totals = execute(self.screen, payload, 0, self.totals)
        except StreamError as exc:
            self._fail(exc.code, start)
        frame = b'F' + pack('<I', self.frames) + self._identity + pack('<I', len(payload)) + payload
        frame += pack('<I', crc32(frame))
        self._emit(frame)
        self._wire_hash.update(frame)
        return totals
