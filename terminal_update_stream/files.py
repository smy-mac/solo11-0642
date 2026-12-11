"""Local file publication and the CLI's streaming I/O adapters."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import select
import stat
import sys

from .protocol import BLOCK, StreamError, header
from .stream import Decoder, Encoder, RawReader
from .export import Exporter, Rect


def write_all(write, data):
    view = memoryview(data)
    while view:
        count = write(view[:BLOCK])
        if not isinstance(count, int) or not 0 < count <= min(len(view), BLOCK):
            raise StreamError('write_progress')
        view = view[count:]


def pump(source, session, sizes=None):
    read = getattr(source, 'read1', source.read)
    try:
        while True:
            size = BLOCK if sizes is None else next(sizes, None)
            if not isinstance(size, int) or not 1 <= size <= BLOCK:
                raise StreamError('read_size', session.offset)
            block = read(size)
            if block is None:
                raise StreamError('read_progress', session.offset)
            if not block:
                return session.finish()
            session.feed(block)
    except OSError:
        session._fail('io', session.offset)
    except StreamError as exc:
        session._fail(exc.code, session.offset if exc.offset is None else exc.offset)


class PipeInput:
    def __init__(self, fd, idle_seconds=30):
        self.fd = fd
        self.idle_seconds = idle_seconds

    def fileno(self):
        return self.fd

    def read(self, size):
        if not select.select([self.fd], [], [], self.idle_seconds)[0]:
            raise StreamError('input_idle')
        return os.read(self.fd, size)


@contextmanager
def open_input(path):
    if path == '-':
        yield PipeInput(sys.stdin.fileno())
        return
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb', buffering=0) as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StreamError('input_type')
        yield source


def file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def check_target(target, source_info):
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise StreamError('target_type')
    if os.path.samestat(info, source_info):
        raise StreamError('target_is_input')


def clean_stage(marker, stage):
    try:
        info = marker.lstat()
    except FileNotFoundError:
        if os.path.lexists(stage):
            raise StreamError('stage_ownership')
        return
    if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
            stat.S_IMODE(info.st_mode) == 0o600):
        raise StreamError('stage_ownership')
    try:
        linked = stage.lstat()
    except FileNotFoundError:
        pass
    else:
        if not os.path.samestat(info, linked):
            raise StreamError('stage_ownership')
        stage.unlink()
    marker.unlink()


@contextmanager
def staging(target):
    # The persistent lock inode is never unlinked. This avoids split locks.
    key = sha256(os.fsencode(target.name)).hexdigest()
    private = target.parent / ('.tus-' + key)
    try:
        private.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = private.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or
            stat.S_IMODE(info.st_mode) != 0o700):
        raise StreamError('stage_ownership')
    lock = os.open(private / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise StreamError('stage_ownership')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StreamError('target_busy') from exc
        marker = private / 'pending'
        stage = target.parent / ('.tus-stage-' + key)
        clean_stage(marker, stage)
        try:
            yield marker, stage
        finally:
            clean_stage(marker, stage)
    finally:
        os.close(lock)


def convert(source, target, mode, *, sizes=None, before_replace=None, rect=None):
    if mode == 'export':
        if rect is None:
            raise ValueError('export mode requires a Rect')
        return export_convert(source, target, rect,
                              sizes=sizes, before_replace=before_replace)
    if mode not in ('encode', 'decode'):
        raise ValueError('expected encode, decode or export')
    target = Path(target)
    source_info = os.fstat(source.fileno())
    with staging(target) as (marker, stage):
        check_target(target, source_info)
        fd = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w+b', buffering=0) as output:
            os.link(marker, stage, follow_symlinks=False)
            if mode == 'encode':
                session = Encoder(lambda data: write_all(output.write, data))
            else:
                def snapshot(screen):
                    if output.tell() == 0:
                        write_all(output.write, header(b'TUR1', screen.rows, screen.cols))
                    write_all(output.write, screen.body())

                session = Decoder(snapshot)
            result = pump(source, session, sizes)
            if mode == 'decode' and result['frames'] == 0:
                write_all(output.write, header(b'TUR1', session.screen.rows, session.screen.cols))
            length = session.output_bytes
            if output.tell() != length:
                raise StreamError('readback_length')
            output.seek(0)
            check = Decoder() if mode == 'encode' else RawReader()
            if pump(output, check) != result or check.offset != length:
                raise StreamError('readback')
            os.fsync(output.fileno())
        if stat.S_ISREG(source_info.st_mode) and file_version(os.fstat(source.fileno())) != file_version(source_info):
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
    return result


def export_convert(source, target, rect, *, sizes=None, before_replace=None):
    """Validate a source TUS1 and atomically publish its cropped window TUS1.

    The source is pumped exactly once through an :class:`Exporter`; the staged
    window stream is then re-read with a plain :class:`Decoder` and its summary
    must match the receipt before the atomic replace.  All failure paths leave
    an existing target byte-for-byte untouched and keep an absent target absent.
    """
    rect = Rect.coerce(rect)
    target = Path(target)
    source_info = os.fstat(source.fileno())
    with staging(target) as (marker, stage):
        check_target(target, source_info)
        fd = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w+b', buffering=0) as output:
            os.link(marker, stage, follow_symlinks=False)
            emitted = 0

            def sink(data):
                nonlocal emitted
                write_all(output.write, data)
                emitted += len(data)

            session = Exporter(rect, sink)
            result = pump(source, session, sizes)
            length = emitted
            if output.tell() != length:
                raise StreamError('readback_length')
            output.seek(0)
            check = Decoder()
            if pump(output, check) != result or check.offset != length:
                raise StreamError('readback')
            os.fsync(output.fileno())
        if stat.S_ISREG(source_info.st_mode) and file_version(os.fstat(source.fileno())) != file_version(source_info):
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
    return result
