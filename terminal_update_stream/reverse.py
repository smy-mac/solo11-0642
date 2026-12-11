"""Offline reverse publication for TUS1 recordings.

The ``reverse`` command accepts a stable, seekable TUS1 regular file and a
target path and publishes a standard TUS1 whose frames deliver the source
snapshots in reverse order: the source decoder's validated snapshots
``S_1 .. S_N`` become the published sequence ``S_N .. S_1`` (the protocol's
initial blank screen stays the implicit origin of the first published
frame, exactly as for every TUS1 stream).

The source is driven through the same
:class:`~terminal_update_stream.stream.Decoder` and
:func:`~terminal_update_stream.files.pump` path as ``verify``, so every
format error keeps the existing category and source-relative zero-based
offset and verification runs to the real EOF.  Only one bounded canonical
snapshot body per frame is retained in memory (each body is capped by the
v1 geometry limits); the complete source bytes and the expanded screen
grids are never accumulated.  The reversed sequence is re-encoded with
the unchanged deterministic
:class:`~terminal_update_stream.stream.Encoder`, the staged artifact is
decoded back and every snapshot is compared with the intended sequence
before the atomic replace.
"""
import os
import stat
from pathlib import Path

from .files import check_target, file_version, pump, staging, write_all
from .protocol import StreamError, header
from .stream import Decoder, Encoder

__all__ = ['SourceMeter', 'convert_reverse', 'verify_reverse_sequence']


class SourceMeter:
    """Count read requests and bytes actually fetched from one source file.

    The wrapper only observes the read calls issued by the conversion; the
    pending-file readback uses a separate file object and is not counted.
    """

    __slots__ = ('_source', 'read_bytes', 'read_requests',
                 'max_request_bytes', 'max_returned_bytes')

    def __init__(self, source):
        self._source = source
        self.read_bytes = 0
        self.read_requests = 0
        self.max_request_bytes = 0
        self.max_returned_bytes = 0

    def fileno(self):
        return self._source.fileno()

    def read(self, size=-1):
        self.read_requests += 1
        if isinstance(size, int) and size > self.max_request_bytes:
            self.max_request_bytes = size
        data = self._source.read(size)
        if data:
            self.read_bytes += len(data)
            if len(data) > self.max_returned_bytes:
                self.max_returned_bytes = len(data)
        return data

    def stats(self, logical_bytes):
        return {
            'source_read_bytes': self.read_bytes,
            'source_logical_bytes': logical_bytes,
            'source_read_requests': self.read_requests,
            'source_max_read_bytes': self.max_request_bytes,
        }


def verify_reverse_sequence(output, length, expected_bodies):
    """Read back a staged TUS1 and require its decoded snapshots to match.

    ``output`` is a seekable binary file positioned at offset 0.  Raises
    ``StreamError('readback')`` when the staged bytes are a legal TUS1 but
    decode to a sequence other than ``expected_bodies`` (or when the
    summary/offset accounting disagrees).  Returns the decoder summary.
    """
    decoded_bodies = []
    checker = Decoder(lambda screen: decoded_bodies.append(screen.body()))
    readback = pump(output, checker)
    if checker.offset != length or len(decoded_bodies) != len(expected_bodies):
        raise StreamError('readback')
    if decoded_bodies != list(expected_bodies):
        raise StreamError('readback')
    return readback


def convert_reverse(source, target, *, sizes=None, before_replace=None):
    """Validate ``source`` and publish its snapshots in reverse order.

    Mirrors :func:`terminal_update_stream.files.convert`'s publication
    contract: non-blocking exclusive target lock, same-file rejection,
    staging via a hard-linked pending inode, readback verification, fsync,
    optional pre-replace barrier, atomic replace and parent fsync.  On any
    failure before replacement the previous target (if any) is untouched
    and an absent target stays absent.

    The returned receipt contains the standard ``frames`` /
    ``final_screen_sha256`` / ``raw_sha256`` summary of the *published*
    artifact plus source read accounting.
    """
    target = Path(target)
    source_info = os.fstat(source.fileno())
    if not stat.S_ISREG(source_info.st_mode):
        raise StreamError('input_type')
    logical_bytes = source_info.st_size
    meter = SourceMeter(source)

    with staging(target) as (marker, stage):
        check_target(target, source_info)
        fd = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w+b', buffering=0) as output:
            # The pending data inode is reached through both the private
            # ownership marker and the same-directory stage path; this is
            # the single pending artifact the review machine reserves space
            # for.  No other data file is ever created.
            os.link(marker, stage, follow_symlinks=False)

            # Phase 1: full source verification through the identical parser
            # used by `verify`, retaining one bounded canonical body per
            # delivered frame (never the source bytes or expanded grids).
            bodies = []
            verifier = Decoder(lambda screen: bodies.append(screen.body()))
            source_result = pump(meter, verifier, sizes)
            rows, cols = verifier.screen.rows, verifier.screen.cols
            if len(bodies) != source_result['frames']:
                raise StreamError('readback')
            expected_bodies = bodies[::-1]

            # Phase 2: encode the reversed snapshot sequence into the staged
            # TUS1 using the unchanged deterministic encoder.  Feeding the
            # canonical bodies one at a time keeps the whole reversed TUR1
            # from being assembled as one extra byte string.
            writer = Encoder(lambda data: write_all(output.write, data))
            writer.feed(header(b'TUR1', rows, cols))
            for body in expected_bodies:
                writer.feed(body)
            result = writer.finish()
            length = writer.output_bytes
            if output.tell() != length:
                raise StreamError('readback_length')

            # Phase 3: mandatory pre-publication readback.  A legal TUS1
            # whose decoded pictures do not equal the intended reversed
            # sequence aborts the publication.
            output.seek(0)
            readback = verify_reverse_sequence(output, length, expected_bodies)
            if readback != result:
                raise StreamError('readback')
            os.fsync(output.fileno())

        if (stat.S_ISREG(source_info.st_mode) and
                file_version(os.fstat(source.fileno())) != file_version(source_info)):
            raise StreamError('input_changed')
        check_target(target, source_info)
        parent = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if before_replace is not None:
                before_replace()
            os.replace(stage, target)
            try:
                os.fsync(parent)
            except OSError as exc:
                raise StreamError('publication_uncertain') from exc
        finally:
            os.close(parent)

    receipt = dict(result)
    receipt.update(meter.stats(logical_bytes))
    return receipt
