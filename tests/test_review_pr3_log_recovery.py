from collections import deque
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Condition
from unittest import TestCase
from unittest.mock import patch

from quantlab.trading.runtime import context_client, engine_log


class LogRecoveryTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.log = self.root / 'engine-startup.log'

    def test_retry_masks_history_rotated_after_failed_upgrade(self):
        self.log.write_bytes(b'old A123456789\n')
        with patch('os.replace', side_effect=PermissionError), self.assertLogs(engine_log.__name__):
            engine_log.upgrade(self.root)
        with patch.object(engine_log, '_LIMIT', 128):
            engine_log._save(self.log, deque([(b'.' * 115 + b'new line\n', ()), (b'', ())]), Condition())
        self.assertIn(b'A123456789', (self.root / 'engine-startup.log.1').read_bytes())
        engine_log.upgrade(self.root)
        history = b''.join(p.read_bytes() for p in self.root.glob('engine-startup.log*'))
        self.assertNotIn(b'A123456789', history)
        self.assertIn(b'old ', history)
        self.assertIn(b'new line', history)

    def test_nul_preserves_native_crash_tail(self):
        child = r"import os; os.write(2, b'native\0 abort: LAST-ERROR'); os._exit(9)"
        process = context_client.start_logged(self.root, [sys.executable, '-B', '-c', child])
        self.assertEqual(process.wait(30), 9)
        process.log_writer.join(30)
        self.assertEqual(self.log.read_bytes(), b'native\0 abort: LAST-ERROR')

    def test_nul_does_not_bypass_oversize_limit(self):
        pending = deque()
        stream = BytesIO(b'before\0' + b'p' * (3 * 1024 * 1024) + b'\nnext\n')
        engine_log._drain(stream, pending, Condition())
        engine_log._save(self.log, pending, Condition())
        self.assertLess(self.log.stat().st_size, 100)
        self.assertIn(b'next', self.log.read_bytes())

    def test_dead_logger_does_not_break_print_or_fake_sdk(self):
        child = """
import sys
from types import SimpleNamespace
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade, SDK_VERSION, Environment
client = SimpleNamespace(login=lambda **kw: [], activate_ca=lambda **kw: True)
sdk = ShioajiSDKFacade(client, SimpleNamespace(__version__=SDK_VERSION), environment=Environment.BROKER_SIMULATION)
print('x' * 100000, flush=True)
print('error', file=sys.stderr, flush=True)
sdk.login(api_key='fake-key', secret_key='fake-secret', subscribe_trade=False)
sdk.activate_ca(ca_path='fake', ca_passwd='fake-pass', person_id='fake-id')
"""

        def launch_after_kill(*args, **kwargs):
            logger.kill()
            logger.wait(30)
            return subprocess_runner(*args, **kwargs)

        subprocess_runner = subprocess.Popen

        def start_logger(*args, **kwargs):
            nonlocal logger
            logger = subprocess_runner(*args, **kwargs)
            return logger

        logger = None
        with patch.object(context_client, 'Popen', start_logger), patch.object(subprocess, 'Popen', launch_after_kill):
            process = context_client.start_logged(self.root, [sys.executable, '-B', '-c', child])
        self.assertEqual(process.wait(30), 0)
        process.log_writer.join(30)
        self.assertIn(b'Engine log process exited', self.log.read_bytes())

    def test_cp950_registered_value(self):
        child = r"""
import sys
from quantlab.trading.adapters.shioaji.sdk_facade import _register_log_values
sys.stdout.reconfigure(encoding='cp950')
value = '\u6e2c\u8a66-fake'
_register_log_values(value)
print('before', value, 'after')
"""
        process = context_client.start_logged(self.root, [sys.executable, '-B', '-c', child])
        self.assertEqual(process.wait(30), 0)
        process.log_writer.join(30)
        data = self.log.read_bytes()
        self.assertNotIn('\u6e2c\u8a66-fake'.encode('cp950'), data)
        self.assertIn(b'after', data)

    def test_failed_upgrade_records_warning_without_changing_original(self):
        self.log.write_bytes(b'old A123456789\n')
        with patch('os.replace', side_effect=PermissionError), self.assertLogs(engine_log.__name__):
            engine_log.upgrade(self.root)
        self.assertEqual(self.log.read_bytes(), b'old A123456789\n')
        history = b''.join(p.read_bytes() for p in self.root.glob('engine-startup.log*'))
        self.assertIn(b'Engine log upgrade failed (PermissionError)', history)

    def test_transient_write_error_records_warning(self):
        pending = deque([(b'line\n', ()), (b'', ())])
        original = Path.open

        def fail_once(path, *args, **kwargs):
            if not path.exists():
                path.touch()
                raise PermissionError
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', fail_once), self.assertLogs(engine_log.__name__):
            engine_log._save(self.log, pending, Condition())
        self.assertIn(b'Engine log unavailable (PermissionError)', self.log.read_bytes())

    def test_failed_retry_preserves_rotated_history(self):
        self.log.write_bytes(b'current\n')
        backup = self.root / 'engine-startup.log.1'
        backup.write_bytes(b'older A123456789\n')
        with patch('os.replace', side_effect=PermissionError), self.assertLogs(engine_log.__name__):
            engine_log.upgrade(self.root)
        self.assertIn(b'older', backup.read_bytes())
