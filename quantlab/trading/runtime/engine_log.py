"""Drain both engine descriptors independently of the speed or availability of the disk."""

from collections import deque
import hashlib
import logging
import sys
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Condition, Thread

_NAME = 'engine-startup.log'
_LIMIT = 2 * 1024 * 1024
_logger = logging.getLogger(__name__)
_FIELD = rb"""(?i)\b(?:account(?:[_ -]?(?:id|no|number))?|person[_ -]?id|api[_ -]?(?:key|secret)|secret(?:[_ -]?key)?|(?:ca[_ -]?)?pass(?:word|wd))["']?[ \t]*[:=][ \t]*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s,;)}\]]+))"""
_ID = (
    rb'(\bsinopac-[a-f0-9]{24}\b)|[A-Za-z][1289A-Za-z]\d{8}|\d{7,}|'
    rb'(?<![\w/\\-])(?![A-Za-z_]+(?![\w/\\+=-]))[A-Za-z0-9_+/=-]{32,128}(?![\w/\\-])'
)


def _alias(value: bytes) -> bytes:
    return b'<' + hashlib.sha256(value).hexdigest()[:12].encode().translate(bytes.maketrans(b'0123456789', b'ghijklmnop')) + b'>'


def _mask(data: bytes, known=()) -> bytes:
    def field(match):
        value = match[match.lastindex]
        if re.fullmatch(rb'<[a-p]{12}>\.?', value):
            return match[0]
        return match[0][: match.start(match.lastindex) - match.start()] + _alias(value) + match[0][match.end(match.lastindex) - match.start() :]

    for value in known:
        data = data.replace(value, _alias(value))
    data = re.sub(_FIELD, field, data)
    return re.sub(_ID, lambda m: m[1] or _alias(m[0]), data)


def _write(path: Path, blocks):
    stream = path.open('ab')
    try:
        size = stream.tell()
        for data in blocks:
            data = data[-_LIMIT:]
            if size + len(data) > _LIMIT:
                stream.close()
                for index in (3, 2, 1):
                    old = Path(f'{path}.{index - 1}') if index > 1 else path
                    if old.exists():
                        old.replace(f'{path}.{index}')
                stream = path.open('wb')
                size = 0
            stream.write(data)
            stream.flush()
            size += len(data)
    finally:
        stream.close()


def warn(root, message, *, preserve_original=False):
    # A failed migration must leave the original intact. Never rotate on an error.
    path = root / _NAME
    data = f'\nWARNING: {message}\n'.encode()
    try:
        for index in range(int(preserve_original), 4):
            target = Path(f'{path}.{index}') if index else path
            with target.open('ab') as stream:
                if stream.tell() + len(data) <= _LIMIT:
                    stream.write(data)
                    break
    except OSError as error:
        message += f' (warning write failed: {type(error).__name__})'
    _logger.warning('%s', message)


def upgrade(root: Path):
    path = root / _NAME
    marker = root / '.engine-log-v1'
    try:
        if marker.exists() or not root.is_dir():
            return
        history = [Path(f'{path}.{i}') for i in (3, 2, 1)] + [path]
        sources = [part for part in history if part.exists()]
        if not sources:
            marker.touch()
            return
        with TemporaryDirectory(dir=root) as folder:
            temp = Path(folder) / _NAME
            for part in sources:
                with part.open('rb') as source:
                    _write(temp, (_mask(line) for line in source))
            obsolete = []
            for index in (3, 2, 1):
                part = Path(f'{temp}.{index}')
                if part.exists():
                    part.replace(f'{path}.{index}')
                else:
                    obsolete.append(Path(f'{path}.{index}'))
            temp.replace(path)
            for part in obsolete:
                part.unlink(missing_ok=True)
        marker.touch()
    except OSError as error:
        warn(root, f'Engine log upgrade failed ({type(error).__name__})', preserve_original=True)


def _drain(stream, pending, ready):
    known = set()
    values = ()
    partial = bytearray()
    discarding = False

    def enqueue(data):
        with ready:
            if data and pending and pending[-1][1] == values and len(pending[-1][0]) + len(data) <= 65536:
                pending[-1][0].extend(data)
            else:
                pending.append((bytearray(data), values))
            ready.notify()

    def register(match):
        known.add(bytes.fromhex(match[1].decode()))
        return b''

    control = b''
    while chunk := stream.read1(65536):
        # Strip registrations before any queue or oversized-line drops. A frame
        # may straddle reads or arrive in the middle of a diagnostic line.
        if control or b'\0' in chunk:
            chunk = control + chunk
            start = chunk.rfind(b'\0', chunk.rfind(b'\n') + 1)
            control = b''
            if start >= 0 and len(chunk) - start <= _LIMIT and re.fullmatch(rb'\0(?:m|ma|mas|mask|mask:[0-9a-f]*\r?)?', chunk[start:]):
                chunk, control = chunk[:start], chunk[start:]
            chunk = re.sub(rb'\0mask:((?:[0-9a-f]{2})+)\r?\n', register, chunk)
            values = tuple(sorted(known, key=len, reverse=True))
        if discarding:
            _, newline, chunk = chunk.partition(b'\n')
            if not newline:
                continue
            discarding = False
        start = len(partial)
        partial.extend(chunk)
        end = partial.rfind(b'\n', start) + 1
        if end:
            enqueue(partial[:end])
            del partial[:end]
        if len(partial) > _LIMIT:
            # Do not write a fragment that may begin or end inside a credential.
            partial.clear()
            discarding = True
            enqueue(b'[oversized engine log line omitted]\n')
    if not discarding and not control.startswith(b'\0mask:'):
        partial.extend(control)
    if partial:
        enqueue(partial)
    enqueue(b'')


def _save(path, pending, ready):
    while True:
        with ready:
            ready.wait_for(lambda: pending)
            data, known = pending.popleft()
        if not data:
            return
        try:
            _write(path, [_mask(data, known)])
        except OSError as error:
            warn(path.parent, f'Engine log unavailable ({type(error).__name__})')


def run(root: Path):
    pending, ready = deque(maxlen=256), Condition()
    writer = Thread(target=_save, args=(root / _NAME, pending, ready))
    writer.start()
    sys.stdout.buffer.write(b'1')
    sys.stdout.buffer.flush()
    _drain(sys.stdin.buffer, pending, ready)
    writer.join()
