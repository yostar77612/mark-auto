"""M14-A R2 stricter confirmation floors and physical first-snapshot allowance."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from test_m14_execution_stream import Native, attach
from test_trading_adapters import NOW
from test_trading_sdk_facade import QuoteType, QuoteVersion, Unit
from tests.market_time_fixtures import wall_clock


class ExecutionGenerationTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Native(3)
        module = SimpleNamespace(__version__=SDK_VERSION, Unit=Unit, QuoteType=QuoteType, QuoteVersion=QuoteVersion)
        self.owner = SharedSDKSession(ShioajiSDKFacade(self.sdk, module, environment=Environment.BROKER_SIMULATION))
        self.owner.login(api_key='offline-only', secret_key='offline-only')
        self.gw = attach(self.sdk, self.owner)
        self.addCleanup(self.owner.close)
        self.key = 'FAKE:0'

    def push(self, *, at):
        self.sdk.emit(datetime=at, simtrade=False)
        self.sdk.book(datetime=wall_clock(at))

    def advance(self, milliseconds):
        self.sdk.clock.value += timedelta(milliseconds=milliseconds)

    def test_initial_native_pair_rejects_source_before_confirmation(self):
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        self.push(at=NOW - timedelta(milliseconds=1))
        self.assertIsNone(self.gw.latest(self.key))
        self.push(at=NOW)
        self.assertEqual(self.gw.latest(self.key).source_at, NOW)

    def test_prior_native_emitter_never_counts_equal_or_possible_clock_lead(self):
        receipt = self.gw.subscribe((self.key,))
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        for n in (0, 1000, 2000):
            moment = NOW + timedelta(milliseconds=n)
            self.sdk.clock.value = moment
            self.push(at=moment)
            self.assertIsNone(self.gw.latest(self.key))
        self.advance(1)
        self.push(at=self.sdk.clock.now())
        self.assertEqual(self.gw.latest(self.key).source_at, self.sdk.clock.now())
        self.assertEqual(self.gw.subscriptions[receipt.subscription_id], (self.key,))
        self.assertEqual(sum(row[:3] == ('subscribe', '0', QuoteType.Tick) for row in self.sdk.calls), 1)

    def test_physical_reattachment_rejects_delayed_native_dispatch_and_equality(self):
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        self.push(at=NOW)
        self.assertEqual(self.gw.latest(self.key).source_at, NOW)
        self.gw.disconnect()
        self.advance(4000)
        self.gw = attach(self.sdk, self.owner)
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        for offset in (0, 4000, 5000, 6000):
            moment = NOW + timedelta(milliseconds=offset)
            if moment > self.sdk.clock.now():
                self.sdk.clock.value = moment
            self.push(at=moment)
            self.assertIsNone(self.gw.latest(self.key))
        self.advance(1)
        self.push(at=self.sdk.clock.now())
        self.assertEqual(self.gw.latest(self.key).source_at, self.sdk.clock.now())

    def test_attempted_partial_pair_needs_new_evidence_after_ack(self):
        self.sdk.fail.add(('0', QuoteType.BidAsk))
        self.assertIn(self.key, self.gw.sync_quote_streams((self.key,)))
        self.push(at=NOW)
        self.sdk.fail.clear()
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        self.advance(2000)
        self.push(at=self.sdk.clock.now())
        self.assertIsNone(self.gw.latest(self.key))
        self.advance(1)
        self.push(at=self.sdk.clock.now())
        self.assertEqual(self.gw.latest(self.key).source_at, self.sdk.clock.now())

    def test_ack_loss_cannot_claim_ghost_book(self):
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        native_active = {('0', QuoteType.Tick), ('0', QuoteType.BidAsk)}
        original_sub, original_unsub = self.sdk.subscribe, self.sdk.unsubscribe
        lose_ack = [True]

        def sub(item, *, quote_type, version):
            native_active.add((item.code, quote_type))
            original_sub(item, quote_type=quote_type, version=version)

        def drop_then_fail(item, *, quote_type, version):
            native_active.discard((item.code, quote_type))
            original_unsub(item, quote_type=quote_type, version=version)
            if lose_ack[0] and quote_type == QuoteType.BidAsk:
                raise TimeoutError('ack lost')

        # The native release callable has already been prepared on the first
        # successful acquire. Replace only the behavior of fake transport
        # before acquisition in a newly detached/rematerialized controller.
        self.gw.disconnect()
        self.gw = attach(self.sdk, self.owner)
        native_active.clear()
        with patch.object(self.sdk, 'subscribe', new=sub), patch.object(self.sdk, 'unsubscribe', new=drop_then_fail):
            self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
            self.assertIn(self.key, self.gw.sync_quote_streams(()))
            self.assertNotIn(('0', QuoteType.BidAsk), native_active)
            self.assertIsInstance(self.gw.stream_quotes((self.key,))[self.key], DomainError)
            # Continued ambiguous release may refuse the new subscription. It
            # may never publish a pair with only the native tick still active.
            again = self.gw.sync_quote_streams((self.key,))
            self.assertIn(self.key, again)
            self.assertEqual(self.gw.bootstrap_quotes((self.key,)), {})
            lose_ack[0] = False
            self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
            self.assertEqual(native_active, {('0', QuoteType.Tick), ('0', QuoteType.BidAsk)})
            self.advance(2001)
            self.push(at=self.sdk.clock.now())
            self.assertEqual(self.gw.latest(self.key).source_at, self.sdk.clock.now())

    def test_same_physical_contract_alias_does_not_get_another_snapshot(self):
        self.assertEqual(self.gw.sync_quote_streams((self.key,)), {})
        self.assertIsNone(self.gw.bootstrap_quotes((self.key,))[self.key])
        self.sdk.trade(price=88)
        self.sdk.book(bid='87', ask='89')
        self.assertEqual(self.gw.latest(self.key).last, 88)
        self.gw.disconnect()
        alias = 'FAKE:semantic-alias'
        old = self.sdk.bindings
        self.sdk.bindings = tuple(replace(b, spec=replace(b.spec, instrument_id=alias)) if b.sdk_code == '0' else b for b in old)
        self.gw = attach(self.sdk, self.owner)
        self.assertEqual(self.gw.sync_quote_streams((alias,)), {})
        self.assertEqual(self.gw.bootstrap_quotes((alias,)), {})
        self.assertEqual(self.sdk.polls, [('0',)])
