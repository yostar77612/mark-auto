"""SDK tick boundary checks with fake callbacks; no Domain bar arithmetic."""

from datetime import timedelta
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.tick_stream import MAX_CLOCK_BEHIND
from quantlab.trading.application.live_market import LiveMarketService
from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.validation import DomainError
from shioaji_tick_fakes import tick_gateway
from test_trading_adapters import D, NOW
from tests.market_time_fixtures import wall_ns


class TickStreamTests(unittest.TestCase):
    def test_callbacks_register_once_through_facade_and_normalise(self):
        gateway, sdk, clock, resolver = tick_gateway()
        self.assertEqual(sdk.calls, [])
        gateway.subscribe(('WATCH:0',))
        gateway.subscribe(('WATCH:0',))
        self.assertEqual(sdk.calls[:2], [('stk', False), ('fop', False)])
        self.assertEqual(sum(call[0] == 'fop' for call in sdk.calls), 1)
        for kind, price in (('stk', 100.25), ('fop', '100.25')):
            with self.subTest(kind=kind, price=price):
                self.assertIsNone(sdk.emit(kind=kind, close=price))
                (tick,) = gateway.drain_ticks(1)
                self.assertEqual(tick.price, D('100.25'))
                self.assertIs(type(tick.price), D)
                self.assertEqual((tick.trade_date, tick.session), resolver.session_at('WATCH:0', NOW))
                self.assertEqual((tick.source_at, tick.received_at, tick.source), (NOW, clock.now(), 'SHIOAJI'))

    def test_trial_match_ticks_are_dropped_and_real_trades_flow(self):
        gateway, sdk, _, _ = tick_gateway()
        gateway.subscribe(('WATCH:0',))
        for kind in ('stk', 'fop'):
            for simtrade, kept in ((True, False), (False, True), (None, True)):  # None: the SDK object has no such field
                with self.subTest(kind=kind, simtrade=simtrade):
                    changes = {} if simtrade is None else {'simtrade': simtrade}
                    self.assertIsNone(sdk.emit(kind=kind, volume=40000, **changes))
                    self.assertEqual(len(gateway.drain_ticks(9)), int(kept))
        sdk.emit(simtrade=True)
        sdk.emit(simtrade=False, close=101)
        (tick,) = gateway.drain_ticks(9)
        self.assertEqual(tick.price, D('101'))  # the trial match left no trace in the queue or in the loss accounting
        self.assertEqual(gateway.drain_tick_losses(), ())

    def test_trial_match_ticks_at_a_full_queue_are_not_counted_as_lost(self):
        gateway, sdk, _, _ = tick_gateway(market_settings=LiveMarketSettings(queue_limit=1))
        gateway.subscribe(('WATCH:0',))
        sdk.emit(simtrade=False)  # a real trade fills the one-slot queue
        for _ in range(6):
            sdk.emit(simtrade=True, volume=40000)
        self.assertEqual(gateway.drain_tick_losses(), ())  # a trial match is not a lost trade
        self.assertEqual(len(gateway.drain_ticks(9)), 1)

    def test_normalisation_rejects_invalid_sdk_input_without_guessing(self):
        from quantlab.trading.adapters.shioaji.tick_stream import normalise_tick

        from types import SimpleNamespace

        class UnknownSession:
            def session_at(self, key, at):
                return at.date(), 'UNKNOWN'

        class MissingCalendar:
            def session_at(self, key, at):
                raise DomainError('calendar_missing', 'no calendar')

        for changes, received, resolver in (
            ({'close': 0}, NOW, None),
            ({'close': -1}, NOW, None),
            ({}, NOW - timedelta(seconds=1), None),
            ({}, NOW, UnknownSession()),
            ({}, NOW, MissingCalendar()),
            ({'volume': -1}, NOW, None),
            ({'datetime': NOW.replace(tzinfo=None)}, NOW, None),
        ):
            with self.subTest(changes=changes, received=received, resolver=resolver):
                _, _, _, valid_resolver = tick_gateway()
                raw = SimpleNamespace(**dict({'datetime': NOW, 'close': 10, 'volume': 1}, **changes))
                with self.assertRaises(DomainError):
                    normalise_tick(raw, 'WATCH:0', received, resolver or valid_resolver)
        with self.assertRaises(DomainError) as caught:
            normalise_tick(SimpleNamespace(datetime=NOW, close=10, volume=1), 'WATCH:0', NOW, None)
        self.assertEqual(caught.exception.code, 'calendar_missing')

    def test_callback_exception_is_recorded_and_next_tick_flows(self):
        gateway, sdk, _, _ = tick_gateway()
        gateway.subscribe(('WATCH:0',))

        class BrokenTick:
            code = '0'

            @property
            def datetime(self):
                raise RuntimeError('sensitive SDK message')

        with self.assertLogs('quantlab.trading.adapters.shioaji.tick_stream', level='ERROR') as logs:
            self.assertIsNone(sdk.callbacks['fop']('TAIFEX', BrokenTick()))
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn('sensitive SDK message', logs.output[0])
        sdk.emit()
        self.assertEqual(len(gateway.drain_ticks(9)), 1)

    def test_threaded_delivery_is_bounded_and_accounts_for_every_tick(self):
        for limit in (3, 100):
            with self.subTest(limit=limit):
                gateway, sdk, _, _ = tick_gateway(market_settings=LiveMarketSettings(queue_limit=limit))
                gateway.subscribe(('WATCH:0',))
                results = []
                producer = Thread(target=lambda: results.extend(sdk.emit() for _ in range(100)), daemon=True)
                producer.start()
                producer.join(1)
                self.assertFalse(producer.is_alive())
                self.assertEqual(len(results), 100)
                ticks = gateway.drain_ticks(100)
                losses = gateway.drain_tick_losses()
                self.assertEqual(len(ticks), limit)
                self.assertEqual(len(ticks) + sum(loss.count for loss in losses), 100)
                self.assertEqual(gateway.drain_tick_losses(), ())


class SlowClockTests(unittest.TestCase):
    """A computer whose clock is behind the exchange sees trades that have not happened yet. On 2026-12-23 it was 0.171 s
    behind, a trade arrives after 0.03 s, and the callback refused nearly every trade of the day."""

    def setUp(self):
        self.gateway, self.sdk, self.clock, self.resolver = tick_gateway()
        self.gateway.tick_stream.elapsed = lambda: (self.clock.now() - NOW).total_seconds()
        self.gateway.subscribe(('WATCH:0', 'WATCH:1'))
        self.log = 'quantlab.trading.adapters.shioaji.tick_stream'

    def later(self, **delta):
        self.clock.value = NOW + timedelta(**delta)

    def test_a_trade_ahead_of_the_clock_waits_until_the_clock_has_reached_it(self):
        traded = NOW + timedelta(milliseconds=141)
        with self.assertLogs(self.log, level='WARNING'):
            self.sdk.emit(datetime=traded)
        for waited in (0, 140):
            self.later(milliseconds=waited)
            self.assertEqual(self.gateway.drain_ticks(9), ())
        self.later(milliseconds=141)
        (tick,) = self.gateway.drain_ticks(9)
        self.assertEqual((tick.source_at, tick.received_at), (traded, traded))
        self.assertEqual((self.gateway.drain_ticks(9), self.gateway.drain_tick_losses()), ((), ()))

    def test_no_trade_is_lost_and_their_order_stays(self):
        seen = []
        with self.assertLogs(self.log, level='WARNING') as logs:
            for n in range(300):
                traded = NOW + timedelta(milliseconds=10 * n)
                self.clock.value = traded + timedelta(milliseconds=30 - 171)
                self.sdk.emit(datetime=traded, close=100 + n)
                if n % 50 == 49:
                    seen += self.gateway.drain_ticks(1000)
                    self.assertTrue(all(tick.source_at <= tick.received_at <= self.clock.value for tick in seen))
            self.later(seconds=5)
            seen += self.gateway.drain_ticks(1000)
        self.assertEqual([tick.price for tick in seen], [D(100 + n) for n in range(300)])
        self.assertEqual(self.gateway.drain_tick_losses(), ())
        self.assertEqual(len(logs.output), 1, 'said once, not with every trade')

    def test_trades_of_one_moment_keep_the_order_of_their_arrival(self):
        for price in (103, 101, 102):
            self.sdk.emit(datetime=NOW + timedelta(milliseconds=100), close=price)
        self.sdk.emit(datetime=NOW + timedelta(milliseconds=50), close=100)
        self.later(seconds=1)
        self.assertEqual([tick.price for tick in self.gateway.drain_ticks(9)], [D(100), D(103), D(101), D(102)])

    def test_a_trade_that_waited_goes_before_a_later_one_that_did_not(self):
        self.sdk.emit(datetime=NOW + timedelta(milliseconds=100), close=101)
        self.later(milliseconds=300)
        self.sdk.emit(datetime=NOW + timedelta(milliseconds=200), close=102)
        self.assertEqual([tick.price for tick in self.gateway.drain_ticks(9)], [D(101), D(102)])

    def test_beyond_the_bound_the_trade_counts_as_lost_and_the_minute_as_incomplete(self):
        service = LiveMarketService(self.gateway, self.clock, self.resolver)
        service.allocate(('WATCH:0',))
        self.sdk.emit(datetime=NOW)
        self.sdk.emit(datetime=NOW + MAX_CLOCK_BEHIND)
        with self.assertLogs(self.log, level='WARNING') as logs:
            for extra in (1, 5):
                self.sdk.emit(datetime=NOW + MAX_CLOCK_BEHIND + timedelta(milliseconds=extra))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(len(self.gateway.tick_stream._waiting), 1, 'the bound itself still waits')
        service.poll(in_session=True)
        self.assertTrue(service.watch('WATCH:0').bars[0].incomplete)
        (issue,) = service.issues
        self.assertEqual((issue.instrument_id, issue.count, issue.code), ('WATCH:0', 2, 'tick_clock_behind'))
        self.later(seconds=10)
        self.assertEqual(len(self.gateway.drain_ticks(9)), 1, 'a refused trade never comes back')

    def test_waiting_trades_count_towards_the_bound_of_the_queue(self):
        gateway, sdk, clock, _ = tick_gateway(market_settings=LiveMarketSettings(queue_limit=2))
        gateway.subscribe(('WATCH:0',))
        for n in range(4):
            sdk.emit(datetime=NOW + timedelta(milliseconds=100 * (n % 2)))
        clock.value += timedelta(seconds=1)
        self.assertEqual(len(gateway.drain_ticks(9)), 2)
        (loss,) = gateway.drain_tick_losses()
        self.assertEqual((loss.count, loss.code), (2, 'tick_queue_overflow'))

    def test_a_clock_that_is_set_back_does_not_keep_trades_waiting_for_minutes(self):
        self.sdk.emit(datetime=NOW + timedelta(milliseconds=100))
        self.later(minutes=-5)
        self.assertEqual(self.gateway.drain_ticks(9), ())
        (loss,) = self.gateway.drain_tick_losses()
        self.assertEqual((loss.count, loss.code), (1, 'tick_clock_behind'))
        self.later(seconds=1)
        self.assertEqual(self.gateway.drain_ticks(9), ())

    def test_the_receipt_is_the_time_of_the_computer_not_of_the_trade(self):
        self.later(milliseconds=250)
        self.sdk.emit()
        (tick,) = self.gateway.drain_ticks(9)
        self.assertEqual((tick.source_at, tick.received_at), (NOW, NOW + timedelta(milliseconds=250)))

    def test_the_lag_of_the_clock_is_that_of_the_first_trade_after_a_subscription(self):
        """It dates that subscription. One wrong stamp of another instrument, or a clock that was right later, must not."""
        stream, milliseconds = self.gateway.tick_stream, lambda number: timedelta(milliseconds=number)
        self.assertEqual(stream.lag('WATCH:0'), timedelta(0))
        for ahead in (100, 3000, 40):
            self.sdk.emit(datetime=NOW + milliseconds(ahead))
        self.assertEqual((stream.lag('WATCH:0'), stream.lag('WATCH:1')), (milliseconds(100), timedelta(0)))
        self.sdk.emit('1', datetime=NOW + timedelta(hours=1))
        self.assertEqual(stream.lag('WATCH:1'), MAX_CLOCK_BEHIND, 'a trade beyond the bound is lost, and marked as such')
        stream.set_active({'WATCH:0'})
        stream.set_active({'WATCH:0', 'WATCH:1'})
        self.later(milliseconds=30)
        self.sdk.emit('1', datetime=NOW)
        self.assertEqual((stream.lag('WATCH:0'), stream.lag('WATCH:1')), (milliseconds(100), timedelta(0)), 'subscribed again')

    def test_a_clock_that_was_set_since_the_subscription_dated_it_by_that_much_too_early(self):
        stream = self.gateway.tick_stream
        for passed, moved, ahead, expected in (
            (60, 0, 0.5, 0.5),
            (60, 300, 0.5, 300.5),
            (60, 300, 3600, 302),
            (60, -300, 0.5, 0),
            (60, -0.25, 0.5, 0.25),
            (60, 300, -0.5, 300),
        ):
            with self.subTest(moved=moved, ahead=ahead):
                start = self.clock.now()
                stream.elapsed = lambda: 1000.0
                stream.set_active(set())
                stream.set_active({'WATCH:0'})
                stream.elapsed = lambda: 1000.0 + passed
                stream.set_active({'WATCH:0', 'WATCH:1'})
                now = start + timedelta(seconds=passed + moved)
                with patch.object(stream, 'clock', SimpleNamespace(now=lambda: now)):
                    self.sdk.emit(datetime=now + timedelta(seconds=ahead))
                self.assertEqual(stream.lag('WATCH:0'), timedelta(seconds=expected))

    def test_handing_a_subscription_over_measures_its_lag_anew_and_names_what_had_arrived(self):
        stream, milliseconds = self.gateway.tick_stream, lambda number: timedelta(milliseconds=number)
        for code, ahead in (('0', 300), ('0', -10), ('0', 200), ('1', 100), ('0', 9000), ('1', 9000)):
            self.sdk.emit(code, datetime=NOW + milliseconds(ahead))
        before, loss = stream.hand_over('WATCH:0')
        self.assertEqual([tick.source_at - NOW for tick in before], [milliseconds(-10), milliseconds(200), milliseconds(300)])
        self.assertEqual((loss.instrument_id, loss.count, loss.first_source_at), ('WATCH:0', 1, NOW + milliseconds(9000)))
        self.assertEqual([other.instrument_id for other in stream.drain_tick_losses()], ['WATCH:1'])
        self.assertEqual(stream.lag('WATCH:0'), timedelta(0))
        self.sdk.emit(datetime=NOW + milliseconds(700))
        self.assertEqual((stream.lag('WATCH:0'), stream.lag('WATCH:1')), (milliseconds(700), milliseconds(100)))
        self.later(seconds=1)
        self.assertEqual(len(self.gateway.drain_ticks(9)), 5)  # nothing is taken from the delivery
        self.assertEqual(stream.hand_over('WATCH:0'), ((), None))

    def test_only_a_trade_that_is_delivered_reaches_the_quote(self):
        seen = []
        self.gateway.tick_stream.on_accepted = lambda raw, tick: seen.append(tick.source_at - NOW)
        for ahead in (0, 100, 2001):
            self.sdk.emit(datetime=NOW + timedelta(milliseconds=ahead))
        self.assertEqual(seen, [timedelta(0), timedelta(milliseconds=100)])

    def test_the_order_survives_a_change_of_the_watched_instruments(self):
        for code, ahead in [('0', 300), ('0', 200), ('1', 500), ('0', 150), ('1', 450), ('1', 700), ('0', 750), ('1', 650), ('1', 400)]:
            self.sdk.emit(code, datetime=NOW + timedelta(milliseconds=ahead))
        self.gateway.tick_stream.set_active({'WATCH:1'})
        self.later(seconds=1)
        self.assertEqual([(tick.source_at - NOW) / timedelta(milliseconds=1) for tick in self.gateway.drain_ticks(9)], [400, 450, 500, 650, 700])

    def test_an_instrument_that_is_dropped_while_its_trade_is_read_gets_none(self):
        stream, original = self.gateway.tick_stream, self.gateway.tick_stream.tick_normalizer
        stream.tick_normalizer = lambda *args: (stream.set_active({'WATCH:1'}), original(*args))[1]
        self.sdk.emit()
        self.assertEqual((self.gateway.drain_ticks(9), self.gateway.drain_tick_losses()), ((), ()))

    def test_an_instrument_that_is_no_longer_watched_leaves_nothing_waiting(self):
        for code in ('0', '1'):
            self.sdk.emit(code, datetime=NOW + timedelta(milliseconds=100))
        self.gateway.tick_stream.set_active({'WATCH:1'})
        self.later(seconds=1)
        self.assertEqual([tick.instrument_id for tick in self.gateway.drain_ticks(9)], ['WATCH:1'])

    def snapshot(self, **ahead):
        stamp = wall_ns(NOW + timedelta(**ahead))
        self.sdk.snapshots = lambda contracts, **_: [SimpleNamespace(ts=stamp, buy_price=99, sell_price=101, close=100)]
        return self.gateway.latest('WATCH:0')

    def test_a_snapshot_ahead_of_the_clock_serves_the_next_round(self):
        """The exits are priced with these. Every one was refused, and the quote stayed the one of before."""
        self.assertIsNone(self.snapshot(milliseconds=141))
        self.later(milliseconds=500)
        first = self.snapshot(milliseconds=641)
        self.assertEqual((first.source_at, first.received_at), (NOW + timedelta(milliseconds=141), NOW + timedelta(milliseconds=500)))
        self.later(milliseconds=1000)
        self.assertEqual(self.snapshot(milliseconds=1141).source_at, NOW + timedelta(milliseconds=641))
        self.assertEqual(self.snapshot(milliseconds=990).source_at, NOW + timedelta(milliseconds=990), 'one that is not ahead is used at once')
        self.later(milliseconds=2000)
        self.assertIsNone(self.snapshot(milliseconds=2100), 'and what waited before it is dropped')

    def test_a_round_that_comes_too_soon_keeps_the_older_snapshot_waiting(self):
        self.assertIsNone(self.snapshot(milliseconds=900))
        self.later(milliseconds=500)
        self.assertIsNone(self.snapshot(milliseconds=1400))
        self.later(milliseconds=1000)
        self.assertEqual(self.snapshot(milliseconds=1900).source_at, NOW + timedelta(milliseconds=900))

    def test_a_snapshot_that_waited_for_a_slow_round_is_still_good(self):
        self.assertIsNone(self.snapshot(milliseconds=100))
        self.later(seconds=9)
        self.assertEqual(self.snapshot(seconds=9, milliseconds=100).source_at, NOW + timedelta(milliseconds=100))

    def test_a_snapshot_that_waited_through_an_interruption_is_dropped(self):
        self.assertIsNone(self.snapshot(milliseconds=100))
        self.later(minutes=75)
        self.assertIsNone(self.snapshot(minutes=75, milliseconds=100))
        self.later(minutes=75, milliseconds=500)
        self.assertEqual(self.snapshot(minutes=75, milliseconds=600).source_at, NOW + timedelta(minutes=75, milliseconds=100))

    def test_a_snapshot_beyond_the_bound_is_refused_as_before(self):
        with self.assertRaises(DomainError) as raised:
            self.snapshot(milliseconds=2001)
        self.assertEqual(raised.exception.code, 'validation_failed')


if __name__ == '__main__':
    unittest.main()
