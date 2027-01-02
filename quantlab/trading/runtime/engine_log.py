"""Drain both engine descriptors independently of the speed or availability of the disk."""

from collections import deque
import hashlib
import logging
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Condition, Thread

_NAME = 'engine-startup.log'
_LIMIT = 2 * 1024 * 1024
_logger = logging.getLogger(__name__)
_FIELD = re.compile(
    rb"""(?i)\b(?:account(?:[_ -]?(?:id|no|number))?|person[_ -]?id|api[_ -]?(?:key|secret)|secret(?:[_ -]?key)?|(?:ca[_ -]?)?pass(?:word|wd))["']?[ \t]*[:=][ \t]*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s,;)}\]]+))"""
)
_ID = re.compile(rb'[A-Za-z][1289A-Za-z]\d{8}|\d{7,}|(?<![\w/-])[A-Za-z0-9_+/=-]{32,128}(?![\w/-])')


def _alias(value: bytes) -> bytes:
    return b'<' + hashlib.sha256(value).hexdigest()[:12].encode().translate(bytes.maketrans(b'0123456789', b'ghijklmnop')) + b'>'


def _mask(data: bytes, known=()) -> bytes:
    def field(match):
        value = match[match.lastindex]
        return match[0][: match.start(match.lastindex) - match.start()] + _alias(value) + match[0][match.end(match.lastindex) - match.start() :]

    data = _FIELD.sub(field, data)
    for value in known:
        data = data.replace(value, _alias(value))
    return _ID.sub(lambda m: _alias(m[0]), data)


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


def upgrade(root: Path):
    path = root / _NAME
    marker = root / '.engine-log-v1'
    try:
        if marker.exists() or not path.is_file():
            return
        with TemporaryDirectory(dir=root) as folder:
            temp = Path(folder) / _NAME
            with path.open('rb') as source:
                _write(temp, (_mask(line) for line in source))
            for index in (3, 2, 1):
                part = Path(f'{temp}.{index}')
                if part.exists():
                    part.replace(f'{path}.{index}')
            temp.replace(path)
        marker.touch()
    except OSError as error:
        _logger.warning('Engine log upgrade failed (%s)', type(error).__name__)


def _drain(stream, registrations, pending, ready):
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

    with stream, registrations:
        while chunk := stream.read1(65536):
            if registered := registrations.read():
                known.update(registered.splitlines())
                values = tuple(sorted(known, key=len, reverse=True))
            if discarding:
                _, newline, chunk = chunk.partition(b'\n')
                if not newline:
                    continue
                discarding = False
            partial.extend(chunk)
            end = partial.rfind(b'\n') + 1
            if end:
                enqueue(partial[:end])
                del partial[:end]
            if len(partial) > _LIMIT:
                # Do not write a fragment that may begin or end inside a credential.
                partial.clear()
                discarding = True
                enqueue(b'[oversized engine log line omitted]\n')
        if partial:
            enqueue(partial)
    enqueue(b'')


def _save(path, pending, ready):
    def blocks():
        while True:
            with ready:
                ready.wait_for(lambda: pending)
                data, known = pending.popleft()
            if not data:
                return
            yield _mask(data, known)

    try:
        _write(path, blocks())
    except OSError as error:
        _logger.warning('Engine log unavailable (%s)', type(error).__name__)


def start_logged(root, args, popen=subprocess.Popen):
    upgrade(root)
    # An inherited write-only pipe carries exact SDK values separately from diagnostic output.
    read, write = os.pipe()
    if os.name == 'nt':
        import _winapi
        import msvcrt

        handle = msvcrt.get_osfhandle(write)
        # PIPE_NOWAIT. os.set_blocking only supports Windows pipes from Python 3.12.
        for end in (msvcrt.get_osfhandle(read), handle):
            _winapi.SetNamedPipeHandleState(end, 1, None, None)
        os.set_handle_inheritable(handle, True)
        options = dict(startupinfo=subprocess.STARTUPINFO(lpAttributeList={'handle_list': [handle]}), creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        os.set_blocking(read, False)
        os.set_blocking(write, False)
        handle = write
        options = dict(pass_fds=(write,))
    with os.fdopen(write, 'wb'):
        process = popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            close_fds=True,
            env=dict(os.environ, MARKAUTO_LOG_PIPE=str(handle), PYTHONUNBUFFERED='1'),
            **options,
        )
    pending, ready = deque(maxlen=256), Condition()
    Thread(target=_drain, args=(process.stdout, os.fdopen(read, 'rb', buffering=0), pending, ready), daemon=True).start()
    process.log_writer = Thread(target=_save, args=(root / _NAME, pending, ready), daemon=True)
    process.log_writer.start()
    return process
