"""Thin held stock: real native callbacks, real runtime and notice classifier.

Seed an already-filled historical fake holding; the test never sends, amends,
cancels, or dispatches an order. Activity evidence changes no quote or scope.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest

from quantlab.trading.application.manual_book import MANUAL_PREFIX
from quantlab.trading.application.state import LocalOrder
from quantlab.trading.domain.auto_cycle import quote_usable
from quantlab.trading.domain.models import HoldingKind, HoldingPolicy, Market, OrderPlan, OrderStatus, PositionLot, Reservation, Side
from quantlab.trading.domain.notices import Snapshot, UP, YES, judge
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import BrokerOrder
from quantlab.trading.runtime.notice_reader import NoticeReader
import test_manual_runtime_integration as manual_cases
from test_trading_sdk_facade import QuoteType, QuoteVersion
from tests.market_time_fixtures import wall_clock

D = Decimal


class HeldStockActivity:
    def __init__(self, test, *, manual=False):
        self.test = test
        case = self.case = manual_cases.ManualAggregateRuntimeTests()
        test.addCleanup(case.doCleanups)
        case.setUp()
        self.clock, self.bundle, self.native = case.clock, case.bundle, case.native
        self.clock.value += timedelta(hours=1)  # 10:00 Taipei, away from opening/closing grace
        owner = self.owner = self.bundle.sinopac_connection
        resources = owner.resource_factory

        def extended(*args):
            item = resources(*args)
            return replace(item, capabilities=tuple(replace(row, expires_at=self.clock.now() + timedelta(days=1)) for row in item.capabilities))

        owner.resource_factory = extended
        module = owner.shared.facade._module
        module.QuoteType, module.QuoteVersion = QuoteType, QuoteVersion
        self.callbacks, self.active = {}, set()
        record = self.native._record

        def audited(name, *args, **kwargs):
            result = record(name, *args, **kwargs)
            if name in ('set_on_tick_stk_v1_callback', 'set_on_bidask_stk_v1_callback'):
                self.callbacks['tick' if 'on_tick_' in name else 'bidask'] = args[0]
            elif name in ('subscribe', 'unsubscribe'):
                key = (args[0].code, kwargs['quote_type'].value)
                if name == 'subscribe':
                    self.active.add(key)
                else:
                    self.active.discard(key)
            return result

        self.native._record = audited
        self.bundle.poll_ports()
        self.engine, self.runtime = self.bundle.engine, self.bundle.manual_runtime
        test.assertEqual(self.runtime.error, '')
        self.spec = next(row for row in self.engine.catalog.instruments if row.market is Market.STOCK)
        self.key, self.account = self.spec.instrument_id, case.stock_alias
        test.assertTrue({('0050', 'tick'), ('0050', 'bid_ask')} <= self.active)
        test.assertEqual(set(self.callbacks), {'tick', 'bidask'})

        # Historical fake venue + ledger agree before the first tested quote.
        # This is a read-only/no-command fixture; no native place_order call.
        now, day = self.clock.now(), self.engine.state.trading_day
        strategy = MANUAL_PREFIX + 'thin' if manual else 'thin-strategy'
        lot_id, broker_id = 'thin-stock-lot', 'historical-stock-order'
        policy = HoldingPolicy(HoldingKind.SWING, 1, 60)
        decision = now - timedelta(minutes=2)
        plan = OrderPlan(
            'thin-plan',
            self.account,
            self.engine.configuration.environment,
            self.key,
            strategy,
            1,
            Side.BUY,
            1000,
            self.spec.unit,
            D('20'),
            D('18'),
            False,
            decision,
            decision + timedelta(seconds=30),
            self.engine.state.version,
        )
        reservation = Reservation('thin-reservation', self.account, self.key, 'thin', D('0'), D('0'), 0, OrderStatus.FILLED)
        order = LocalOrder(lot_id, 'historical-stock-intent', 'historical-stock-hash', plan, policy, reservation, OrderStatus.FILLED, 1000, D('20'), broker_id)
        lot = PositionLot(lot_id, self.account, self.key, strategy, 1, policy, 1000, D('20'), day, 0)
        self.native.trades.append(
            SimpleNamespace(
                contract=self.native.stock_item,
                order=SimpleNamespace(account=self.native.stock_account, id=broker_id, action='Buy', quantity=1, price=20.0, order_lot='Common'),
                status=SimpleNamespace(
                    status='Filled', deal_quantity=1, modified_price=None, deals=[SimpleNamespace(seq='historical-stock-fill', quantity=1, price=20.0)]
                ),
            )
        )
        with self.engine.lock, self.runtime.port_lock:
            self.engine._persist('fixture_existing_stock_holding', replace(self.engine.state, orders=(order,), positions=(lot,)))
            self.runtime.adapter.orders[lot_id] = BrokerOrder(lot_id, plan, 1000, D('20'), OrderStatus.FILLED, broker_id, now)
        self.clock.value += timedelta(seconds=1)
        self.emit('tick')
        self.emit('bidask')
        self.bundle.poll_ports()
        self.bundle.pump()
        test.assertEqual(self.runtime.error, '')
        test.assertEqual(self.engine.manual_observations[self.account].positions[0].quantity, 1000)
        test.assertEqual([lot.quantity for lot in self.engine.state.positions], [1000])
        self.reader = NoticeReader(self.bundle)
        self.start = self.clock.now()
        self.observe()
        self.initial_quote = self.engine.quotes[self.key]
        self.snapshot_count = sum(row[0] == 'snapshots' for row in self.native._seen)

    def emit(self, kind, **changes):
        common = dict(code='0050', datetime=wall_clock(self.clock.now()), simtrade=False, suspend=False, intraday_odd=False)
        fields = dict(close='20', volume=1) if kind == 'tick' else dict(bid_price=['19.99'], ask_price=['20.01'], bid_volume=[10], ask_volume=[10])
        callback = self.callbacks[kind]
        callback('TSE', SimpleNamespace(**(common | fields | changes)))

    def observe(self):
        reader = self.reader
        reader._now = self.clock.now()
        reader._started = reader._started or reader._now
        self.test.assertEqual(reader._broker(self.engine.state, YES), (UP, ''))
        return reader._quotes(self.engine, self.engine.state)

    def advance(self, seconds, *, book=True, tick=False, refresh=True, **changes):
        self.clock.value += timedelta(seconds=seconds)
        if tick:
            self.emit('tick')
        if book:
            self.emit('bidask', **changes)
        if refresh:
            self.bundle.poll_ports()
        self.bundle.pump()
        return self.observe()

    def unchanged(self):
        self.test.assertFalse(any(row[0] in ('place_order', 'update_order', 'cancel_order') for row in self.native._seen))
        self.test.assertEqual(sum(row[0] == 'snapshots' for row in self.native._seen), self.snapshot_count)
        self.test.assertEqual([lot.quantity for lot in self.engine.state.positions], [1000])


class ActivityNoticeTests(unittest.TestCase):
    def test_thin_book_45_and_120_seconds_is_quiet_warning_not_interruption(self):
        f = HeldStockActivity(self)
        for step in (15, 15, 15, 15, 15, 15, 15, 15):
            result = f.advance(step)
            if (f.clock.now() - f.start).total_seconds() in (45, 120):
                self.assertEqual(result['untraded'], (f.key,))
                self.assertEqual(result['quotes'], ())
                self.assertEqual(f.reader._reconciliation(f.engine, f.engine.state, UP), UP)
                snapshot = Snapshot(now=f.clock.now(), in_session=True, position=YES, **result)
                rows = [(row.code, row.level, row.subject) for row in judge(snapshot).raised if row.code.startswith('QUOTE')]
                self.assertEqual(rows, [('QUOTE_UNTRADED', 'WARNING', f.key)])
                quote = f.engine.quotes[f.key]
                self.assertEqual((quote.source_at, quote.received_at), (f.initial_quote.source_at, f.initial_quote.received_at))
                self.assertFalse(quote_usable(quote, f.clock.now()))
        # True silence beyond the old 30-second window is interruption.
        result = f.advance(31, book=False)
        self.assertEqual(result['quotes'], ((f.key, True),))
        self.assertEqual(result['untraded'], ())
        f.unchanged()

    def test_late_monotonic_same_session_book_does_not_prove_quiet(self):
        f = HeldStockActivity(self)
        late_source = f.start + timedelta(seconds=5)  # newer than prior real book, still 70 seconds old on receipt
        result = f.advance(75, datetime=wall_clock(late_source))
        self.assertEqual(result['quotes'], ((f.key, True),))
        self.assertEqual(result['untraded'], ())
        self.assertFalse(quote_usable(f.engine.quotes.get(f.key), f.clock.now()))
        self.assertNotIn(f.key, f.runtime.notice_book_activity(f.engine, f.runtime.stamp, (f.key,)))
        f.unchanged()

    def test_suspension_invalidates_old_notice_health_and_book_alone_cannot_recover(self):
        f = HeldStockActivity(self)
        for _ in range(3):
            result = f.advance(15)
        self.assertEqual(result['untraded'], (f.key,))
        result = f.advance(1, suspend=True)
        self.assertEqual(result['quotes'], ((f.key, True),))
        self.assertNotIn(f.key, f.engine.quotes)
        result = f.advance(1)
        self.assertEqual(result['quotes'], ((f.key, True),))
        self.assertEqual(result['untraded'], ())
        result = f.advance(1, tick=True)
        self.assertTrue(quote_usable(f.engine.quotes[f.key], f.clock.now()))
        self.assertEqual(result['quotes'], ())
        self.assertEqual(result['untraded'], ())
        f.unchanged()

    def test_manual_thin_stock_remains_quiet_but_stale_account_not_authorized(self):
        f = HeldStockActivity(self, manual=True)
        original_observation = f.engine.manual_observations[f.account]
        for _ in range(8):
            result = f.advance(15, refresh=False)
        self.assertEqual(result['untraded'], ())
        self.assertEqual(result['quotes'], ())
        self.assertIs(f.engine.manual_observations[f.account], original_observation)
        self.assertFalse(quote_usable(f.engine.quotes[f.key], f.clock.now()))
        with self.assertRaises(DomainError):
            f.bundle.automatic_runtime.validate_observation(f.account, original_observation)
        # Current owner scope is mandatory for the read-only activity as well.
        stamp = f.runtime.stamp
        self.assertIn(f.key, f.runtime.notice_book_activity(f.engine, stamp, (f.key,)))
        f.owner.publish(generation='changed-fake-owner', phase='CONNECTED')
        self.assertEqual(f.runtime.notice_book_activity(f.engine, stamp, (f.key,)), {})
        f.unchanged()
