"""Current-lease older regular trade evidence is diagnostic, never market authority."""

from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.domain.models import Environment
from test_m14_execution_stream import Native, attach
from test_trading_adapters import NOW
from test_trading_sdk_facade import QuoteType, QuoteVersion, Unit
from tests.market_time_fixtures import wall_clock


class OlderTradeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Native(2)
        module = SimpleNamespace(__version__=SDK_VERSION, Unit=Unit, QuoteType=QuoteType, QuoteVersion=QuoteVersion)
        self.owner = SharedSDKSession(ShioajiSDKFacade(self.sdk, module, environment=Environment.BROKER_SIMULATION))
        self.owner.login(api_key='offline-only', secret_key='offline-only')
        self.gw = attach(self.sdk, self.owner)
        self.addCleanup(self.owner.close)
        self.key = 'FAKE:0'

    def ready(self):
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        self.sdk.clock.value += timedelta(seconds=10)
        self.sdk.trade()
        self.sdk.book()
        self.assertEqual(self.gw.latest(self.key).source_at, self.sdk.clock.now())

    def old(self, offset, **kwargs):
        self.sdk.emit(datetime=NOW + timedelta(seconds=offset), simtrade=kwargs.pop('simtrade', False), **kwargs)

    def test_strict_older_regular_trade_drains_once_without_price_mutation_or_native_io(self):
        self.ready()
        before = self.gw.latest(self.key)
        calls = (len(self.sdk.calls), len(self.sdk.polls))
        # Even under lots of older observations keep one bounded value per id.
        with self.assertNoLogs('quantlab.trading', level='WARNING'):
            for _ in range(50):
                self.old(9)
                self.old(7, close=106)
            self.assertEqual(self.gw.drain_quote_older_trades((self.key, 'unknown')), {self.key: NOW + timedelta(seconds=7)})
            self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})
            self.assertEqual(self.gw.latest(self.key), before)
        self.assertEqual((len(self.sdk.calls), len(self.sdk.polls)), calls)

    def test_unknown_equal_book_trial_and_prior_emitter_are_not_older_trade_evidence(self):
        self.ready()
        before = self.gw.latest(self.key)
        self.old(10, close=105)  # equal source is a duplicate, not older telemetry
        self.old(-1)  # prior to even the first confirmed physical subscription
        self.old(8, simtrade=True)
        self.sdk.book(datetime=wall_clock(NOW + timedelta(seconds=8)))  # older book is not an older trade
        self.sdk.emit('unknown', datetime=NOW + timedelta(seconds=8), simtrade=False)
        self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})
        self.assertEqual(self.gw.latest(self.key), before)
        self.old(8, close=None)  # malformed old payload cannot manufacture valid diagnostics
        self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})

    def test_no_diagnostic_for_previous_attachment_or_release_uncertain_generation(self):
        self.ready()
        self.old(9)
        self.gw.client.logout()
        self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})
        self.sdk.clock.value += timedelta(seconds=5)
        self.gw = attach(self.sdk, self.owner)
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        self.old(9)
        self.sdk.clock.value += timedelta(seconds=3)
        self.sdk.trade()
        self.sdk.book()
        self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})

    def test_inflight_read_of_old_diagnostic_fenced_by_reacquire(self):
        original_unsubscribe = self.sdk.unsubscribe
        lose_ack = [True]

        def release(item, *, quote_type, version):
            original_unsubscribe(item, quote_type=quote_type, version=version)
            if lose_ack[0] and quote_type == QuoteType.BidAsk:
                raise TimeoutError('offline lost acknowledgement')

        with patch.object(self.sdk, 'unsubscribe', new=release):
            self.ready()
            self.old(8)
            joined = self.gw._execution_stream.join
            original = joined.drain_older_trades

            def cross(ids):
                observed = original(ids)
                self.assertEqual(observed, {self.key: NOW + timedelta(seconds=8)})
                self.assertIn(self.key, self.gw.sync_quote_streams(()))
                lose_ack[0] = False
                self.sdk.clock.value += timedelta(seconds=4)
                self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
                return observed

            with patch.object(joined, 'drain_older_trades', new=cross):
                self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})
            self.assertEqual(self.gw.drain_quote_older_trades((self.key,)), {})
