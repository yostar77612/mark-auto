"""M14-A callback join: real quote invariants, fake SDK V1 rows only."""

from datetime import timedelta
from decimal import Decimal
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.market_data import OneSidedQuote
from quantlab.trading.adapters.shioaji.quote_join import QuoteJoin
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.domain.auto_cycle import quote_usable
from quantlab.trading.domain.models import Market
from quantlab.trading.domain.validation import DomainError
from test_trading_adapters import NOW, MutableClock, instrument
from tests.market_time_fixtures import wall_clock


class Session:
    def session_at(self, instrument_id, timestamp):
        return timestamp.date(), 'DAY'


class JoinTests(unittest.TestCase):
    def setUp(self):
        self.clock = MutableClock()
        self.specs = [instrument(Market.STOCK), instrument(Market.INDEX_FUTURE)]
        # A market-family code collision must not route one market's book into the other.
        bindings = [InstrumentBinding(spec, '12') for spec in self.specs]
        self.join = QuoteJoin(self.clock, bindings, Session())
        self.stock, self.fut = (spec.instrument_id for spec in self.specs)

    def row(self, kind, seconds=0, **changes):
        values = dict(code='12', datetime=wall_clock(NOW + timedelta(seconds=seconds)), simtrade=False)
        if kind.endswith('stk'):
            values.update(suspend=False, intraday_odd=False)
        if kind.startswith('tick'):
            values.update(close='100.5', volume=1)
        else:
            values.update(bid_price=['100', '99'], ask_price=['101', '102'])
        return SimpleNamespace(**dict(values, **changes))

    def emit(self, kind, seconds=0, **changes):
        self.join.receive(kind, self.row(kind, seconds, **changes))

    def advance(self, seconds):
        self.clock.value = NOW + timedelta(seconds=seconds)

    def test_arrival_and_source_are_independent_of_read_or_book_time(self):
        self.advance(1)
        self.emit('tick_fop')
        self.assertIsNone(self.join.latest(self.fut))
        self.advance(3)
        self.emit('bidask_fop', 2)
        self.advance(29)
        q = self.join.latest(self.fut)
        self.assertEqual((q.source_at, q.received_at), (NOW, NOW + timedelta(seconds=1)))
        self.assertEqual((q.bid, q.ask, q.last), tuple(map(Decimal, ('100', '101', '100.5'))))
        self.assertEqual((q.source, q.quality, q.instrument_id), ('SHIOAJI', 'VERIFIED', self.fut))
        self.assertTrue(quote_usable(q, self.clock.now()))
        self.advance(40)
        self.emit('bidask_fop', 40, bid_price=['99'])
        self.assertFalse(quote_usable(self.join.latest(self.fut), self.clock.now()))
        self.assertEqual(self.join.latest(self.fut).received_at, q.received_at)

    def test_older_book_receipt_is_not_relabelled(self):
        self.emit('bidask_stk')
        self.advance(2)
        self.emit('tick_stk', 1)
        self.assertIsNone(self.join.latest(self.stock))
        self.advance(3)
        self.assertIsNone(self.join.latest(self.stock))
        self.emit('bidask_stk', 2)
        self.assertEqual(self.join.latest(self.stock).received_at, NOW + timedelta(seconds=2))

    def test_two_markets_require_both_components_within_their_family(self):
        self.emit('tick_fop', close='102')
        self.emit('bidask_stk')
        self.assertIsNone(self.join.latest(self.fut))
        self.assertIsNone(self.join.latest(self.stock))
        self.emit('bidask_fop')
        self.emit('tick_stk', close='97')
        self.assertEqual(self.join.latest(self.fut).last, Decimal(102))
        self.assertEqual(self.join.latest(self.stock).last, Decimal(97))
        self.assertEqual(self.join.drain_errors(), {})

    def test_trial_and_odd_lot_rows_do_not_join_or_replace_a_valid_trade(self):
        for family in ('stk', 'fop'):
            key = self.stock if family == 'stk' else self.fut
            self.emit('tick_' + family, simtrade=True)
            self.emit('bidask_' + family)
            self.assertIsNone(self.join.latest(key))
            self.emit('tick_' + family)
            expected = self.join.latest(key)
            self.advance(1)
            self.emit('bidask_' + family, 1, simtrade=True, bid_price=['1'])
            self.emit('tick_' + family, 1, simtrade=True, close='1')
            if family == 'stk':
                self.emit('tick_stk', 1, close='5', intraday_odd=True)
                self.emit('bidask_stk', 1, bid_price=['1'], intraday_odd=True)
            self.assertEqual(self.join.latest(key), expected)
            self.advance(0)

    def test_malformed_flags_invalidate_only_their_instrument(self):
        for changes in ({'simtrade': 0}, {'intraday_odd': None}):
            self.join.reset()
            for family in ('stk', 'fop'):
                self.emit('tick_' + family)
                self.emit('bidask_' + family)
            self.emit('tick_stk', **changes)
            self.assertTrue(self.join.seen(self.stock))
            self.assertIsNone(self.join.latest(self.stock))
            self.assertIsNotNone(self.join.latest(self.fut))
        self.assertEqual(self.join.drain_errors(), {'invalid_callback': 2})

    def test_halt_flag_in_trial_and_odd_lot_rows_revokes_ordinary_stock_quote(self):
        for kind in ('tick_stk', 'bidask_stk'):
            for flags in ({'simtrade': True}, {'intraday_odd': True}, {'simtrade': True, 'intraday_odd': True}):
                with self.subTest(kind=kind, flags=flags):
                    self.advance(10)
                    self.join.reset()
                    for family in ('stk', 'fop'):
                        self.emit('tick_' + family, 10)
                        self.emit('bidask_' + family, 10)
                    self.assertIsNotNone(self.join.latest(self.stock))
                    self.advance(11)
                    self.emit(kind, 11, suspend=True, **flags)
                    self.assertIsNone(self.join.latest(self.stock))
                    self.assertIsNotNone(self.join.latest(self.fut))
                    self.advance(12)
                    self.emit('tick_stk', 12)
                    self.emit('bidask_stk', 11)
                    self.assertIsNone(self.join.latest(self.stock))
                    self.emit('bidask_stk', 12)
                    self.assertEqual(self.join.latest(self.stock).source_at, NOW + timedelta(seconds=12))
        self.assertEqual(self.join.drain_errors(), {'suspended': 6})

    def test_fault_preserves_per_side_watermark_and_recovers_only_from_new_data(self):
        for fault in ({'datetime': 'not a datetime'}, {'datetime': wall_clock(NOW + timedelta(seconds=15))}):
            with self.subTest(fault=fault):
                self.join.reset()
                self.advance(11)
                self.emit('tick_fop', 10, close='100')
                self.emit('bidask_fop', 11)
                self.assertEqual(self.join.latest(self.fut).last, Decimal(100))
                self.advance(12)
                self.emit('tick_fop', **fault)
                self.assertIsNone(self.join.latest(self.fut))
                for trade_at, book_at in ((7, 7), (10, 11)):
                    self.emit('tick_fop', trade_at, close='77')
                    self.emit('bidask_fop', book_at)
                    self.assertIsNone(self.join.latest(self.fut))
                    self.assertEqual(self.join.times(self.fut), (None, None))
                # Failed timestamp must not poison the high-water. The next
                # trade can be earlier than the previous book but not itself.
                self.emit('tick_fop', 11, close='101')
                self.emit('bidask_fop', 12)
                self.assertEqual(self.join.latest(self.fut).source_at, NOW + timedelta(seconds=11))
                self.assertEqual(self.join.latest(self.fut).last, Decimal(101))

    def test_same_epoch_discard_fences_replay_but_new_epoch_is_empty(self):
        self.advance(10)
        self.emit('tick_fop', 10)
        self.emit('bidask_fop', 10)
        self.join.discard(self.fut)
        self.advance(11)
        self.emit('tick_fop', 10)
        self.emit('bidask_fop', 9)
        self.assertIsNone(self.join.latest(self.fut))
        self.emit('tick_fop', 11)
        self.emit('bidask_fop', 11)
        self.assertIsNotNone(self.join.latest(self.fut))
        self.join.reset()  # explicit new connection, separate timeline
        self.emit('tick_fop', 11)
        self.emit('bidask_fop', 11)
        self.assertIsNotNone(self.join.latest(self.fut))

    def test_suspension_fences_each_side_no_replay_from_before_halt(self):
        self.emit('tick_stk')
        self.emit('bidask_stk')
        self.advance(1)
        self.emit('bidask_stk', 1, suspend=True)
        self.assertIsNone(self.join.latest(self.stock))
        self.advance(3)
        self.emit('tick_stk', 2)
        self.emit('bidask_stk', 1)
        self.assertIsNone(self.join.latest(self.stock))
        self.emit('bidask_stk', 3)
        self.assertEqual(self.join.latest(self.stock).source_at, NOW + timedelta(seconds=2))
        self.assertEqual(self.join.drain_errors(), {'suspended': 1})

    def test_suspension_also_clears_the_ready_row_behind_a_pending_update(self):
        self.emit('tick_stk')
        self.emit('bidask_stk')
        self.emit('bidask_stk', 2)
        self.advance(1)
        self.emit('tick_stk', 1, suspend=True)
        self.assertEqual(self.join.times(self.stock), (None, None))
        self.advance(2)
        self.emit('tick_stk', 2)
        self.assertIsNone(self.join.latest(self.stock))  # earlier incoming book predates the new trade
        self.advance(3)
        self.emit('bidask_stk', 3)
        self.assertIsNotNone(self.join.latest(self.stock))

    def test_duplicate_older_and_wrong_code_cannot_replace_latest(self):
        self.advance(5)
        self.emit('tick_fop', 4)
        self.emit('bidask_fop', 5)
        expected = self.join.latest(self.fut)
        self.emit('tick_fop', 3, close='7')
        self.emit('tick_fop', 4, close='8')
        self.emit('bidask_fop', 4, bid_price=['1'])
        self.emit('bidask_fop', 5, ask_price=['222'])
        self.emit('bidask_stk', 5, code='unknown')
        self.assertEqual(self.join.latest(self.fut), expected)
        self.assertEqual(self.join.drain_errors(), {'unknown_code': 1})
        self.assertEqual(self.join.drain_errors(), {})

    def test_one_sided_lock_and_invalid_levels_do_not_become_a_quote(self):
        for bid, ask, missing in (('0', '101', 'bid'), ('100', '0', 'ask')):
            with self.subTest(bid=bid, ask=ask):
                self.join.reset()
                self.emit('bidask_fop', bid_price=[bid], ask_price=[ask])
                self.emit('tick_fop')
                result = self.join.latest(self.fut)
                self.assertIsInstance(result, OneSidedQuote)
                self.assertEqual((result.code, result.detail), ('validation_failed', missing))
        for bids, asks in (([], ['100']), (['0'], ['0']), (['102'], ['101']), (['NaN'], ['95'])):
            self.join.reset()
            self.emit('tick_fop')
            self.emit('bidask_fop', bid_price=bids, ask_price=asks)
            self.assertIsNone(self.join.latest(self.fut))
        self.assertEqual(self.join.drain_errors(), {'invalid_callback': 4})

    def test_clock_holds_book_at_one_two_seconds_and_rejects_three(self):
        for lead in (1, 2, 3):
            with self.subTest(lead=lead):
                self.join.reset()
                self.advance(0)
                self.emit('tick_fop')
                self.emit('bidask_fop', lead)
                self.assertIsNone(self.join.latest(self.fut))
                self.advance(lead)
                result = self.join.latest(self.fut)
                if lead < 3:
                    self.assertEqual((result.source_at, result.received_at), (NOW, NOW))
                else:
                    self.assertIsNone(result)
        self.assertEqual(self.join.drain_errors(), {'clock_behind': 1})

    def test_trade_ahead_cannot_be_admitted_by_manufacturing_receipt(self):
        self.emit('tick_fop', 1)
        self.emit('bidask_fop', 1)
        self.advance(1)
        self.assertIsNone(self.join.latest(self.fut))
        self.advance(3)
        self.emit('bidask_fop', 3)
        self.assertIsNone(self.join.latest(self.fut))
        self.emit('tick_fop', 2)
        self.assertEqual(self.join.latest(self.fut).received_at, self.clock.now())

    def test_old_epoch_callback_and_inflight_discard_cannot_repopulate(self):
        first = self.join.receiver('tick_fop')
        self.join.reset()
        first('TAIFEX', self.row('tick_fop'))
        self.join.receiver('bidask_fop')(self.row('bidask_fop'))
        self.assertIsNone(self.join.latest(self.fut))
        self.join.receiver('tick_fop')('TAIFEX', self.row('tick_fop'))
        self.assertIsNotNone(self.join.latest(self.fut))

        entered, release = Event(), Event()

        class Delayed(SimpleNamespace):
            @property
            def close(self):
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test failed to resume decoding')
                return '9'

        row = vars(self.row('tick_fop', 1)).copy()
        del row['close']
        self.advance(1)
        worker = Thread(target=self.join.receiver('tick_fop'), args=(Delayed(**row),))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.join.discard(self.fut)
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.emit('bidask_fop', 1)
        self.assertIsNone(self.join.latest(self.fut))

    def test_confirmation_clears_both_pre_ack_halves_and_rejects_ambiguous_source(self):
        self.advance(10)
        self.emit('tick_fop', 10, close='88')
        self.emit('bidask_fop', 10)
        self.emit('tick_stk', 10)
        self.emit('bidask_stk', 10)
        self.assertIsNotNone(self.join.latest(self.fut))
        self.join.confirm(self.fut, self.clock.now() + timedelta(seconds=2))
        self.assertFalse(self.join.seen(self.fut))
        self.assertIsNone(self.join.latest(self.fut))
        self.assertIsNotNone(self.join.latest(self.stock))
        self.advance(13)
        for at in (10, 11, 12):
            self.emit('tick_fop', at, close='77')
            self.emit('bidask_fop', at)
            self.assertIsNone(self.join.latest(self.fut))
            self.assertTrue(self.join.seen(self.fut))
        self.emit('tick_fop', 13, close='101')
        self.assertIsNone(self.join.latest(self.fut))
        self.emit('bidask_fop', 13)
        self.assertEqual(self.join.latest(self.fut).last, Decimal(101))
        self.emit('bidask_fop', 11, simtrade=None)
        self.assertEqual(self.join.latest(self.fut).last, Decimal(101))
        self.assertEqual(self.join.drain_errors(), {})

    def test_confirmation_first_lease_accepts_equality_only_after_ack(self):
        self.advance(10)
        self.emit('tick_fop', 10, close='80')
        self.emit('bidask_fop', 10)
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop', 9, close='88')
        self.emit('bidask_fop', 9)
        self.assertIsNone(self.join.latest(self.fut))
        self.emit('tick_fop', 10, close='100')
        self.assertIsNone(self.join.latest(self.fut))
        self.emit('bidask_fop', 10)
        self.assertEqual(self.join.latest(self.fut).last, Decimal(100))
        self.join.discard(self.fut)
        self.join.confirm(self.fut, NOW + timedelta(seconds=9), strict=False)
        self.emit('tick_fop', 10)
        self.emit('bidask_fop', 10)
        self.assertIsNone(self.join.latest(self.fut))
        self.advance(11)
        self.emit('tick_fop', 11)
        self.emit('bidask_fop', 11)
        self.assertIsNotNone(self.join.latest(self.fut))

    def test_same_epoch_confirm_does_not_regress_after_clock_rollback(self):
        self.join.confirm(self.fut, NOW + timedelta(seconds=1))
        self.advance(15)
        self.emit('tick_fop', 15, close='115')
        self.emit('bidask_fop', 15)
        self.assertEqual(self.join.latest(self.fut).last, Decimal(115))
        self.advance(6)
        self.join.discard(self.fut)
        self.join.confirm(self.fut, self.clock.now() + timedelta(seconds=2))
        for at in (10, 15):
            self.advance(at)
            self.emit('tick_fop', at, close='999')
            self.emit('bidask_fop', at)
            self.assertIsNone(self.join.latest(self.fut))
        self.advance(16)
        self.emit('tick_fop', 16, close='116')
        self.emit('bidask_fop', 16)
        q = self.join.latest(self.fut)
        self.assertEqual((q.last, q.source_at, q.received_at), (Decimal(116), self.clock.now(), self.clock.now()))

    def test_same_epoch_confirm_preserves_halt_and_independent_side_watermarks(self):
        self.join.confirm(self.stock, NOW + timedelta(seconds=1), strict=False)
        self.join.confirm(self.fut, NOW + timedelta(seconds=1), strict=False)
        self.advance(15)
        self.emit('tick_stk', 15)
        self.emit('bidask_stk', 15)
        self.advance(17)
        self.emit('tick_stk', 17, suspend=True)
        self.advance(21)
        self.emit('tick_fop', 20)
        self.emit('bidask_fop', 21)
        self.assertIsNotNone(self.join.latest(self.fut))
        self.advance(6)
        for key in (self.stock, self.fut):
            self.join.discard(key)
            self.join.confirm(key, self.clock.now() + timedelta(seconds=2))
        for at in (16, 17):
            self.advance(at)
            self.emit('tick_stk', at)
            self.emit('bidask_stk', at)
            self.assertIsNone(self.join.latest(self.stock))
        self.advance(18)
        self.emit('tick_stk', 18)
        self.emit('bidask_stk', 18)
        self.assertIsNotNone(self.join.latest(self.stock))
        self.advance(22)
        self.emit('tick_fop', 21)
        self.emit('bidask_fop', 21)
        self.assertIsNone(self.join.latest(self.fut))  # duplicate book
        self.emit('bidask_fop', 22)
        self.assertEqual(self.join.latest(self.fut).source_at, NOW + timedelta(seconds=21))

    def test_first_proven_no_floor_is_not_repeatable_in_same_epoch(self):
        self.join.confirm(self.fut, None, strict=False)
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.assertIsNotNone(self.join.latest(self.fut))
        self.join.discard(self.fut)
        with self.assertRaises(DomainError):
            self.join.confirm(self.fut, None, strict=False)
        self.assertIsNone(self.join.latest(self.fut))
        self.join.confirm(self.fut, NOW + timedelta(seconds=2))
        self.advance(3)
        self.emit('tick_fop', 3)
        self.emit('bidask_fop', 3)
        self.assertIsNotNone(self.join.latest(self.fut))

    def test_callback_captured_before_confirmation_cannot_complete_after_ack(self):
        self.advance(10)
        entered, release = Event(), Event()

        class Delayed(SimpleNamespace):
            @property
            def close(self):
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test failed to resume decoding')
                return '88'

        row = vars(self.row('tick_fop', 10)).copy()
        del row['close']
        callback = self.join.receiver('tick_fop')
        thread = Thread(target=callback, args=(Delayed(**row),))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.join.confirm(self.fut, self.clock.now(), strict=False)
            self.emit('bidask_fop', 10)
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.join.latest(self.fut))
        callback(self.row('tick_fop', 10, close='102'))
        self.assertEqual(self.join.latest(self.fut).last, Decimal(102))

    def test_cross_session_and_closed_resolver_fail_closed(self):
        class BoundarySession:
            def session_at(self, key, timestamp):
                if timestamp > NOW + timedelta(seconds=3):
                    raise DomainError('session_closed')
                return timestamp.date(), 'NIGHT' if timestamp > NOW else 'DAY'

        self.join.resolver = BoundarySession()
        self.advance(2)
        self.emit('tick_fop')
        self.emit('bidask_fop', 1)
        self.assertIsNone(self.join.latest(self.fut))
        self.emit('tick_fop', 2)
        self.assertEqual(self.join.latest(self.fut).session, 'NIGHT')
        self.advance(4)
        self.assertIsNone(self.join.latest(self.fut))  # previously valid NIGHT pair, but now closed
        self.emit('tick_fop', 4)
        self.emit('bidask_fop', 4)
        self.assertIsNone(self.join.latest(self.fut))
        self.assertEqual(self.join.drain_errors(), {})

    def test_ordinary_closed_session_does_not_count_as_callback_failure(self):
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.assertIsNotNone(self.join.latest(self.fut))

        class ClosedSession:
            def session_at(self, key, timestamp):
                raise DomainError('session_closed', 'no verified trading session')

        self.join.resolver = ClosedSession()
        for _ in range(100):
            self.assertIsNone(self.join.latest(self.fut))
            self.assertEqual(self.join.drain_errors(), {})

        for error in (DomainError('calendar_missing'), DomainError('validation_failed'), RuntimeError('simulated resolver fault')):
            with self.subTest(error=error):

                class BrokenSession:
                    def session_at(self, key, timestamp):
                        raise error

                self.join.resolver = BrokenSession()
                self.assertIsNone(self.join.latest(self.fut))
                self.assertEqual(self.join.drain_errors(), {'invalid_session': 1})

    def test_notice_book_receipt_never_reages_a_stale_executable_quote(self):
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.advance(40)
        self.emit('bidask_fop', 40)
        original = self.join.latest(self.fut)
        self.assertFalse(quote_usable(original, self.clock.now()))
        self.assertEqual(self.join.notice_book_received(self.fut), self.clock.now())
        self.assertEqual(self.join.latest(self.fut), original)
        self.assertEqual((original.source_at, original.received_at), (NOW, NOW))
        self.advance(41)
        self.emit('bidask_fop', 41, simtrade=True)
        self.emit('bidask_fop', 40, bid_price=['90'])  # duplicate, not an activity refresh
        self.emit('bidask_fop', 39, ask_price=['120'])
        self.assertEqual(self.join.notice_book_received(self.fut), NOW + timedelta(seconds=40))
        self.advance(120)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # both old book times exceed the existing age limit

    def test_notice_book_age_uses_source_as_well_as_actual_receipt(self):
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.advance(70)
        self.emit('bidask_fop', 39)  # monotonic but source delayed 31s
        self.assertIsNone(self.join.notice_book_received(self.fut))
        self.emit('bidask_fop', 40)  # exactly 30s old source, actual receipt now
        self.assertEqual(self.join.notice_book_received(self.fut), self.clock.now())
        self.clock.value += timedelta(microseconds=1)
        self.assertIsNone(self.join.notice_book_received(self.fut))
        self.emit('bidask_fop', 70)
        self.assertEqual(self.join.notice_book_received(self.fut), self.clock.now())
        self.advance(101)
        self.assertIsNone(self.join.notice_book_received(self.fut))

    def test_notice_book_requires_current_ack_and_both_real_halves(self):
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.assertIsNone(self.join.notice_book_received(self.fut))
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('bidask_fop')
        self.assertIsNone(self.join.notice_book_received(self.fut))
        self.emit('tick_fop', simtrade=True)
        self.assertIsNone(self.join.notice_book_received(self.fut))
        self.emit('tick_fop')
        self.assertIsNotNone(self.join.notice_book_received(self.fut))
        self.join.discard(self.fut)
        self.advance(1)
        self.emit('tick_fop', 1)
        self.emit('bidask_fop', 1)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # pre-ACK rows
        self.join.confirm(self.fut, self.clock.now() + timedelta(seconds=2))
        self.advance(4)
        self.emit('tick_fop', 3)
        self.emit('bidask_fop', 4)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # equal floor rejected
        self.emit('tick_fop', 4)
        self.assertEqual(self.join.notice_book_received(self.fut), self.clock.now())
        self.join.reset()
        self.assertIsNone(self.join.notice_book_received(self.fut))

    def test_notice_book_fails_closed_on_pending_future_and_actual_receipt_order(self):
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.emit('bidask_fop', 1)
        self.assertIsNone(self.join.notice_book_received(self.fut))
        self.advance(1)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # receipt predates own source
        self.advance(2)
        self.emit('bidask_fop', 2)
        self.assertIsNotNone(self.join.notice_book_received(self.fut))
        self.emit('tick_fop', 3)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # new pending trade
        self.advance(4)
        self.emit('tick_fop', 4)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # actual older book cannot pair
        self.emit('bidask_fop', 4)
        self.assertEqual(self.join.notice_book_received(self.fut), self.clock.now())
        self.advance(3)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # clock rolled back

    def test_notice_book_invalid_halt_and_session_do_not_certify_health(self):
        for changes in ({'bid_price': ['0']}, {'ask_price': ['0']}, {'bid_price': ['NaN']}, {'ask_price': ['1e19']}, {'suspend': True, 'simtrade': True}):
            with self.subTest(changes=changes):
                self.join.reset()
                self.advance(0)
                self.join.confirm(self.stock, self.clock.now(), strict=False)
                self.emit('tick_stk')
                self.emit('bidask_stk')
                self.assertIsNotNone(self.join.notice_book_received(self.stock))
                self.advance(1)
                self.emit('bidask_stk', 1, **changes)
                self.assertIsNone(self.join.notice_book_received(self.stock))

        class BoundarySession:
            def session_at(self, key, timestamp):
                if timestamp > NOW + timedelta(seconds=30):
                    raise DomainError('session_closed')
                return timestamp.date(), 'NIGHT' if timestamp > NOW else 'DAY'

        self.join.reset()
        self.advance(0)
        self.join.resolver = BoundarySession()
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop')
        self.advance(2)
        self.emit('bidask_fop', 2)
        self.assertIsNone(self.join.notice_book_received(self.fut))  # trade from prior session
        self.emit('tick_fop', 2)
        self.assertIsNotNone(self.join.notice_book_received(self.fut))
        self.advance(31)
        self.assertIsNone(self.join.notice_book_received(self.fut))

    def test_notice_read_across_discard_cannot_publish_previous_book_receipt(self):
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop')
        self.emit('bidask_fop')
        entered, release, returned = Event(), Event(), []

        class DelayedSession(Session):
            def session_at(self, key, timestamp):
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test failed to resume resolution')
                return super().session_at(key, timestamp)

        self.join.resolver = DelayedSession()
        thread = Thread(target=lambda: returned.append(self.join.notice_book_received(self.fut)))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.join.discard(self.fut)
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(returned, [None])

    def test_older_trade_diagnostic_is_bounded_and_does_not_renew_the_quote(self):
        self.join.confirm(self.fut, NOW, strict=False)
        self.advance(10)
        self.emit('tick_fop', 10)
        self.emit('bidask_fop', 10)
        original = self.join.latest(self.fut)
        for now in (18, 26, 34, 42, 50):
            self.advance(now)
            self.emit('tick_fop', 9, close='98')
            self.emit('tick_fop', 8, close='97')
            self.assertEqual(self.join.latest(self.fut), original)
        self.assertEqual(self.join.drain_older_trades((self.stock, self.fut, self.fut, 'unknown')), {self.fut: NOW + timedelta(seconds=8)})
        self.assertEqual(self.join.drain_older_trades((self.fut,)), {})
        self.assertEqual(self.join.drain_errors(), {})
        self.assertFalse(quote_usable(original, self.clock.now()))
        self.emit('tick_fop', 50, close='102')
        self.emit('bidask_fop', 50)
        self.assertEqual(self.join.latest(self.fut).last, Decimal(102))

    def test_older_trade_diagnostic_excludes_equal_book_trial_invalid_and_prior_emitter(self):
        self.join.confirm(self.stock, NOW + timedelta(seconds=2))
        self.advance(10)
        self.emit('tick_stk', 10)
        self.emit('bidask_stk', 10)
        original = self.join.latest(self.stock)
        self.advance(11)
        self.emit('tick_stk', 10, close='77')  # duplicate
        self.emit('bidask_stk', 9)
        self.emit('tick_stk', 9, simtrade=True)
        self.emit('tick_stk', 9, intraday_odd=True)
        self.emit('tick_stk', 9, close='1e99')  # invalid bound, not a real older quote
        self.emit('tick_stk', 2)  # equality with strict confirmation cutoff
        self.emit('tick_stk', 1)  # prior emitter
        self.assertEqual(self.join.drain_older_trades((self.stock,)), {})
        self.assertEqual(self.join.latest(self.stock), original)
        self.emit('tick_stk', 9, close='99')
        self.assertEqual(self.join.drain_older_trades((self.stock,)), {self.stock: NOW + timedelta(seconds=9)})
        self.emit('tick_stk', 9)
        self.emit('tick_stk', 11, suspend=True, simtrade=True)
        self.assertEqual(self.join.drain_older_trades((self.stock,)), {})
        self.assertIsNone(self.join.latest(self.stock))

    def test_older_trade_diagnostic_cannot_cross_slot_or_be_derived_from_pending_future(self):
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.emit('tick_fop')
        self.emit('bidask_fop')
        self.advance(1)
        self.emit('tick_fop', 2)
        self.emit('tick_fop', 1)  # lower than held future but not lower than ready t0
        self.assertEqual(self.join.drain_older_trades((self.fut,)), {})
        self.advance(3)
        self.emit('tick_fop', 3)
        self.emit('bidask_fop', 3)
        self.emit('tick_fop', 2)
        self.join.discard(self.fut)
        self.assertEqual(self.join.drain_older_trades((self.fut,)), {})
        self.advance(6)
        self.emit('tick_fop', 6)
        self.emit('bidask_fop', 6)
        self.emit('tick_fop', 5)
        self.assertEqual(self.join.drain_older_trades((self.fut,)), {})  # not acknowledged

    def test_older_trade_diagnostic_failure_cannot_revoke_previous_quote(self):
        self.join.confirm(self.fut, self.clock.now(), strict=False)
        self.advance(10)
        self.emit('tick_fop', 10)
        self.emit('bidask_fop', 10)
        original = self.join.latest(self.fut)
        self.advance(11)
        with patch.object(self.join, '_record_older_trade', side_effect=RuntimeError('diagnostic fault')):
            self.emit('tick_fop', 9)
        self.assertEqual(self.join.latest(self.fut), original)
        self.assertEqual(self.join.drain_errors(), {})
        self.assertEqual(self.join.drain_older_trades((self.fut,)), {})

    def test_read_spanning_epoch_change_delivers_neither_old_nor_mixed_pair(self):
        self.emit('tick_fop')
        self.emit('bidask_fop')
        join = self.join

        class ResetDuringResolution(Session):
            def session_at(self, key, timestamp):
                join.reset()
                return super().session_at(key, timestamp)

        join.resolver = ResetDuringResolution()
        self.assertIsNone(join.latest(self.fut))
