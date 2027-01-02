from collections import deque
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Condition
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from quantlab.trading.runtime import context_client, engine_log


class LogLifetimeTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.log = self.root / 'engine-startup.log'
        engine_log.upgrade(self.root)

    def test_window_exits_before_native_and_python_output(self):
        child = """
import os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
for _ in range(500):
    if (root / 'go').exists():
        break
    time.sleep(.02)
print('after exit A123456789', flush=True)
os.write(2, b'native crash tail')
os._exit(9)
"""
        parent = """
import sys
from pathlib import Path
from quantlab.trading.runtime.context_client import start_logged
start_logged(Path(sys.argv[1]), [sys.executable, '-B', '-c', sys.argv[2], sys.argv[1]])
"""
        subprocess.run([sys.executable, '-B', '-c', parent, str(self.root), child], check=True, timeout=30)
        (self.root / 'go').touch()
        for _ in range(250):
            if self.log.exists() and self.log.read_bytes().endswith(b'native crash tail'):
                break
            time.sleep(0.02)
        data = self.log.read_bytes()
        self.assertIn(b'after exit', data)
        self.assertNotIn(b'A123456789', data)
        self.assertTrue(data.endswith(b'native crash tail'))

    def test_rotation_failure_does_not_end_logging(self):
        self.log.write_bytes(b'.' * engine_log._LIMIT)
        pending = deque([(b'locked\n', ()), (b'after release\n', ()), (b'', ())])
        replace = Path.replace

        def fail_once(path, target):
            if len(pending) == 2:
                raise PermissionError
            return replace(path, target)

        with patch.object(Path, 'replace', fail_once), self.assertLogs(engine_log.__name__):
            engine_log._save(self.log, pending, Condition())
        self.assertEqual(self.log.read_bytes(), b'after release\n')

    def test_reconnects_without_output_cannot_lose_late_password(self):
        child = """
import logging, os
from quantlab.trading.adapters.shioaji.sdk_facade import _register_log_values
logging.disable(logging.CRITICAL)
for _ in range(5000):
    _register_log_values('acct-fake')
_register_log_values('Late Cert Passphrase Value')
os.write(1, b'late value Late Cert Passphrase Value end\\n')
"""
        process = context_client.start_logged(self.root, [sys.executable, '-B', '-c', child])
        self.assertEqual(process.wait(30), 0)
        process.log_writer.join(30)
        data = self.log.read_bytes()
        self.assertIn(b'late value', data)
        self.assertNotIn(b'Late Cert Passphrase Value', data)

    def test_split_registration_inside_native_output(self):
        stream = Mock()
        stream.read1.side_effect = [b'before \0ma', b'sk:6162', b'63\r\nabc after\n', b'']
        pending = deque()
        engine_log._drain(stream, pending, Condition())
        engine_log._save(self.log, pending, Condition())
        self.assertEqual(self.log.read_bytes(), b'before ' + engine_log._alias(b'abc') + b' after\n')
