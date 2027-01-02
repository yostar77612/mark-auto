"""Engine diagnostics and mask registrations share the logger pipe."""

import io
import os
import sys


class _LogPipe(io.FileIO):
    def write(self, data):
        try:
            return super().write(data)
        except OSError:
            # Never send later SDK output to a sink that missed a registration.
            with open(os.devnull, 'wb') as sink:
                os.dup2(sink.fileno(), 1)
                os.dup2(sink.fileno(), 2)
            return len(data)


def _stream(fd, original):
    return io.TextIOWrapper(_LogPipe(fd, 'wb', closefd=False), encoding=original.encoding, errors=original.errors, write_through=True)


log_pipe = None
if os.environ.get('MARKAUTO_LOG_STREAM'):
    sys.stdout = _stream(1, sys.stdout)
    sys.stderr = _stream(2, sys.stderr)
    log_pipe = sys.stdout.buffer
