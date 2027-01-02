"""Windows process fixtures must own the interpreter PID, not a venv launcher."""

from contextlib import contextmanager
import os
import sys
from unittest.mock import patch


@contextmanager
def fixture_python():
    if sys.platform == 'win32' and sys.prefix != sys.base_prefix:
        with patch.object(sys, 'executable', sys._base_executable), patch.dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)):
            yield
    else:
        yield
