import errno
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from quantlab.trading.runtime import context_client, engine_log
from desktop_app.features.trading.notice_feed import ToastRules
from tests.test_m12_notice_ui import START, notice


class ToastTests(TestCase):
    def test_urgent_trading_toast_warns_about_stopped_checks(self):
        row = notice('BACKGROUND_FAULT', level='URGENT', subject='TRADING', detail='private')
        (toast,) = ToastRules(START).take((row,))
        self.assertIn('停損檢查目前沒有執行', toast.body)
        self.assertNotIn('private', toast.body)


class LogTests(TestCase):
    @skipUnless(os.name == 'nt', 'Windows pipe semantics')
    def test_empty_pipe_does_not_need_errno_translation(self):
        for closed in (False, True):
            read, write = os.pipe()
            with os.fdopen(read, 'rb', buffering=0) as registrations, os.fdopen(write, 'wb') as sender:
                with patch.object(registrations, 'read', side_effect=OSError(errno.EINVAL, 'empty pipe')):
                    if closed:
                        sender.close()
                    pending = []
                    engine_log._drain(BytesIO(b'error\n'), registrations, pending, Condition())
                    self.assertEqual(pending, [(b'error\n', ()), (b'', ())])

    def test_diagnostics_survive_masking(self):
        line = (
            rb'manual_account_observation_required ShioajiMarketDataQueryUsageLimitError '
            rb'evaluate_intraday_research_model sinopac-1234abcd1234abcd1234abcd '
            rb'C:\long-directory-name-for-engine-1234\file.py'
        )
        self.assertEqual(engine_log._mask(line), line)
        token = b'abcd1234' * 5
        self.assertNotIn(token, engine_log._mask(token))

    def test_registered_field_values_keep_one_alias_and_punctuation(self):
        for value in (b'my pass', b'abc;123', b'key-X'):
            with self.subTest(value=value):
                alias = engine_log._mask(value, (value,))
                self.assertNotIn(value, alias)
                masked = engine_log._mask(b'ca_passwd=' + value + b'. next', (value,))
                self.assertEqual(masked, b'ca_passwd=' + alias + b'. next')
                self.assertEqual(engine_log._mask(masked), masked)

    def test_fresh_directory_is_marked_before_first_log(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            engine_log.upgrade(root)
            self.assertTrue((root / '.engine-log-v1').is_file())

    def test_failed_startup_waits_for_log_writer(self):
        with TemporaryDirectory() as folder, patch.object(context_client, '_probe_live', side_effect=FileNotFoundError):
            root = Path(folder).resolve()
            process = Mock()
            process.poll.return_value = 1
            self.addCleanup(context_client._STARTED.pop, root, None)
            with patch.object(context_client, 'start_logged', return_value=process), self.assertRaisesRegex(context_client.DomainError, 'startup_failed'):
                context_client.ensure_engine(root)
            process.log_writer.join.assert_called_once_with(timeout=2)

    def test_shutdown_waits_for_log_writer(self):
        with TemporaryDirectory() as folder, patch.object(context_client, 'ContextIpcFacade'):
            root = Path(folder).resolve()
            process = Mock()
            process.wait.return_value = 0
            with patch.dict(context_client._STARTED, {root: process}):
                context_client.shutdown(root)
            process.log_writer.join.assert_called_once_with(timeout=2)
