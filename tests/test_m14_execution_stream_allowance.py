"""A real empty one-shot batch warns exactly once; a quiet or failed stream doesn't."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from test_m14_execution_stream import Native, attach
from test_trading_sdk_facade import QuoteType, QuoteVersion, Unit


_LOG = 'quantlab.trading.adapters.shioaji.market_data'
_WARNING = 'Quotes: an empty answer for %s contracts; the daily market-data allowance may be used up'


class BootstrapAllowanceTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Native(6)
        module = SimpleNamespace(__version__=SDK_VERSION, Unit=Unit, QuoteType=QuoteType, QuoteVersion=QuoteVersion)
        self.owner = SharedSDKSession(ShioajiSDKFacade(self.sdk, module, environment=Environment.BROKER_SIMULATION))
        self.owner.login(api_key='offline-only', secret_key='offline-only')
        self.gw = attach(self.sdk, self.owner)
        self.addCleanup(self.owner.close)

    def empty(self, contracts, *, timeout):
        self.sdk.polls.append(tuple(c.code for c in contracts))
        return []

    def test_actual_empty_five_code_batch_warns_once_and_never_retries(self):
        keys = tuple(f'FAKE:{i}' for i in range(5))
        self.assertEqual(self.gw.sync_quote_streams(keys), {})
        with self.assertNoLogs(_LOG, level='WARNING'):
            self.assertEqual(self.gw.stream_quotes(keys), dict.fromkeys(keys))
        with patch.object(self.sdk, 'snapshots', new=self.empty), self.assertLogs(_LOG, level='WARNING') as logs:
            self.assertEqual(self.gw.bootstrap_quotes(keys), dict.fromkeys(keys))
        self.assertEqual([r.getMessage() for r in logs.records], [_WARNING % 5])
        self.assertEqual(self.sdk.polls, [('0', '1', '2', '3', '4')])
        with self.assertNoLogs(_LOG, level='WARNING'):
            for _ in range(8):
                self.assertEqual(self.gw.sync_quote_streams(keys), {})
                self.assertEqual(self.gw.bootstrap_quotes(keys), {})
                self.assertEqual(self.gw.stream_quotes(keys), dict.fromkeys(keys))
        self.assertEqual(len(self.sdk.polls), 1)

    def test_warning_count_is_actual_sent_contracts_not_requested_ids(self):
        keys = ('FAKE:0', 'FAKE:1')
        self.assertEqual(self.gw.sync_quote_streams(keys), {})
        original = self.sdk.contracts.info

        def resolve(item):
            if item.code == '1':
                raise RuntimeError('raw-private-fixture')
            return original(item)

        with (
            patch.object(self.sdk.contracts, 'info', new=resolve),
            patch.object(self.sdk, 'snapshots', new=self.empty),
            self.assertLogs(_LOG, level='WARNING') as logs,
        ):
            answer = self.gw.bootstrap_quotes(keys)
        self.assertIsNone(answer[keys[0]])
        self.assertIsInstance(answer[keys[1]], DomainError)
        self.assertEqual(self.sdk.polls, [('0',)])
        self.assertEqual([r.getMessage() for r in logs.records], [_WARNING % 1])

    def test_prior_empty_batch_does_not_make_failed_request_or_no_attempt_warn(self):
        key = 'FAKE:0'
        self.assertEqual(self.gw.sync_quote_streams((key,)), {})
        with patch.object(self.sdk, 'snapshots', new=self.empty), self.assertLogs(_LOG, level='WARNING'):
            self.gw.bootstrap_quotes((key,))
        keys = (key, 'FAKE:1', 'FAKE:2')
        self.assertEqual(self.gw.sync_quote_streams(keys), {})
        with patch.object(self.sdk, 'snapshots', side_effect=TimeoutError('raw vendor string')) as failed, self.assertNoLogs(_LOG, level='WARNING'):
            value = self.gw.bootstrap_quotes(('FAKE:1',))
            self.assertIsInstance(value['FAKE:1'], DomainError)
            self.assertEqual(self.gw.bootstrap_quotes(('FAKE:1',)), {})
            self.assertEqual(failed.call_count, 1)
        with patch.object(self.sdk.contracts, 'info', side_effect=RuntimeError('failed contract resolution')), self.assertNoLogs(_LOG, level='WARNING'):
            self.assertIsInstance(self.gw.bootstrap_quotes(('FAKE:2',))['FAKE:2'], DomainError)
            self.assertEqual(self.gw.bootstrap_quotes(('FAKE:2',)), {})
        self.assertEqual(self.sdk.polls, [('0',)])
