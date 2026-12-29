"""Actual gateway/shared-facade callback path with only in-memory SDK objects."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.gateway import ShioajiAdapter
from quantlab.trading.adapters.shioaji.market_data import OneSidedQuote
from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION, InstrumentBinding
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.adapters.shioaji.stock_grid import StockGridEvidence, TWD_ETF_BANDS, TWD_ETF_RULE
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from shioaji_tick_fakes import TickResolver, TickSDK
from test_trading_adapters import NOW, MutableClock, instrument
from test_trading_sdk_facade import QuoteType, QuoteVersion, Unit, contract
from tests.market_time_fixtures import wall_clock, wall_ns


class Native(TickSDK):
    """No network, order, balance, margin, status or other account-query methods."""

    def __init__(self, count):
        self.clock = MutableClock()
        self.fail, self.polls = set(), []
        self.block, self.release, self.inside = False, Event(), Event()
        future = instrument(Market.INDEX_FUTURE)
        futures = tuple(replace(future, instrument_id=f'FAKE:{n}') for n in range(count))
        super().__init__(futures)
        stock = replace(instrument(), price_bands=TWD_ETF_BANDS, tick_rule_id=TWD_ETF_RULE)
        grid = StockGridEvidence(
            '0050', 'TSE', 'TWD_ETF', 'TW0000050004', 'CEOGEU', 'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2', '2026-10-23', 'a' * 64, NOW
        )
        self.bindings = (InstrumentBinding(stock, '0050', grid), *(InstrumentBinding(spec, str(n)) for n, spec in enumerate(futures)))

    def login(self, **kwargs):
        self.calls.append(('fake_login',))
        return []

    def get(self, code):
        return contract(code, futures=code != '0050')

    def info(self, item):
        if item.code == '0050':
            return SimpleNamespace(**vars(item), currency='TWD', unit=1000, trading_suspended=False)
        return super().info(item)

    def subscribe(self, item, *, quote_type, version):
        super().subscribe(item, quote_type=quote_type, version=version)
        if (item.code, quote_type) in self.fail:
            raise TimeoutError('untrusted SDK message')

    def set_on_bidask_stk_v1_callback(self, callback, *, bind):
        assert bind is False
        self.callbacks['bidask_stk'] = callback

    def set_on_bidask_fop_v1_callback(self, callback, *, bind):
        assert bind is False
        self.callbacks['bidask_fop'] = callback

    def snapshots(self, contracts, *, timeout):
        self.polls.append(tuple(item.code for item in contracts))
        if self.block:
            self.inside.set()
            if not self.release.wait(3):
                raise AssertionError('test failed to release blocked synthetic snapshot')
        return [SimpleNamespace(code=item.code, ts=wall_ns(self.clock.now()), close='88', buy_price='87', sell_price='89') for item in reversed(contracts)]

    def trade(self, code='0', *, price=101, **kw):
        self.emit(
            code, kind='stk' if code == '0050' else 'fop', simtrade=False, intraday_odd=False, suspend=False, datetime=self.clock.now(), close=price, **kw
        )

    def book(self, code='0', *, bid='100', ask='102', **kw):
        row = SimpleNamespace(
            code=code, datetime=wall_clock(self.clock.now()), simtrade=False, suspend=False, intraday_odd=False, bid_price=[bid], ask_price=[ask]
        )
        for k, v in kw.items():
            setattr(row, k, v)
        self.callbacks['bidask_stk' if code == '0050' else 'bidask_fop'](row)


def attach(native, owner):
    adapter = ShioajiAdapter(
        owner.consumer('execution'),
        native.clock,
        Environment.BROKER_SIMULATION,
        {},
        native.bindings,
        (),
        {},
        sdk_version=SDK_VERSION,
        read_only=False,
        session_resolver=TickResolver(),
        quote_version='v1',
    )
    adapter.attach_authenticated()
    return adapter


class ExecutionGatewayTests(unittest.TestCase):
    def setUp(self):
        self.sdk = Native(110)
        module = SimpleNamespace(__version__=SDK_VERSION, Unit=Unit, QuoteType=QuoteType, QuoteVersion=QuoteVersion)
        self.owner = SharedSDKSession(ShioajiSDKFacade(self.sdk, module, environment=Environment.BROKER_SIMULATION))
        self.owner.login(api_key='offline-only', secret_key='offline-only')
        self.gw = attach(self.sdk, self.owner)
        self.addCleanup(self.owner.close)

    def test_execution_gateway_is_cache_only_even_before_first_subscription(self):
        with self.assertRaises(DomainError):
            self.gw.latest('FAKE:0')
        self.assertIsInstance(self.gw.latest_many(('FAKE:0',))['FAKE:0'], DomainError)
        self.assertEqual(self.sdk.polls, [])

    def test_partial_failure_cannot_seed_new_pair_with_old_half(self):
        key = 'FAKE:0'
        self.sdk.fail.add(('0', QuoteType.BidAsk))
        self.assertIn(key, self.gw.sync_quote_streams((key,)))
        self.sdk.trade()
        self.sdk.book()
        self.sdk.fail.clear()
        self.assertEqual(self.gw.sync_quote_streams((key,)), {})
        self.assertIsNone(self.gw.latest(key))
        # Retry has possible prior native ingress. Supply truly post-cutoff
        # messages rather than refreshing the pre-confirmation half.
        self.sdk.clock.value += timedelta(milliseconds=2001)
        self.sdk.book()
        self.assertIsNone(self.gw.latest(key))
        self.sdk.trade()
        self.assertEqual(self.gw.latest(key).last, 101)

    def test_snapshot_never_reports_across_current_session_or_clock_reversal(self):
        key = 'FAKE:0'
        self.assertEqual(self.gw.sync_quote_streams((key,)), {})
        self.assertIsNone(self.gw.bootstrap_quotes((key,))[key])
        self.sdk.trade(price=88)
        self.sdk.book(bid='87', ask='89')
        self.assertEqual((self.gw.latest(key).last, self.gw.latest(key).source_at), (88, NOW))
        self.sdk.clock.value -= timedelta(seconds=1)
        self.assertIsNone(self.gw.latest(key))
        self.sdk.clock.value += timedelta(days=1)
        self.assertIsNone(self.gw.latest(key))

    def test_delayed_first_trade_cannot_regress_snapshot_source(self):
        key = 'FAKE:0'
        self.assertEqual(self.gw.sync_quote_streams((key,)), {})
        self.sdk.clock.value += timedelta(seconds=3)
        self.assertIsNone(self.gw.bootstrap_quotes((key,))[key])
        self.sdk.emit(datetime=NOW - timedelta(seconds=1), simtrade=False)
        self.sdk.book()
        self.assertIsNone(self.gw.latest(key))  # genuinely pre-lease input
        accepted = NOW + timedelta(seconds=2)
        self.sdk.emit(datetime=accepted, simtrade=False, close=88)
        self.assertEqual((self.gw.latest(key).source_at, self.gw.latest(key).last), (accepted, 88))
        self.sdk.emit(datetime=NOW + timedelta(seconds=1), simtrade=False, close=87)
        self.assertEqual((self.gw.latest(key).source_at, self.gw.latest(key).last), (accepted, 88))
        self.sdk.trade()
        self.assertEqual(self.gw.latest(key).source_at, NOW + timedelta(seconds=3))
        self.assertEqual(self.sdk.polls, [('0',)])

    def test_late_push_during_snapshot_calendar_read_suppresses_seed(self):
        key = 'FAKE:0'
        self.assertEqual(self.gw.sync_quote_streams((key,)), {})
        resolver = self.gw.session_resolver
        original = resolver.session_at
        entered = []

        def interrupt(key, at):
            entered.append((key, at))
            self.sdk.book()
            return original(key, at)

        with patch.object(resolver, 'session_at', new=interrupt):
            self.assertIsNone(self.gw.bootstrap_quotes((key,))[key])
        self.assertEqual(entered, [(key, NOW)])
        self.assertIsNone(self.gw.latest(key))
        self.sdk.trade(price=88)
        self.assertEqual((self.gw.latest(key).last, self.gw.latest(key).source_at), (88, NOW))
        self.assertEqual(self.sdk.polls, [('0',)])

    def test_two_markets_one_native_tick_independent_quotes_and_exact_bar_ticks(self):
        gw, sdk = self.gw, self.sdk
        stock, fut = 'TWSE:0050', 'FAKE:0'
        bar = gw.subscribe((fut,))
        self.assertEqual(gw.sync_quote_streams((stock, fut)), {})
        for code in ('0', '0050'):
            self.assertEqual([c[2] for c in sdk.calls if c[:2] == ('subscribe', code)], [QuoteType.Tick, QuoteType.BidAsk])
        expected_ticks = []
        # The existing physical bar tick makes this pair's first generation
        # ambiguous until the post-ACK clock-uncertainty floor passes.
        sdk.clock.value += timedelta(seconds=2)
        for n in range(4):
            sdk.clock.value += timedelta(seconds=1)
            for code in ('0', '0050'):
                sdk.trade(code, price=101 + n)
                sdk.book(code)
            expected_ticks.append((Decimal(101 + n), 1, sdk.clock.now(), sdk.clock.now()))
            answers = gw.stream_quotes((stock, fut))
            for value in answers.values():
                self.assertEqual((value.last, value.bid, value.ask, value.received_at), (101 + n, 100, 102, sdk.clock.now()))
        ticks = gw.drain_ticks(100)
        self.assertEqual([(t.price, t.volume, t.source_at, t.received_at) for t in ticks], expected_ticks)
        self.assertEqual([t.instrument_id for t in ticks], [fut] * 4)
        self.assertEqual(gw.drain_ticks(2), ())
        gw.unsubscribe(bar.subscription_id)
        self.assertFalse([c for c in sdk.calls if c[:2] == ('unsubscribe', '0')])
        self.assertEqual(gw.latest(fut).last, 104)
        self.assertFalse(sdk.polls)

    def test_bootstrap_batches_once_uses_original_times_and_never_resurfaces(self):
        gw, sdk = self.gw, self.sdk
        a, b = 'FAKE:0', 'FAKE:1'
        self.assertEqual(gw.sync_quote_streams((a, b)), {})
        self.assertEqual(gw.bootstrap_quotes((b, a)), dict.fromkeys((b, a)))
        self.assertEqual(sdk.polls, [('1', '0')])
        sdk.trade('1', price=88)
        sdk.book('1', bid='87', ask='89')
        self.assertEqual(gw.latest(b).last, 88)
        sdk.clock.value += timedelta(seconds=23)
        self.assertEqual(gw.latest(b).received_at, NOW)
        self.assertIsNone(gw.latest(a))
        sdk.book()
        self.assertIsNone(gw.latest(a))
        sdk.trade()
        self.assertEqual(gw.latest_many((a,))[a].last, 101)
        sdk.clock.value += timedelta(seconds=1)
        sdk.book(ask='0')
        self.assertIsInstance(gw.stream_quotes((a,))[a], OneSidedQuote)
        sdk.clock.value += timedelta(seconds=1)
        sdk.book(bid='400', ask='2')
        self.assertIsNone(gw.latest(a))
        self.assertEqual(gw.bootstrap_quotes((a, b)), {})
        self.assertEqual(gw.sync_quote_streams((b,)), {})
        self.assertEqual(gw.sync_quote_streams((a, b)), {})
        self.assertIsNone(gw.latest(a))
        self.assertEqual(gw.bootstrap_quotes((a,)), {})
        self.assertEqual(sdk.polls, [('1', '0')])

    def test_slow_native_result_cannot_become_any_later_pump_quote(self):
        keys = ('FAKE:0', 'FAKE:1')
        self.assertEqual(self.gw.sync_quote_streams(keys), {})
        stamp = [100.0]
        original = self.sdk.snapshots

        def late(contracts, *, timeout):
            stamp[0] += 8.0
            return original(contracts, timeout=timeout)

        with patch('quantlab.trading.adapters.shioaji.execution_stream.monotonic', side_effect=lambda: stamp[0]), patch.object(self.sdk, 'snapshots', new=late):
            self.assertEqual(self.gw.bootstrap_quotes(keys, deadline=99.0), {})
            self.assertEqual(self.sdk.polls, [])
            self.assertEqual(self.gw.bootstrap_quotes(keys, deadline=109.0), dict.fromkeys(keys))
            self.assertEqual(self.gw.latest_many(keys), dict.fromkeys(keys))
            self.assertEqual(self.gw.bootstrap_quotes(keys), {})
        self.assertEqual(self.sdk.polls, [('0', '1')])

    def test_blocking_bootstrap_cannot_hold_fast_cache_or_resurrect_snapshot(self):
        gw, sdk, key = self.gw, self.sdk, 'FAKE:0'
        self.assertEqual(gw.sync_quote_streams((key,)), {})
        sdk.block = True
        answers = {}
        worker = Thread(target=lambda: answers.update(gw.bootstrap_quotes((key,))), daemon=True)
        worker.start()
        try:
            self.assertTrue(sdk.inside.wait(1))
            sdk.book()
            self.assertIsNone(gw.latest(key))
            sdk.trade(price=107)
            self.assertEqual(gw.latest(key).last, 107)
        finally:
            sdk.release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(answers[key].last, 107)
        self.assertEqual(gw.latest(key).last, 107)

    def test_down_and_detach_fence_old_results_and_new_view_has_no_new_seed(self):
        key = 'FAKE:0'
        gw, sdk = self.gw, self.sdk
        self.assertEqual(gw.sync_quote_streams((key,)), {})
        self.assertIsNone(gw.bootstrap_quotes((key,))[key])
        sdk.trade(price=88)
        sdk.book(bid='87', ask='89')
        self.assertEqual(gw.latest(key).last, 88)
        sdk.callbacks['session_down']()
        sdk.book()
        sdk.trade()
        self.assertIsInstance(gw.stream_quotes((key,))[key], DomainError)
        gw.disconnect()
        nxt = attach(sdk, self.owner)
        self.assertEqual(nxt.sync_quote_streams((key,)), {})
        self.assertEqual(nxt.bootstrap_quotes((key,)), {})
        self.assertIsNone(nxt.latest(key))
        # A genuinely fresh post-reattach event must clear the strict floor.
        sdk.clock.value += timedelta(milliseconds=2001)
        sdk.trade()
        sdk.book()
        self.assertEqual(nxt.latest(key).last, 101)
        nxt.client.logout()
        self.assertIsInstance(nxt.stream_quotes((key,))[key], DomainError)
        self.assertEqual(sdk.polls, [('0',)])
        self.assertEqual(sdk.calls.count(('fake_login',)), 1)

    def test_failed_rollover_keeps_old_native_protection_until_new_pair_confirmed(self):
        a, b = 'FAKE:0', 'FAKE:1'
        gw, sdk = self.gw, self.sdk
        self.assertEqual(gw.sync_quote_streams((a,), frozenset({a})), {})
        sdk.trade()
        sdk.book()
        sdk.fail.add(('1', QuoteType.BidAsk))
        rejected = gw.sync_quote_streams((b,), frozenset({b}))
        self.assertIn(b, rejected)
        self.assertIsInstance(gw.stream_quotes((b,))[b], DomainError)
        self.assertEqual(gw.bootstrap_quotes((b,)), {})
        self.assertEqual(gw.latest(a).last, 101)
        self.assertFalse([c for c in sdk.calls if c[:2] == ('unsubscribe', '0')])
        sdk.fail.clear()
        self.assertEqual(gw.sync_quote_streams((b,), frozenset({b})), {})
        self.assertEqual([c[2] for c in sdk.calls if c[:2] == ('unsubscribe', '0')], [QuoteType.Tick, QuoteType.BidAsk])
        self.assertIsInstance(gw.stream_quotes((a,))[a], DomainError)

    def test_over_capacity_promoted_priority_added_before_lower_retired(self):
        ordered = tuple(f'FAKE:{n}' for n in range(101))
        now = [0]
        with patch('quantlab.trading.adapters.shioaji.shared_session.monotonic', side_effect=lambda: now[0]):
            for _ in range(5):
                self.gw.sync_quote_streams(ordered, {ordered[0]})
                self.assertLessEqual(self.owner.subscription_count, 200)
                now[0] += 5
            self.assertLessEqual(self.owner.subscription_count, 198)
            self.sdk.calls.clear()
            promote = 'FAKE:100'
            result = self.gw.sync_quote_streams((promote, *ordered), frozenset({promote, ordered[0]}))
            self.assertNotIn(promote, result)
            self.assertNotIn(ordered[0], result)
            self.assertEqual([c[0] for c in self.sdk.calls[:4]], ['subscribe', 'subscribe', 'unsubscribe', 'unsubscribe'])
            self.assertFalse([c for c in self.sdk.calls if c[:2] == ('unsubscribe', '0')])

    def test_callback_diagnostic_only_flushes_off_native_delivery(self):
        key = 'FAKE:0'
        self.gw.subscribe((key,))
        self.assertEqual(self.gw.sync_quote_streams((key,)), {})
        with patch('quantlab.trading.adapters.shioaji.tick_stream.logger.log') as log:
            self.sdk.emit(close=-1)
            self.assertFalse(log.called)
            self.gw.sync_quote_streams((key,))
            self.assertTrue(log.called)
