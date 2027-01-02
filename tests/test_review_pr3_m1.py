import re
import sys
from pathlib import Path
from subprocess import Popen
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import context_client


class EngineLogTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.log = self.root / 'engine-startup.log'

    def launch(self, source):
        def child(args, **options):
            self.assertIn('--trading-engine', args)
            return Popen([sys.executable, '-B', '-u', '-c', source], **options)

        with (
            patch.object(context_client, '_probe_live', side_effect=FileNotFoundError),
            patch.object(context_client.subprocess, 'Popen', child),
            self.assertRaisesRegex(DomainError, 'startup_failed'),
        ):
            context_client.ensure_engine(self.root)
        process = context_client._STARTED.pop(self.root.resolve())
        if hasattr(process, 'log_writer'):
            process.log_writer.join(30)
            self.assertFalse(process.log_writer.is_alive())
        return process.returncode

    def test_python_native_split_and_crash(self):
        status = self.launch("""
import logging, os
from types import SimpleNamespace
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade, SDK_VERSION, Environment
client = SimpleNamespace(login=lambda **kw: [SimpleNamespace(person_id='person-X',account_id='acct-X')], activate_ca=lambda **kw: True)
client.list_accounts = lambda: [SimpleNamespace(person_id='person-Y',account_id='acct-Y')]
sdk = ShioajiSDKFacade(client, SimpleNamespace(__version__=SDK_VERSION),environment=Environment.BROKER_SIMULATION)
sdk.login(api_key='key-X',secret_key='secret-X',subscribe_trade=False)
sdk.list_accounts()
sdk.activate_ca(ca_path='fake', ca_passwd='pass-X',person_id='person-X')
print('python A123456789 1234567 api_key=fake-key next')
logging.warning('message AB12345678 B823456789 ca_passwd="fake pass" intact')
os.write(1,b'native A1234')
os.write(1,b'56789 1234567 secret_key=fake-secret after\\n')
os.write(2,b'known key-X secret-X pass-X person-X acct-X person-Y acct-Y finish\\n')
raise RuntimeError('startup failed')
""")
        self.assertNotEqual(status, 0)
        data = self.log.read_text()
        for value in (
            'A123456789',
            '1234567',
            'AB12345678',
            'B823456789',
            'fake-key',
            'fake pass',
            'fake-secret',
            'person-X',
            'acct-X',
            'person-Y',
            'acct-Y',
            'pass-X',
            'key-X',
            'secret-X',
        ):
            self.assertNotIn(value, data)
        for value in ('next', 'message', 'intact', 'after', 'finish', 'RuntimeError', 'File "<string>", line'):
            self.assertIn(value, data)
        self.assertEqual(re.search('python (\\S+)', data)[1], re.search('native (\\S+)', data)[1])

    def test_volume_and_abnormal_tail(self):
        self.assertEqual(self.launch("import os\nfor i in range(51200): os.write(1,b'x'*1023+b'\\n')\nos.write(2,b'last error'); os._exit(9)"), 9)
        files = list(self.root.glob('engine-startup.log*'))
        self.assertEqual(len(files), 4)
        self.assertTrue(all(0 < p.stat().st_size <= 2 * 1024 * 1024 for p in files))
        self.assertTrue(self.log.read_bytes().endswith(b'last error'))

    def test_unwritable_file_does_not_stop_child(self):
        self.log.mkdir()
        self.assertEqual(self.launch("import os\nfor i in range(100): os.write(1,b'x'*65536+b'\\n')"), 0)

    def test_oversize_record_cannot_leak_a_secret_suffix(self):
        self.assertEqual(self.launch("import os\nos.write(1,b'api_key='+b'x'*(3*1024*1024)+b'private-tail\\nnext record\\n')"), 0)
        data = self.log.read_bytes()
        self.assertNotIn(b'private-tail', data[-100:])
        self.assertIn(b'next record', data)

    def test_migration_denied_directory_does_not_stop_context_selection(self):
        self.log.write_bytes(b'A123456789\n')
        with (
            patch('pathlib.Path.open', side_effect=PermissionError),
            patch('pathlib.Path.unlink', side_effect=PermissionError),
            self.assertLogs(level='WARNING') as logs,
        ):
            context_client.RuntimeContextManager(self.root)
        self.assertEqual(len(logs.output), 1)

    def test_upgrade_every_environment(self):
        data = (b'A123456789 account_id=1234567 api_key=old-key\n' + (b'.' * 1023 + b'\n') * 85) * 65
        for root in (self.root, self.root / 'context-engines' / 'sim', self.root / 'context-engines' / 'live'):
            root.mkdir(parents=True, exist_ok=True)
            (root / self.log.name).write_bytes(data)
        context_client.RuntimeContextManager(self.root)
        for path in self.root.rglob(self.log.name):
            files = list(path.parent.glob('engine-startup.log*'))
            self.assertLessEqual(len(files), 4)
            self.assertTrue(all(p.stat().st_size <= 2 * 1024 * 1024 for p in files))
            output = b''.join(p.read_bytes() for p in files)
            self.assertEqual(output.count(b'\n'), data.count(b'\n'))
            self.assertEqual(len(re.findall(rb'A123456789|1234567|old-key', output)), 0)

    def test_failed_upgrade_keeps_original(self):
        self.log.write_bytes(b'A123456789\n')
        with patch('os.replace', side_effect=PermissionError), self.assertLogs(level='WARNING') as logs:
            context_client.RuntimeContextManager(self.root)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.log.read_bytes(), b'A123456789\n')
