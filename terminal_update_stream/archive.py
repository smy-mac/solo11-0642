"""Sealed TUS1 archives and bounded random-access replay.

An archive captures one complete, validated TUS1 recording in a single
self-contained file so that any zero-based frame can be resolved without
replaying the stream from its beginning.

Layout (all integers little-endian):

    header   4s magic 'TUA1', u16 rows, u16 cols, u8 version,
             u16 frame count, bytes[32] body digest, u32 header CRC32
    records  concatenated, each
             u8 tag, u16 frame, u16 rows, u16 cols, u32 raw size,
             u32 stored size, stored bytes, u32 CRC32 of stored bytes
             tag 'B' stores a complete canonical screen body (a checkpoint).
             tag 'D' stores the exact command bytes of a validated frame as
             delivered by the source stream, applied by replay to the screen
             produced by the preceding record of the same group.
    pages    ceil(count/8) fixed 165-byte index pages, each
             u32 CRC32, u16 first frame, u8 count, u16 rows, u16 cols,
             u8 spacing, u8 version, then 8 x 19-byte entries, zero padding
             entry: u16 frame, u8 tag, u32 raw size, u32 stored size,
             u32 stored CRC32, u32 absolute record offset
    digest   the header's bytes[32] is the SHA-256 of every byte after it,
             that is of all records and all index pages

A checkpoint ('B') is emitted every eight frames, at frame 0 and every eighth
frame after it.  A 'D' record is the exact command bytes the source stream
carried for that frame, so replaying the group's checkpoint and then applying
each following 'D' in order to the screen it produces reconstructs every
frame exactly (cursor and pen included).  No command payload depends on any
frame outside its own eight-frame group, so one damaged record can make at
most the eight frames of that group unreadable and never affects another
group.  Record offsets are relative to one group's own records, which keeps
every locate independent of the type of any earlier group.

Replay keeps only the current screen and the one record being decoded, plus
one index page.  Every read requested from the archive is at most 16 KiB, and
no expanded screenshot set is retained.
"""
from hashlib import sha256
import os
import stat
import struct
import zlib

from .files import write_all
from .protocol import (
    MAX_BYTES, MAX_FRAMES, MAX_PAYLOAD, Screen, StreamError, execute, header, u16,
)
from .stream import Decoder

MAGIC = b'TUA1'
VERSION = 1
CHECKPOINT = 8
DIGEST_SIZE = 32
HEADER = struct.Struct('<4sHHBH32sI')     # 47 bytes: fields then CRC32
HEADER_SIZE = HEADER.size
RECORD = struct.Struct('<BHHHII')         # 15 bytes
PAGE_HEADER = struct.Struct('<IHBHHBB')   # 13 bytes
PAGE_ENTRY = struct.Struct('<HBIIII')     # 19 bytes
PAGE_SIZE = PAGE_HEADER.size + PAGE_ENTRY.size * CHECKPOINT     # 165
READ_LIMIT = 16384
MAX_STORED = MAX_PAYLOAD + MAX_PAYLOAD // 512 + 64
MAX_BODY = 7 + 4096 * 6                   # cursor, pen and 4096 six-byte cells


# ---------------------------------------------------------------------------
# Body and command helpers


def body_screen(raw, rows, cols):
    """Parse a canonical body, rejecting any character, attribute or size fault."""
    if len(raw) < 7 or len(raw) > MAX_BODY:
        raise StreamError('archive_frame')
    row, col = u16(raw, 0), u16(raw, 2)
    if row >= rows or col >= cols:
        raise StreamError('archive_frame')
    pen = tuple(raw[4:7])
    if pen[0] > 15 or pen[1] > 15 or pen[2] > 3:
        raise StreamError('archive_frame')
    cells = []
    append = cells.append
    at, end = 7, len(raw)
    allowed = _ALLOWED
    for _ in range(rows * cols):
        if at + 4 > end:
            raise StreamError('archive_frame')
        length = raw[at]
        if length == 1:
            char = chr(raw[at + 1])
        elif length == 2:
            try:
                char = raw[at + 1:at + 3].decode('utf-8')
            except UnicodeDecodeError as exc:
                raise StreamError('archive_frame') from exc
            if len(char) != 1:
                raise StreamError('archive_frame')
        else:
            raise StreamError('archive_frame')
        if ord(char) not in allowed:
            raise StreamError('archive_frame')
        color = (raw[at + 1 + length], raw[at + 2 + length], raw[at + 3 + length])
        if color[0] > 15 or color[1] > 15 or color[2] > 3:
            raise StreamError('archive_frame')
        append((char, color))
        at += 4 + length
    if at != end:
        raise StreamError('archive_frame')
    return Screen(rows, cols, tuple(cells), row, col, pen)


_ALLOWED = frozenset(range(0x20, 0x7f)) | frozenset(range(0xc0, 0x100))


def _payload_screen(screen, payload):
    """Run one validated command payload and reject any resulting fault."""
    try:
        result, _ = execute(screen, payload, 0, (0, 0))
    except StreamError as exc:
        raise StreamError('archive_frame') from exc
    return result


def _inflate(stored, expected, limit):
    if not stored or len(stored) > MAX_STORED or expected > limit:
        raise StreamError('archive_record')
    try:
        engine = zlib.decompressobj()
        expanded = engine.decompress(stored, expected)
    except zlib.error as exc:
        raise StreamError('archive_record') from exc
    if len(expanded) != expected or engine.unconsumed_tail or not engine.eof:
        raise StreamError('archive_record')
    return expanded


# ---------------------------------------------------------------------------
# Sealing


class _Sealer(Decoder):
    """Decoder sink that writes validated frames as archive records."""

    def __init__(self, output):
        self.output = output
        self.rows = self.cols = 0
        self.records = []       # (frame, tag, rows, cols, raw, stored, crc, offset)
        self.identities = []
        self.witness = None
        self.payload = b''
        self.position = 0
        self.body_hash = sha256()
        super().__init__(None)

    def _payload(self, payload, start):
        # Decoder hook after frame CRC and previous-screen checks succeed and
        # before the commands are executed, so deltas are the exact source bytes.
        self.payload = payload

    def _start(self, magic):
        rows, cols = yield from super()._start(magic)
        self.rows, self.cols = rows, cols
        header_bytes = HEADER.pack(MAGIC, rows, cols, VERSION, 0,
                                   bytes(DIGEST_SIZE), 0)
        crc = zlib.crc32(header_bytes[:-4])
        header_bytes = header_bytes[:-4] + struct.pack('<I', crc)
        write_all(self.output.write, header_bytes)
        self.position += len(header_bytes)
        return rows, cols

    def _deliver(self, screen):
        self._store(screen)

    def _store(self, screen):
        frame = self.frames
        if self.witness is None or frame % CHECKPOINT == 0:
            raw, tag = screen.body(), b'B'
            self.witness = screen
        else:
            raw, tag = self.payload, b'D'
        if len(raw) > (MAX_BODY if tag == b'B' else MAX_PAYLOAD):
            raise StreamError('archive_size')
        stored = zlib.compress(raw, 9)
        if len(stored) > MAX_STORED or len(stored) > MAX_BYTES - self.position:
            raise StreamError('archive_size')
        checksum = zlib.crc32(stored)
        record = RECORD.pack(tag[0], frame, self.rows, self.cols, len(raw),
                             len(stored)) + stored + struct.pack('<I', checksum)
        self.records.append((frame, tag, self.rows, self.cols, len(raw),
                             len(stored), checksum, self.position))
        self.identities.append(screen.identity())
        self.emit(record)

    def emit(self, data):
        write_all(self.output.write, data)
        self.body_hash.update(data)
        self.position += len(data)

    def finish_archive(self):
        if len(self.records) != self.frames:
            raise StreamError('archive_record')
        pages = (self.frames + CHECKPOINT - 1) // CHECKPOINT
        if self.position + pages * PAGE_SIZE > MAX_BYTES:
            raise StreamError('archive_size')
        for group in range(pages):
            entries = self.records[group * CHECKPOINT:(group + 1) * CHECKPOINT]
            payload = PAGE_HEADER.pack(0, group * CHECKPOINT, len(entries), self.rows,
                                       self.cols, CHECKPOINT, VERSION)
            payload += b''.join(
                PAGE_ENTRY.pack(frame, tag[0], raw_size, stored, checksum, offset)
                for frame, tag, _r, _c, raw_size, stored, checksum, offset in entries)
            payload += bytes(PAGE_SIZE - len(payload))
            page = struct.pack('<I', zlib.crc32(payload[4:])) + payload[4:]
            write_all(self.output.write, page)
            self.body_hash.update(page)
            self.position += len(page)
        digest = self.body_hash.digest()
        header_bytes = HEADER.pack(MAGIC, self.rows, self.cols, VERSION,
                                   self.frames, digest, 0)
        header_bytes = header_bytes[:-4] + struct.pack('<I', zlib.crc32(header_bytes[:-4]))
        self.output.seek(0)
        write_all(self.output.write, header_bytes)
        self.output.flush()
        self.output.seek(0, os.SEEK_END)
        if self.output.tell() != self.position:
            raise StreamError('archive_size')
        return {'frames': self.frames,
                'final_screen_sha256': (self.identities[-1].hex() if self.identities
                                        else self._identity.hex()),
                'raw_sha256': self._raw_hash.hexdigest(), 'rows': self.rows,
                'cols': self.cols, 'archive_bytes': self.position}


def seal_screens(output):
    return _Sealer(output)


# ---------------------------------------------------------------------------
# Replay


class ArchivedRecording:
    """Random access to a sealed recording with bounded reads and memory."""

    def __init__(self, path):
        self._fd = os.open(path, os.O_RDONLY)
        try:
            info = os.fstat(self._fd)
            if not stat.S_ISREG(info.st_mode):
                raise StreamError('archive_type')
            self.size = info.st_size
            self.bytes_read = 0
            if self.size < HEADER_SIZE:
                raise StreamError('archive_size')
            head = self._read(0, HEADER_SIZE)
            magic, self.rows, self.cols, version, self.frames, self.digest, crc = \
                HEADER.unpack(head)
            if zlib.crc32(head[:-4]) != crc:
                raise StreamError('archive_header', 0)
            if magic != MAGIC:
                raise StreamError('archive_magic', 0)
            if version != VERSION:
                raise StreamError('archive_version', 8)
            if not (1 <= self.rows <= 128 and 1 <= self.cols <= 128
                    and self.rows * self.cols <= 4096):
                raise StreamError('archive_dims', 4)
            if self.frames > MAX_FRAMES:
                raise StreamError('archive_frames', 10)
            if self.size > MAX_BYTES:
                raise StreamError('archive_size')
            self.pages = (self.frames + CHECKPOINT - 1) // CHECKPOINT
            self.index_at = self.size - self.pages * PAGE_SIZE
            if self.index_at < HEADER_SIZE:
                raise StreamError('archive_size')
            self._page = self._group = None
            self._position = self._screen = self._witness = None
        except BaseException:
            os.close(self._fd)
            self._fd = None
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    # -- bounded primitives -------------------------------------------------

    def _read(self, offset, size):
        """Read exactly ``size`` bytes, issuing requests of at most 16 KiB."""
        out = bytearray()
        while len(out) < size:
            chunk = os.pread(self._fd, min(READ_LIMIT, size - len(out)), offset + len(out))
            if not chunk:
                raise StreamError('archive_size')
            out.extend(chunk)
            self.bytes_read += len(chunk)
        return bytes(out)

    def _page_for(self, group):
        if self._group == group:
            return self._page
        if not 0 <= group < self.pages:
            raise StreamError('archive_index')
        raw = self._read(self.index_at + group * PAGE_SIZE, PAGE_SIZE)
        checksum, first, count, rows, cols, spacing, version = \
            PAGE_HEADER.unpack_from(raw, 0)
        if checksum != zlib.crc32(raw[4:]):
            raise StreamError('archive_index')
        if (first != group * CHECKPOINT or rows != self.rows or cols != self.cols
                or spacing != CHECKPOINT or version != VERSION
                or count != min(CHECKPOINT, self.frames - first)):
            raise StreamError('archive_index')
        entries, at, previous_end = [], PAGE_HEADER.size, None
        for index in range(count):
            frame, tag, raw_size, stored, checksum, offset = PAGE_ENTRY.unpack_from(raw, at)
            at += PAGE_ENTRY.size
            if frame != first + index or tag not in (ord('B'), ord('D')):
                raise StreamError('archive_index')
            if index == 0 and tag != ord('B'):
                raise StreamError('archive_index')
            if not HEADER_SIZE <= offset < self.index_at:
                raise StreamError('archive_index')
            if raw_size > (MAX_BODY if tag == ord('B') else MAX_PAYLOAD):
                raise StreamError('archive_index')
            if stored > MAX_STORED or offset + RECORD.size + stored + 4 > self.index_at:
                raise StreamError('archive_index')
            if previous_end is not None and offset < previous_end:
                raise StreamError('archive_index')
            previous_end = offset + RECORD.size + stored + 4
            entries.append((frame, tag, raw_size, stored, checksum, offset))
        if group == 0 and entries and entries[0][5] != HEADER_SIZE:
            raise StreamError('archive_index')
        self._page, self._group = entries, group
        return entries

    def _record(self, entry):
        frame, tag, raw_size, stored, checksum, offset = entry
        data = self._read(offset, RECORD.size + stored + 4)
        record_tag, record_frame, rows, cols, record_raw, record_stored = \
            RECORD.unpack_from(data, 0)
        if (record_tag != tag or record_frame != frame or rows != self.rows
                or cols != self.cols or record_raw != raw_size
                or record_stored != stored):
            raise StreamError('archive_record')
        body = data[RECORD.size:RECORD.size + stored]
        crc = struct.unpack_from('<I', data, RECORD.size + stored)[0]
        if zlib.crc32(body) != crc or crc != checksum:
            raise StreamError('archive_record')
        return tag, raw_size, body

    def _witness_screen(self, entry):
        tag, raw_size, stored = self._record(entry)
        if tag != ord('B'):
            raise StreamError('archive_record')
        return body_screen(_inflate(stored, raw_size, MAX_BODY), self.rows, self.cols)

    def _apply(self, entry, witness):
        tag, raw_size, stored = self._record(entry)
        if tag != ord('D'):
            raise StreamError('archive_record')
        return _payload_screen(witness, _inflate(stored, raw_size, MAX_PAYLOAD))

    def _resolve(self, frame):
        """Return (screen, witness) for one frame, leaving session state alone."""
        group = frame // CHECKPOINT
        entries = self._page_for(group)
        root = self._witness_screen(entries[0])
        screen = root
        for entry in entries[1:frame % CHECKPOINT + 1]:
            screen = self._apply(entry, screen)
        return screen, root

    # -- public interface ---------------------------------------------------

    def locate(self, frame):
        """Deliver a zero-based frame; state is unchanged if resolution fails."""
        if not isinstance(frame, int) or isinstance(frame, bool) \
                or not 0 <= frame < self.frames:
            raise StreamError('frame_range')
        screen, witness = self._resolve(frame)
        self._position, self._screen, self._witness = frame, screen, witness
        return screen

    def step(self):
        """Deliver the frame following the current one, or ``None`` at the end."""
        if self._position is None:
            raise StreamError('not_located')
        following = self._position + 1
        if following >= self.frames:
            return None
        if following % CHECKPOINT == 0:
            screen, _ = self._resolve(following)
        else:
            entry = self._page_for(following // CHECKPOINT)[following % CHECKPOINT]
            screen = self._apply(entry, self._screen)
        # Commit only after the whole record is decoded and applied.
        self._position, self._screen = following, screen
        return screen

    def check_digest(self):
        """Stream the archive body once and check the sealed digest."""
        digest = sha256()
        at = HEADER_SIZE
        while at < self.size:
            chunk = self._read(at, min(READ_LIMIT, self.size - at))
            digest.update(chunk)
            at += len(chunk)
        if digest.digest() != self.digest:
            raise StreamError('archive_digest')

    def replay(self, receiver):
        """Deliver every frame from zero in order through ``receiver``."""
        for index in range(self.frames):
            receiver(self.locate(index) if index == 0 else self.step())


def verify_archive(path, result, identities):
    """Read a staged archive back and confirm the whole recovered frame set."""
    with ArchivedRecording(path) as recording:
        if (recording.rows, recording.cols, recording.frames) != \
                (result['rows'], result['cols'], result['frames']):
            raise StreamError('archive_readback')
        if recording.size != result['archive_bytes']:
            raise StreamError('archive_readback')
        recording.check_digest()
        raw = sha256()
        raw.update(header(b'TUR1', recording.rows, recording.cols))
        seen = []

        def check(screen):
            body = screen.body()
            if screen.identity(body) != identities[len(seen)]:
                raise StreamError('archive_readback')
            raw.update(body)
            seen.append(screen)

        recording.replay(check)
        if len(seen) != recording.frames:
            raise StreamError('archive_readback')
        if raw.hexdigest() != result['raw_sha256']:
            raise StreamError('archive_readback')

