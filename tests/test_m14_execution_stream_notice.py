"""Notice-only book evidence, separated from executable price and physical owner changes."""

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


class BookNoticeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Native(3)
        module = SimpleNamespace(__version__=SDK_VERSION, Unit=Unit, QuoteType=QuoteType, QuoteVersion=QuoteVersion)
        self.owner = SharedSDKSession(ShioajiSDKFacade(self.sdk, module, environment=Environment.BROKER_SIMULATION))
        self.owner.login(api_key='offline-only', secret_key='offline-only')
        self.gw = attach(self.sdk, self.owner)
        self.addCleanup(self.owner.close)
        self.stock = 'TWSE:0050'
        self.fut = 'FAKE:0'

    def test_new_book_receipt_is_not_a_new_execution_quote_or_native_query(self):
        keys = (self.stock, self.fut)
        self.assertEqual(self.gw.sync_quote_streams(keys), {})
        self.assertEqual(self.gw.bootstrap_quotes(keys), dict.fromkeys(keys))
        self.assertEqual(self.sdk.polls, [('0050', '0')])
        self.assertEqual(self.gw.quote_book_activity(keys), {})  # RPC seed isn't stream evidence
        self.sdk.book('0050')
        self.assertEqual(self.gw.quote_book_activity(keys), {})  # no actual trade yet
        self.assertIsNone(self.gw.latest(self.stock))
        self.sdk.trade('0050', price=88)
        original_quote = self.gw.latest(self.stock)
        self.assertEqual((original_quote.source_at, original_quote.last), (NOW, 88))
        self.assertEqual(self.gw.quote_book_activity(keys), {self.stock: NOW})
        self.sdk.clock.value += timedelta(seconds=45)
        self.sdk.book('0050')
        total = (len(self.sdk.calls), len(self.sdk.polls))
        for _ in range(5):
            self.assertEqual(self.gw.quote_book_activity((*keys, 'unknown')), {self.stock: self.sdk.clock.now()})
            self.assertEqual(self.gw.latest(self.stock).source_at, original_quote.source_at)
            self.assertEqual(self.gw.latest(self.stock).received_at, original_quote.received_at)
        self.assertEqual((len(self.sdk.calls), len(self.sdk.polls)), total)
        self.assertEqual(self.gw.bootstrap_quotes(keys), {})

    def test_fresh_receipt_of_delayed_book_does_not_hide_interruption(self):
        self.assertEqual(self.gw.sync_quote_streams((self.stock,)), {})
        self.sdk.trade('0050')
        self.sdk.book('0050')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {self.stock: NOW})
        self.sdk.clock.value += timedelta(seconds=60)
        # Native delivery is now, and the book source advances monotonically,
        # but the remote observation was already more than 30 seconds old.
        self.sdk.book('0050', datetime=wall_clock(NOW + timedelta(seconds=1)), bid='99', ask='103')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {})
        self.assertEqual((self.gw.latest(self.stock).source_at, self.gw.latest(self.stock).received_at), (NOW, NOW))
        self.assertEqual((self.gw.latest(self.stock).bid, self.gw.latest(self.stock).ask), (99, 103))
        # Exactly 30 seconds remains the existing inclusive freshness edge.
        self.sdk.book('0050', datetime=wall_clock(self.sdk.clock.now() - timedelta(seconds=30)))
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {self.stock: self.sdk.clock.now()})
        self.sdk.clock.value += timedelta(milliseconds=1)
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {})
        self.sdk.book('0050')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {self.stock: self.sdk.clock.now()})

    def test_trial_old_one_sided_locked_and_suspended_book_cannot_fake_health(self):
        self.assertEqual(self.gw.sync_quote_streams((self.stock,)), {})
        self.sdk.trade('0050')
        self.sdk.book('0050')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {self.stock: NOW})
        self.sdk.clock.value += timedelta(seconds=2)
        self.sdk.book('0050', simtrade=True)
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {self.stock: NOW})
        self.sdk.clock.value += timedelta(seconds=2)
        self.sdk.book('0050', ask='0')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {})
        self.sdk.clock.value += timedelta(seconds=2)
        self.sdk.book('0050', suspend=True)
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {})
        self.sdk.clock.value += timedelta(seconds=2)
        self.sdk.book('0050')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {})  # missing current post-halt trade
        self.sdk.trade('0050')
        self.assertEqual(self.gw.quote_book_activity((self.stock,)), {self.stock: self.sdk.clock.now()})

    def test_unconfirmed_subscription_and_shared_owner_detach_cannot_report_health(self):
        self.sdk.fail.add(('0', QuoteType.BidAsk))
        self.assertIn(self.fut, self.gw.sync_quote_streams((self.fut,)))
        self.sdk.trade()
        self.sdk.book()
        self.assertEqual(self.gw.quote_book_activity((self.fut,)), {})
        self.sdk.fail.clear()
        self.assertEqual(self.gw.sync_quote_streams((self.fut,)), {})
        self.assertEqual(self.gw.quote_book_activity((self.fut,)), {})
        self.sdk.clock.value += timedelta(milliseconds=2001)
        self.sdk.trade()
        self.sdk.book()
        self.assertEqual(self.gw.quote_book_activity((self.fut,)), {self.fut: self.sdk.clock.now()})
        self.gw.client.logout()  # bypass adapter disconnect; actual attached owner is now absent
        self.assertEqual(self.gw.quote_book_activity((self.fut,)), {})

    def test_notice_read_in_flight_cannot_cross_release_uncertainty_and_reacquire(self):
        original_unsubscribe = self.sdk.unsubscribe
        lose_ack = [True]

        def release(item, *, quote_type, version):
            original_unsubscribe(item, quote_type=quote_type, version=version)
            if lose_ack[0] and quote_type == QuoteType.BidAsk:
                raise TimeoutError('offline lost acknowledgement')

        with patch.object(self.sdk, 'unsubscribe', new=release):
            self.assertEqual(self.gw.sync_quote_streams((self.fut,)), {})
            self.sdk.trade()
            self.sdk.book()
            self.assertEqual(self.gw.quote_book_activity((self.fut,)), {self.fut: NOW})
            joined = self.gw._execution_stream.join
            original = joined.notice_book_received

            def crossed(key):
                receipt = original(key)
                self.assertEqual(receipt, NOW)
                self.assertIn(key, self.gw.sync_quote_streams(()))
                lose_ack[0] = False
                self.sdk.clock.value += timedelta(seconds=4)
                self.assertEqual(self.gw.sync_quote_streams((key,)), {})
                # Return the evidence read before the old publication retired.
                return receipt

            with patch.object(joined, 'notice_book_received', new=crossed):
                self.assertEqual(self.gw.quote_book_activity((self.fut,)), {})
            self.assertEqual(self.gw.quote_book_activity((self.fut,)), {})
            self.sdk.clock.value += timedelta(milliseconds=2001)
            self.sdk.trade()
            self.sdk.book()
            self.assertEqual(self.gw.quote_book_activity((self.fut,)), {self.fut: self.sdk.clock.now()})
