"""Interleaved, bounded relay of independent v1 streams over one byte stream.

Wire form (mux v1)::

    b'MUX1'  u8 slot_count  u8 slot_id * slot_count
    segment*                                   at least one segment
    b'Z'  bytes[32]                            trailer, then immediately EOF

The header declares every slot up front.  A segment is a *chunk* of one
recording::

    b'\\x01' u8 slot u8 flags u16 rows u16 cols u32 length
    bytes[length]
    u32 crc32(all preceding segment bytes)

``flags`` bit 0 means "this chunk ends the recording"; all other bits must be
zero.  A recording is split into consecutive chunks for its slot, and chunks
of different slots may be interleaved arbitrarily.  The payload is a byte-exact
slice of the recorded TUS1 stream, so legal comments and non-canonical command
encodings are preserved verbatim.  A recording whose source produced no bytes
is one zero-length final chunk whose ``rows``/``cols`` give the blank initial
screen.  A zero-length chunk that is not final is invalid.

The trailer digest is ``sha256`` of the mux header and every complete segment
before ``b'Z'``.  A chunk becomes usable only once its payload CRC matches, so
the trailer digest is an end-to-end integrity check rather than a delivery
gate.  The trailer must be followed immediately by EOF.

Both ends are single-pass and keep only bounded current work: one TUS1 field
buffer or one chunk payload (at most 16369 bytes) per slot plus fixed header,
trailer and scratch state.  Neither end buffers a whole recording, retains
screen history or uses disk spooling.  Every writer request is at most 16 KiB.

Callers of :class:`Sender` supply each slot's TUS1 source bytes with
:meth:`Sender.feed` (arbitrary split) and announce the true end of that source
with :meth:`Sender.end`.  ``feed`` returns how many leading bytes it accepted;
the rest must be retried.  While the output refuses progress ``step`` returns
0, ``feed`` accepts nothing and :meth:`Sender.staged` shows the bounded bytes
already accepted but not yet written.

Receivers of :class:`Receiver` get immutable ``Screen`` objects per slot in
frame order and an ``on_result(slot, result)`` callback the instant a
recording ends, without waiting for the other slot or for stream EOF.

Chunk-layer error categories: ``relay_magic``, ``relay_header``,
``relay_tag``, ``relay_length``, ``relay_slot``, ``relay_crc`` (a recording
error, not fatal), ``relay_truncated``, ``relay_trailing``, ``relay_digest``,
``relay_incomplete``.  Recording errors passed to ``on_result`` carry the v1
category and a zero-based byte offset counted from that recording's own stream
head.  A bad recording is never reported as successful; because its payload
CRC (or an inner v1 check) failed, the slot resumes from the v1 blank initial
state with an independent v1 budget on the next chunk.
"""
from collections import deque
from hashlib import sha256
from struct import pack, unpack_from
from zlib import crc32

from .protocol import BLANK, BLOCK, Screen, StreamError, header
from .stream import Decoder

MAGIC = b'MUX1'
END = b'Z'
CHUNK = 0x01
CHUNK_HEAD = 11                      # tag, slot, flags, rows, cols, length
CHUNK_CRC = 4
MAX_PAYLOAD = BLOCK - CHUNK_HEAD - CHUNK_CRC   # 16369; whole chunk <= 16 KiB
LAST = 0x01
DIGEST_BYTES = 32
# Bound on finished-but-unwritten bytes per slot.  Once a slot reaches it,
# ``feed`` accepts nothing, so a stalled writer cannot accumulate recording
# bytes beyond this fixed window (two chunks plus one staging buffer).
MAX_QUEUED = 2 * BLOCK + MAX_PAYLOAD


def _header(slots):
    return MAGIC + bytes((len(slots),)) + bytes(slots)


class _Out:
    """Sender bytes queued for one slot plus bounded staging information."""

    __slots__ = ('slot', 'staged', 'out', 'cur', 'pos', 'open', 'chunks',
                 'rows', 'cols', 'accepted', 'recordings')

    def __init__(self, slot):
        self.slot = slot
        self.staged = bytearray()   # accepted payload bytes not yet in a chunk
        self.out = deque()          # complete segments not yet written
        self.cur = b''              # segment currently being written
        self.pos = 0
        self.open = False           # a recording is accepting source bytes
        self.chunks = 0
        self.rows = self.cols = None
        self.accepted = 0
        self.recordings = 0

    def queued(self):
        return len(self.cur) - self.pos + sum(len(part) for part in self.out)

    def pending(self):
        return self.queued() + len(self.staged)

    def has_work(self):
        return self.pos < len(self.cur) or bool(self.out)


class Sender:
    """Mux bounded TUS1 source bytes from several slots onto one writer.

    ``write(data)`` is called with at most 16 KiB and returns the number of
    leading bytes accepted (0 when the output temporarily refuses progress).
    """

    def __init__(self, write, slots):
        slots = list(slots)
        if not slots or len(slots) > 255 or len(set(slots)) != len(slots):
            raise ValueError('slots must be 1..255 unique ids in 0..255')
        for slot in slots:
            if not 0 <= slot < 256:
                raise ValueError('slot must be in 0..255')
        self._write = write
        self._slots = {slot: _Out(slot) for slot in slots}
        self._order = sorted(slots)
        self._next = 0
        self._head = memoryview(_header(slots))
        self._head_pos = 0
        self._hash = sha256()
        self._hash.update(self._head)
        self._stalled = False
        self._trailer = None
        self._trailer_pos = 0
        self._closing = False
        self.error = None
        self.bytes_sent = 0
        self.records = 0
        self.finished = False
        self._busy = False

    # -- caller side -----------------------------------------------------
    def wanted(self, slot):
        """Bytes :meth:`feed` will accept for ``slot`` right now."""
        state = self._check(slot)
        if self.finished or not state.open or self._stalled:
            return 0
        if state.queued() >= MAX_QUEUED:
            return 0
        return MAX_PAYLOAD - len(state.staged)

    def begin(self, slot, rows=None, cols=None):
        """Open a fresh recording for ``slot`` (``rows``/``cols`` for empties).

        A new recording starts from the v1 blank initial state with an
        independent v1 budget.  Calling ``begin`` on an already-open slot is a
        protocol error; ``feed`` also opens a recording implicitly.
        """
        state = self._check(slot)
        if self.finished or self._closing:
            raise StreamError('finished')
        if state.open:
            raise StreamError('source_open', state.accepted)
        state.open = True
        state.rows, state.cols = rows, cols
        state.recordings += 1

    def feed(self, slot, data):
        """Accept leading TUS1 source bytes for ``slot``; returns the count.

        Any remainder was not accepted and must be offered again after the
        sender can advance.  A full staging area is flushed as a non-final
        chunk before more bytes are taken.  Feeding an idle slot implicitly
        begins its next recording.
        """
        state = self._check(slot)
        if self.finished or self._closing:
            raise StreamError('finished')
        if not state.open:
            self.begin(slot)
        if self._stalled:
            return 0
        view = memoryview(data).cast('B')
        while len(state.staged) == MAX_PAYLOAD:
            if state.queued() >= MAX_QUEUED:
                return 0
            self._flush(state, False)
        room = MAX_PAYLOAD - len(state.staged)
        take = min(room, len(view))
        if take <= 0:
            return 0
        if state.rows is None and len(state.staged) < 8:
            head = bytes(state.staged) + bytes(view[:max(take, 8 - len(state.staged))])
            if len(head) >= 8 and head[:4] == b'TUS1':
                state.rows, state.cols = int.from_bytes(head[4:6], 'little'), \
                    int.from_bytes(head[6:8], 'little')
        state.staged.extend(view[:take])
        state.accepted += take
        return take

    def end(self, slot):
        """Declare the true end of ``slot``'s current recording.

        Queues the final chunk and closes the recording; the slot may then
        ``begin``/``feed`` its next recording, which restarts from the v1
        blank initial state.  ``rows``/``cols`` for a zero-byte recording come
        from :meth:`begin`.
        """
        state = self._check(slot)
        if self.finished or self._closing:
            raise StreamError('finished')
        if not state.open:
            raise StreamError('source_closed', state.accepted)
        if state.rows is None:
            state.rows = state.cols = 1
        self._flush(state, True)
        state.open = False

    def staged(self, slot):
        """Accepted source bytes for ``slot`` not yet placed in an output chunk."""
        return len(self._check(slot).staged)

    def accepted(self, slot):
        """Total source bytes :meth:`feed` has accepted for ``slot``."""
        return self._check(slot).accepted

    def done(self, slot):
        """True when no bytes for ``slot`` remain unwritten."""
        state = self._check(slot)
        return not state.open and not state.staged and not state.queued()

    def close(self):
        """Finish the common stream once every slot is idle.

        Refuses (``source_open``) while a slot still holds an open recording,
        so a caller cannot silently drop an unterminated recording, and
        refuses further ``begin``/``feed`` afterwards.  Drive :meth:`step`
        until :attr:`finished` to emit the trailer.
        """
        if any(state.open for state in self._slots.values()):
            raise StreamError('source_open')
        self._closing = True
        return self.finished

    # -- writer side -----------------------------------------------------
    def step(self, limit=BLOCK):
        """Hand at most ``limit`` bytes to the writer; return the count accepted.

        Returning 0 before :attr:`finished` is the explicit "cannot advance"
        state.  While it holds, :meth:`feed` accepts nothing, so input is
        never accumulated beyond the bounded staging area.
        """
        if self.error is not None:
            raise StreamError(self.error.code, self.error.offset)
        if self.finished:
            return 0
        if self._busy:
            raise StreamError('reentry')
        limit = min(limit, BLOCK)
        if limit <= 0:
            return 0
        self._busy = True
        try:
            if self._head_pos < len(self._head):
                piece = bytes(self._head[self._head_pos:self._head_pos + limit])
                count = self._call_write(piece)
                if not count:
                    return self._stall()
                self._stalled = False
                self._head_pos += count
                self.bytes_sent += count
                return count
            if self._trailer is None and self._pick() is None:
                if not self._closing or any(part.open for part in self._slots.values()):
                    return 0
                self._trailer = END + self._hash.digest()
                self._trailer_pos = 0
            if self._trailer is not None:
                piece = self._trailer[self._trailer_pos:self._trailer_pos + limit]
                count = self._call_write(piece)
                if not count:
                    return self._stall()
                self._stalled = False
                self._trailer_pos += count
                self.bytes_sent += count
                if self._trailer_pos == len(self._trailer):
                    self._trailer = None
                    self._trailer_pos = 0
                    self.finished = True
                return count
            state = self._pick()
            if state is None or not state.has_work():
                return 0
            if not state.cur:
                state.cur, state.pos = state.out.popleft(), 0
            piece = state.cur[state.pos:state.pos + limit]
            count = self._call_write(piece)
            if not count:
                return self._stall()
            self._stalled = False
            self._hash.update(piece[:count])
            self.bytes_sent += count
            state.pos += count
            if state.pos == len(state.cur):
                state.cur, state.pos = b'', 0
                self._next = (self._next + 1) % len(self._order)
            return count
        finally:
            self._busy = False

    def drain(self, limit=BLOCK):
        """Drive :meth:`step` until the mux finishes or the writer stalls."""
        total = 0
        idle = 0
        while not self.finished:
            count = self.step(limit)
            total += count
            if count == 0:
                idle += 1
                # A blocked writer clears only when the caller retries; but a
                # writer that accepts nothing twice in a row did make no
                # progress, so stop rather than spin.
                if idle >= 2:
                    break
            else:
                idle = 0
        return total

    # -- internals -------------------------------------------------------
    def _check(self, slot):
        if self.error is not None:
            raise StreamError(self.error.code, self.error.offset)
        try:
            return self._slots[slot]
        except KeyError:
            raise StreamError('slot', slot) from None

    def _flush(self, state, last):
        payload = bytes(state.staged)
        state.staged.clear()
        head = pack('<BBBHH I', CHUNK, state.slot, LAST if last else 0,
                    state.rows or 1, state.cols or 1, len(payload))
        state.out.append(head + payload + pack('<I', crc32(head + payload)))
        state.chunks += 1
        if last:
            self.records += 1
    def _pick(self):
        # A segment must reach the writer contiguously: once a segment has
        # begun, finish it before starting any other slot's segment.  Slots
        # therefore interleave only at whole-segment boundaries.
        for state in self._slots.values():
            if state.cur and state.pos < len(state.cur):
                return state
        for offset in range(len(self._order)):
            state = self._slots[self._order[(self._next + offset) % len(self._order)]]
            if state.out:
                return state
        return None

    def _stall(self):
        self._stalled = True
        return 0

    def _call_write(self, data):
        try:
            count = self._write(data)
        except StreamError:
            self.error = StreamError('write')
            raise
        except BaseException:
            self.error = StreamError('write')
            raise StreamError('write') from None
        if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= len(data):
            self.error = StreamError('write_progress')
            raise StreamError('write_progress')
        return count


class _Rec:
    """Receiver-side state for one slot's current recording."""

    __slots__ = ('slot', 'decoder', 'rows', 'cols', 'local', 'bad')

    def __init__(self, slot, rows, cols):
        self.slot = slot
        self.decoder = None
        self.rows = rows
        self.cols = cols
        self.local = 0
        self.bad = None


class Receiver:
    """Demultiplex one mux stream into per-slot v1 playback.

    ``receivers`` maps slot id to a callable that receives each immutable
    ``Screen`` of that slot in frame order, exactly as a standalone v1 decoder
    would deliver.  ``on_result(slot, result)`` is called as soon as a
    recording ends: ``result['status']`` is ``'ok'`` (with ``frames``,
    ``final_screen_sha256``, ``raw_sha256``) or ``'error'`` (with ``error`` and
    the zero-based ``offset`` within that recording).  A finished recording is
    reported even while the other slot waits or the common stream stays open.
    """

    def __init__(self, on_result=None, receivers=None):
        self.on_result = on_result
        self.receivers = dict(receivers or {})
        self.results = []
        self.error = None
        self.offset = 0
        self.recordings = 0
        self._buf = bytearray()
        self._need = 4
        self._field = 0
        self._state = 'magic'
        self._hash = sha256()
        self._slots = b''
        self._slot_set = frozenset()
        self._active = {}
        self._chunk = None
        self._done = False
        self._finished = False
        self._busy = False

    # -- public ----------------------------------------------------------
    def feed(self, data):
        """Consume a mux stream fragment of any size; returns bytes taken."""
        if self.error is not None:
            raise StreamError(self.error.code, self.error.offset)
        if self._finished:
            raise StreamError('finished', self.offset)
        if self._busy:
            raise StreamError('reentry', self.offset)
        self._busy = True
        try:
            view = memoryview(data).cast('B')
            at = 0
            while at < len(view):
                if self._done:
                    self._fail('relay_trailing', self.offset)
                take = min(self._need - len(self._buf), len(view) - at)
                self._buf.extend(view[at:at + take])
                at += take
                self.offset += take
                if len(self._buf) == self._need:
                    field = bytes(self._buf)
                    self._buf.clear()
                    self._field = self.offset - len(field)
                    self._advance(field)
            return len(view)
        except StreamError as exc:
            if self.error is None:
                self.error = StreamError(exc.code, exc.offset)
            raise StreamError(self.error.code, self.error.offset)
        except BaseException:
            if self.error is None:
                self.error = StreamError('receiver', self.offset)
            raise StreamError(self.error.code, self.error.offset)
        finally:
            self._busy = False

    def finish(self):
        """Require the trailer and true EOF; return the mux summary."""
        if self.error is not None:
            raise StreamError(self.error.code, self.error.offset)
        if self._finished:
            return self._summary()
        if self._busy:
            raise StreamError('reentry', self.offset)
        self._busy = True
        try:
            if not self._done:
                self._fail('relay_truncated', self.offset)
            if self._active:
                self._fail('relay_incomplete', self.offset)
            self._finished = True
            return self._summary()
        except StreamError as exc:
            if self.error is None:
                self.error = StreamError(exc.code, exc.offset)
            raise StreamError(self.error.code, self.error.offset)
        finally:
            self._busy = False

    # -- parser ----------------------------------------------------------
    def _fail(self, code, offset=None):
        raise StreamError(code, self.offset if offset is None else offset)

    def _advance(self, field):
        state = self._state
        if state == 'magic':
            if field != MAGIC:
                self._fail('relay_magic', self._field)
            self._hash.update(field)
            self._state, self._need = 'count', 1
        elif state == 'count':
            if not 1 <= field[0] <= 255:
                self._fail('relay_header', self._field)
            self._hash.update(field)
            self._slots, self._need, self._state = field[0], field[0], 'slots'
        elif state == 'slots':
            if len(set(field)) != len(field) or len(field) != self._slots:
                self._fail('relay_header', self._field)
            self._slots = field
            self._slot_set = frozenset(field)
            self._hash.update(field)
            self._state, self._need = 'tag', 1
        elif state == 'tag':
            if field == END:
                self._state, self._need = 'digest', DIGEST_BYTES
            elif field == bytes((CHUNK,)):
                self._state, self._need = 'head', CHUNK_HEAD - 1
            else:
                self._fail('relay_tag', self._field)
        elif state == 'head':
            self._head(field)
        elif state == 'payload':
            self._hash.update(field)
            self._chunk['payload'] = field
            self._state, self._need = 'crc', CHUNK_CRC
        elif state == 'crc':
            self._crc(field)
        else:
            if field != self._hash.digest():
                self._fail('relay_digest', self._field)
            self._done = True
            self._state = 'done'

    def _head(self, field):
        slot, flags, rows, cols, length = unpack_from('<BBHHI', field)
        if flags & ~LAST:
            self._fail('relay_header', self._field + 1)
        if not (0 < rows <= 128 and 0 < cols <= 128 and rows * cols <= 4096):
            self._fail('relay_header', self._field + 1)
        if slot not in self._slot_set:
            self._fail('relay_slot', self._field)
        if length > MAX_PAYLOAD:
            self._fail('relay_length', self._field + 6)
        self._hash.update(bytes((CHUNK,)) + field)
        self._chunk = {'slot': slot, 'last': bool(flags & LAST), 'rows': rows,
                       'cols': cols, 'length': length, 'head': bytes((CHUNK,)) + field}
        if length:
            self._state, self._need = 'payload', length
        else:
            self._chunk['payload'] = b''
            self._state, self._need = 'crc', CHUNK_CRC

    def _crc(self, field):
        chunk = self._chunk
        good = crc32(chunk['head'] + chunk['payload']) == unpack_from('<I', field)[0]
        self._hash.update(field)
        self._chunk = None
        self._state, self._need = 'tag', 1
        self._deliver_chunk(chunk, good)

    # -- chunk handling --------------------------------------------------
    def _deliver_chunk(self, chunk, good):
        slot = chunk['slot']
        rec = self._active.get(slot)
        length = chunk['length']
        if not good:
            # A bad chunk is never usable, including a zero-length final chunk.
            if rec is None:
                rec = self._active[slot] = _Rec(slot, chunk['rows'], chunk['cols'])
            if rec.bad is None:
                rec.bad = ('relay_crc', rec.local)
            rec.local += length
            if chunk['last']:
                self._finish_recording(rec)
            return
        if rec is None and length == 0 and chunk['last']:
            # A zero-byte final chunk on an idle slot completes a fresh empty
            # recording without going through the v1 parser.
            self._finish_recording(_Rec(slot, chunk['rows'], chunk['cols']))
            return
        if rec is None:
            rec = self._active[slot] = _Rec(slot, chunk['rows'], chunk['cols'])
        elif (rec.rows, rec.cols) != (chunk['rows'], chunk['cols']):
            if rec.bad is None:
                rec.bad = ('relay_dims', rec.local)
        if rec.bad is None:
            if length == 0:
                if not chunk['last']:
                    rec.bad = ('relay_length', rec.local)
            else:
                self._feed(rec, chunk['payload'])
        rec.local += length
        if chunk['last']:
            self._finish_recording(rec)

    def _feed(self, rec, payload):
        if rec.decoder is None:
            rec.decoder = Decoder(self._sink(rec.slot))
        try:
            rec.decoder.feed(payload)
        except StreamError as exc:
            rec.bad = (exc.code, exc.offset)
            rec.decoder = None

    def _sink(self, slot):
        def deliver(screen):
            callback = self.receivers.get(slot)
            if callback is not None:
                callback(screen)
        return deliver

    def _finish_recording(self, rec):
        slot = rec.slot
        self._active.pop(slot, None)
        if rec.bad is not None:
            result = {'slot': slot, 'status': 'error',
                      'error': rec.bad[0], 'offset': rec.bad[1]}
        elif rec.decoder is None:
            rows, cols = rec.rows, rec.cols
            screen = Screen(rows, cols, (BLANK,) * (rows * cols))
            result = {'slot': slot, 'status': 'ok', 'frames': 0,
                      'final_screen_sha256': screen.identity().hex(),
                      'raw_sha256': sha256(header(b'TUR1', rows, cols)).hexdigest()}
        else:
            try:
                summary = rec.decoder.finish()
            except StreamError as exc:
                result = {'slot': slot, 'status': 'error',
                          'error': exc.code, 'offset': exc.offset}
            else:
                result = {'slot': slot, 'status': 'ok', **summary}
        self.recordings += 1
        self.results.append(result)
        if self.on_result is not None:
            self.on_result(slot, result)

    def _summary(self):
        return {'recordings': self.recordings,
                'stream_sha256': self._hash.hexdigest(),
                'results': list(self.results)}
