"""Runtime alert composition with fake sessions, live ticks and session-end bars."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from quantlab.trading.application.alert_contracts import AlertCommand, AlertOperation, AlertRuleData
from quantlab.trading.application.contracts import MarketHealthView, MarketWatchView
from quantlab.trading.domain.alerts import AlertKind, AlertRule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.market_alerts import attach_alerts
from tests.test_alert_service import FakeFacade, fake_sdk

BASE = datetime(2026, 11, 2, 1, 10, tzinfo=timezone.utc)
ID = 'TWSE:2330'
OTHER = 'TWSE:2317'


def candle(close=100, *, at=BASE, opening=100, high=None, low=None, final=True):
    return LiveBar(
        ID,
        at,
        at + timedelta(minutes=1),
        at.astimezone(timezone(timedelta(hours=8))).date(),
        'DAY',
        D(opening),
        D(max(opening, close) if high is None else high),
        D(min(opening, close) if low is None else low),
        D(close),
        10,
        final,
    )


class TraceFacade(FakeFacade):
    def __init__(self, trace):
        super().__init__()
        self.trace = trace

    def subscribe_scanner(self, scanner, **kwargs):
        self.trace.append('scanner-subscribe')
        super().subscribe_scanner(scanner, **kwargs)

    def unsubscribe_scanner(self, scanner, **kwargs):
        self.trace.append('scanner-unsubscribe')
        super().unsubscribe_scanner(scanner, **kwargs)


class FakeSession:
    def __init__(self, trace):
        self.connected = True
        self.facade, self.sdk_module, self.trace = TraceFacade(trace), fake_sdk(), trace

    def disconnect(self):
        self.trace.append('logout')
        self.connected = False


class FakeMarket:
    def __init__(self, trace):
        self.trace = trace
        self.watchlist = (ID,)
        self.selected = ID
        self.time = BASE
        self.freshness = 'LIVE'
        self.backfill_id = ''
        self.queued_ids = set()
        self.saved = []
        self.fail_save = False
        self.bars = ()
        self.session = NS(connected=True)
        self.history = NS(
            settings=NS(daily_lookback_days=365),
            state=lambda: NS(running=self.backfill_id),
            is_backfilling=lambda key: key == self.backfill_id or key in self.queued_ids,
            on_complete=lambda key: self.trace.append('prior-history-complete'),
        )
        self.store = NS(read=self.read)
        self.reads = self.accesses = 0
        self.on_tick = lambda tick, bars: self.trace.append('prior-tick')
        self.on_bars = lambda *args: self.trace.append('prior-bars')
        self.save_watchlist = self.save

    def now(self):
        return self.time

    def read(self, instrument_id, start, end):
        self.reads += 1
        return tuple(bar for bar in self.bars if bar.instrument_id == instrument_id and start <= bar.start < end)

    @contextmanager
    def store_access(self):
        self.accesses += 1
        yield

    def views(self):
        return tuple(
            MarketWatchView(key, reference_price=D(100), health=MarketHealthView(key, self.freshness)) for key in (ID, OTHER, 'INDEX:IX0001', 'INDEX:IX0043')
        )

    def save(self, requested):
        if self.fail_save:
            raise DomainError('operation_failed', 'fake save failure')
        self.trace.append('persist-watchlist')
        self.saved.append(requested)


class MarketAlertsRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.tmp.cleanup)
        self.trace = []
        self.market = FakeMarket(self.trace)
        self.connection = NS(on_connected=lambda session: self.trace.append('prior-connected'), on_disconnected=lambda: self.trace.append('prior-disconnected'))
        self.bundle = NS(launch=NS(root=Path(self.tmp.name)), market_terminal=self.market, market_connection=self.connection)
        attach_alerts(self.bundle)
        self.alerts = self.bundle.alerts

    def add(self, rule):
        return self.alerts.execute(AlertCommand(AlertOperation.ADD, rule=AlertRuleData.from_rule(rule)))

    def tick(self, price, *, instrument_id=ID, seconds=0, bars=()):
        stamp = BASE + timedelta(seconds=seconds)
        self.market.time = stamp
        tick = Tick(instrument_id, D(price), 1, stamp, stamp, stamp.date())
        self.market.on_tick(tick, bars)
        self.alerts.poll()

    def heartbeat(self, rows, now):
        self.market.on_bars(ID, rows, now, now.date())
        self.alerts.poll()

    def snapshot(self):
        return self.alerts.execute(AlertCommand())

    def test_startup_is_offline_and_market_callbacks_remain_chained(self):
        self.assertEqual((), self.snapshot().rules)
        self.assertEqual((), self.snapshot().events)
        self.assertEqual([], self.trace)
        self.tick(99)
        self.assertEqual(['prior-tick'], self.trace)
        self.assertIsNone(self.alerts.service.scanner)

    def test_instrument_watchlist_fixed_indices_and_market_scanner_scope(self):
        self.add(AlertRule('individual', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.add(AlertRule('watch', AlertKind.CHANGE_PERCENT, scope='WATCHLIST', params={'percent': 2}))
        self.add(AlertRule('market', AlertKind.PRICE_JUMP, scope='MARKET'))
        session = FakeSession(self.trace)
        self.connection.on_connected(session)
        self.tick(99)
        self.tick(102, seconds=1)
        self.assertEqual({'individual', 'watch'}, {event.rule_id for event in self.snapshot().events})
        self.tick(105, instrument_id='INDEX:IX0001', seconds=2)
        self.assertEqual('INDEX:IX0001', self.snapshot().events[-1].instrument_id)
        session.facade.callback(NS(scanner=NS(id='trade_surge'), exchange='TSE', quote=NS(code='2317', close='102', datetime=BASE)))
        events = self.alerts.poll()
        self.assertEqual(1, len(events))
        self.assertEqual('market', events[0].rule_id)
        self.assertEqual(OTHER, events[0].instrument_id)

    def test_successful_watchlist_persistence_updates_filter_failed_save_does_not(self):
        self.add(AlertRule('watch', AlertKind.VOLUME_BURST, scope='WATCHLIST'))
        session = FakeSession(self.trace)
        self.connection.on_connected(session)
        self.market.save_watchlist((OTHER,))
        self.assertEqual((OTHER,), self.alerts.service.watchlist)
        self.market.fail_save = True
        with self.assertRaises(DomainError):
            self.market.save_watchlist((ID,))
        self.assertEqual((OTHER,), self.alerts.service.watchlist)
        for code in ('2330', '2317'):
            session.facade.callback(NS(scanner=NS(id='burst'), exchange='TSE', quote=NS(code=code, close='102', datetime=BASE)))
        self.assertEqual((OTHER,), tuple(event.instrument_id for event in self.alerts.poll()))
        self.assertEqual([(OTHER,)], self.market.saved)

    def test_scanner_subscriptions_stop_before_logout_and_reconnect_enabled_only(self):
        self.add(AlertRule('scanner', AlertKind.LIMIT_UP, scope='MARKET'))
        first = FakeSession(self.trace)
        self.connection.on_connected(first)
        self.assertEqual('prior-connected', self.trace[0])
        self.assertEqual(6, sum(item == 'scanner-subscribe' for item in self.trace))
        self.connection.on_disconnected()
        first.disconnect()
        self.assertLess(self.trace.index('scanner-unsubscribe'), self.trace.index('logout'))
        self.assertEqual('prior-disconnected', self.trace[-2])
        self.assertIsNone(self.alerts.service.scanner)
        second = FakeSession(self.trace)
        self.connection.on_connected(second)
        self.assertEqual(6, len(second.facade.calls))
        self.alerts.execute(AlertCommand(AlertOperation.ENABLE, rule_id='scanner', enabled=False))
        self.assertEqual(12, len(second.facade.calls))
        self.assertTrue(all(call[0] == 'unsubscribe' for call in second.facade.calls[6:]))

    def test_delayed_stopped_and_backfill_ticks_do_not_trigger(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        for offset, freshness, running in ((0, 'DELAYED', ''), (100, 'STOPPED', ''), (200, 'LIVE', ID)):
            self.market.freshness, self.market.backfill_id = freshness, running
            self.tick(99, seconds=offset)
            self.tick(101, seconds=offset + 1)
            self.assertEqual((), self.snapshot().events)
        self.market.freshness, self.market.backfill_id = 'LIVE', ''
        self.tick(99, seconds=300)
        self.tick(101, seconds=301)
        self.assertEqual(1, len(self.snapshot().events))

    def test_prior_day_range_comes_from_official_cached_bars(self):
        prior = BASE - timedelta(days=3)
        self.market.bars = (candle(at=prior, high=105, low=95),)
        self.add(AlertRule('r', AlertKind.PREV_DAY_BREAK, instrument_id=ID))
        self.tick(101)
        self.tick(106, seconds=1)
        self.assertEqual(1, len(self.snapshot().events))
        self.assertEqual(AlertKind.PREV_DAY_BREAK, self.snapshot().events[0].kind)
        self.assertEqual((1, 1), (self.market.reads, self.market.accesses), 'the read is spared while the store is left alone')

    def test_final_heartbeat_uses_current_clock_and_works_after_session_close(self):
        self.add(AlertRule('r', AlertKind.FAST_MOVE, instrument_id=ID, params={'minutes': 1}))
        first = candle(at=BASE - timedelta(minutes=1))
        forming = candle(200, final=False)
        self.tick(100, bars=(first, forming))
        self.assertEqual((), self.snapshot().events)
        now = BASE + timedelta(minutes=1)
        # Complete-bar signals are valid at session-end even when tick freshness is CLOSED.
        self.market.freshness = 'CLOSED'
        self.heartbeat((first, replace(forming, final=True)), now)
        self.assertEqual(1, len(self.snapshot().events))
        self.assertEqual(now, self.snapshot().events[0].occurred_at)
        self.heartbeat((first, replace(forming, final=True)), now)
        self.assertEqual(1, len(self.snapshot().events))
        self.assertIn('prior-bars', self.trace)

    def test_final_heartbeat_rejects_disconnected_stale_backfill_and_incomplete(self):
        self.add(AlertRule('r', AlertKind.FAST_MOVE, instrument_id=ID, params={'minutes': 1}))
        first = candle(at=BASE - timedelta(minutes=1))
        forming = candle(200, final=False)
        self.tick(100, bars=(first, forming))
        now = BASE + timedelta(minutes=1)
        bars = (first, replace(forming, final=True))
        self.market.session.connected = False
        self.heartbeat(bars, now)
        self.market.session.connected = True
        self.market.freshness = 'STOPPED'
        self.heartbeat(bars, now)
        self.market.freshness, self.market.backfill_id = 'LIVE', ID
        self.heartbeat(bars, now)
        self.market.backfill_id = ''
        self.heartbeat((first, replace(forming, final=True, incomplete=True)), now)
        self.assertEqual((), self.snapshot().events)

    def test_queued_backfill_suppresses_ticks_without_seeding_incomplete_history(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.market.queued_ids.add(ID)
        self.tick(99)
        self.tick(101, seconds=1)
        self.assertEqual((), self.snapshot().events)
        self.assertEqual(0, self.market.reads)
        self.market.queued_ids.clear()
        self.market.history.on_complete(ID)
        self.tick(99, seconds=2)
        self.tick(101, seconds=3)
        self.assertEqual(1, len(self.snapshot().events))
        self.assertEqual(1, self.market.reads)

    def test_backfill_completion_without_any_ticks_invalidates_and_reseeds_history(self):
        self.add(AlertRule('r', AlertKind.PREV_DAY_BREAK, instrument_id=ID))
        self.tick(101)
        self.assertEqual(1, self.market.reads)
        self.assertEqual((), self.snapshot().events)
        # Official history appears entirely between poll ticks.
        self.market.bars = (candle(at=BASE - timedelta(days=3), high=105, low=95),)
        self.market.history.on_complete(ID)
        self.alerts.poll()
        self.assertEqual(1, self.market.reads)
        self.assertIn('prior-history-complete', self.trace)
        self.tick(106, seconds=1)
        self.assertEqual(2, self.market.reads)
        self.assertEqual(1, len(self.snapshot().events))
        self.assertEqual(D(106), self.snapshot().events[0].value)

    def test_editing_the_watchlist_while_rules_are_evaluated_cannot_deadlock(self):
        """A rule reads the market under the alert lock, so nothing under the market lock may wait for the alerts."""
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        market_lock, evaluating, editing = RLock(), Event(), Event()
        read_views = self.market.views

        def views():
            evaluating.set()
            self.assertTrue(editing.wait(5))
            self.assertTrue(market_lock.acquire(timeout=5), 'the edit holds the market and waits for the alerts')
            try:
                return read_views()
            finally:
                market_lock.release()

        def edit():
            with market_lock:
                editing.set()
                self.market.save_watchlist((ID, OTHER))
                self.market.on_tick(Tick(OTHER, D(5), 1, BASE, BASE, BASE.date()), ())
                self.market.on_bars(OTHER, (candle(),), BASE, BASE.date())

        self.market.views = views
        self.market.on_tick(Tick(ID, D(99), 1, BASE, BASE, BASE.date()), ())
        failures = []

        def evaluate():
            try:
                self.alerts.poll()
            except AssertionError as error:
                failures.append(error)

        rules = Thread(target=evaluate, daemon=True)
        rules.start()
        self.assertTrue(evaluating.wait(5))
        editor = Thread(target=edit, daemon=True)
        editor.start()
        editor.join(3)
        self.assertFalse(editor.is_alive(), 'the edit waits for the alert evaluation')
        rules.join(6)
        self.assertEqual((rules.is_alive(), failures), (False, []))
        self.assertEqual((ID, OTHER), self.alerts.service.watchlist)

    def test_a_failing_rule_never_reaches_the_market_poll_and_only_loses_that_round(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.tick(99)
        append = self.alerts.service.store.append_event
        self.alerts.service.store.append_event = lambda event: (_ for _ in ()).throw(PermissionError('locked'))
        stamp = BASE + timedelta(seconds=1)
        self.market.time = stamp
        self.market.on_tick(Tick(ID, D(101), 1, stamp, stamp, stamp.date()), ())
        with self.assertRaises(PermissionError):
            self.alerts.poll()
        self.assertEqual('prior-tick', self.trace[-1])
        self.alerts.service.store.append_event = append
        self.alerts.poll()
        self.assertEqual((), self.snapshot().events)
        self.tick(99, seconds=61)
        self.tick(101, seconds=62)
        self.assertEqual(1, len(self.snapshot().events))

    def test_one_broken_instrument_costs_neither_the_other_alerts_nor_memory(self):
        self.market.watchlist = (ID, OTHER)
        self.add(AlertRule('other', AlertKind.PRICE_CROSS, instrument_id=OTHER))
        self.add(AlertRule('scan', AlertKind.PRICE_JUMP, scope='MARKET'))
        session = FakeSession(self.trace)
        self.connection.on_connected(session)
        read = self.market.store.read

        def broken(instrument_id, *args):
            if instrument_id == ID:
                raise OSError('locked')
            return read(instrument_id, *args)

        self.market.store.read = broken
        session.facade.callback(NS(scanner=NS(id='trade_surge'), exchange='TSE', quote=NS(code='2317', close='102', datetime=BASE)))
        for second, price in enumerate((99, 101, 99, 101, 99, 101)):
            stamp = BASE + timedelta(seconds=second)
            for key, value in ((ID, 100), (OTHER, price)):
                self.market.on_tick(Tick(key, D(value), 1, stamp, stamp, stamp.date()), ())
            try:
                self.alerts.poll()
            except (OSError, DomainError):
                pass
        self.assertEqual({'other', 'scan'}, {event.rule_id for event in self.snapshot().events})
        self.assertLessEqual(sum(map(len, self.alerts._pending.values())), 4)

    def test_the_waiting_facts_of_an_instrument_are_evaluated_in_their_order(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        for second, price in enumerate((99, 101)):
            stamp = BASE + timedelta(seconds=second)
            self.market.on_tick(Tick(ID, D(price), 1, stamp, stamp, stamp.date()), ())
        self.assertEqual([D(101)], [event.value for event in self.alerts.poll()])

    def test_an_instrument_that_leaves_the_screen_during_the_evaluation_costs_only_itself(self):
        self.market.watchlist = (ID, OTHER)
        self.add(AlertRule('other', AlertKind.PRICE_CROSS, instrument_id=OTHER))
        self.tick(99, instrument_id=OTHER)
        read_views = self.market.views
        self.market.views = lambda: tuple(view for view in read_views() if view.instrument_id != ID)
        stamp = BASE + timedelta(seconds=1)
        self.market.time = stamp
        self.market.on_bars(ID, (candle(),), stamp, stamp.date())
        for key in (ID, OTHER):
            self.market.on_tick(Tick(key, D(101), 1, stamp, stamp, stamp.date()), ())
        self.assertEqual(['other'], [event.rule_id for event in self.alerts.poll()])

    def test_a_tick_polled_while_the_session_ends_does_not_reach_the_next_session(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.connection.on_disconnected()
        self.tick(99)  # the market still counts as connected for a moment
        self.market.on_tick(Tick(ID, D(99), 1, BASE, BASE, BASE.date()), ())
        self.connection.on_connected(FakeSession(self.trace))
        self.tick(101, seconds=1)
        self.assertEqual((), self.snapshot().events)

    def test_a_disconnect_drops_the_facts_that_were_not_evaluated(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.market.on_tick(Tick(ID, D(99), 1, BASE, BASE, BASE.date()), ())
        self.connection.on_disconnected()
        self.connection.on_connected(FakeSession(self.trace))
        self.alerts.poll()
        self.tick(101, seconds=1)  # the leftover 99 of the previous session would make this a cross
        self.assertEqual((), self.snapshot().events)

    def test_one_failed_history_read_does_not_disable_an_instrument_for_the_day(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        read, self.market.store.read = self.market.store.read, lambda *args: (_ for _ in ()).throw(OSError('locked'))
        with patch('quantlab.trading.runtime.market_alerts.monotonic', return_value=1000.0), self.assertRaises(OSError):
            self.tick(99)
        self.market.store.read = read
        with patch('quantlab.trading.runtime.market_alerts.monotonic', return_value=1010.0):
            self.tick(99, seconds=1)
            self.tick(101, seconds=2)
        self.assertEqual(1, len(self.snapshot().events))

    def test_an_unreadable_history_is_not_read_again_with_every_tick(self):
        """A year of minutes can take seconds to fail, on the thread that also sends protective exits."""
        for fault in (OSError('damaged'), DomainError('kline_store_unavailable', 'a price that is no number')):
            with self.subTest(fault=fault):
                self.setUp()
                self.market.watchlist = (ID, OTHER)
                self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
                read, clock, asked = self.market.store.read, [1000.0], []

                def damaged(instrument_id, *args):
                    asked.append(instrument_id)
                    if instrument_id == ID:
                        raise fault
                    return read(instrument_id, *args)

                def tick(price, second):
                    try:
                        self.tick(price, seconds=second)
                    except (OSError, DomainError):
                        return False
                    return True

                self.market.store.read = damaged
                with patch('quantlab.trading.runtime.market_alerts.monotonic', lambda: clock[0]):
                    self.assertFalse(any([tick(99, 0), tick(99, 1)]))
                    clock[0] += 9.9
                    self.assertFalse(tick(99, 2))
                    self.assertEqual(asked, [ID])
                    self.tick(99, instrument_id=OTHER, seconds=3)
                    self.assertEqual(asked, [ID, OTHER], 'one damaged stock keeps no other from its history')
                    self.market.store.read = read
                    clock[0] += 0.1
                    self.assertTrue(all([tick(99, 4), tick(101, 5)]))
                self.assertEqual(1, len(self.snapshot().events))

    def test_a_history_is_read_again_at_once_when_the_reason_to_wait_is_gone(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        read = self.market.store.read
        reconnect = lambda: (self.connection.on_disconnected(), self.connection.on_connected(FakeSession(self.trace)))
        for fault, afterwards in (
            (DomainError('kline_store_checking'), lambda: None),
            (OSError('damaged'), lambda: self.market.history.on_complete(ID)),
            (OSError('damaged'), reconnect),
        ):
            with self.subTest(fault=fault):
                self.market.history.on_complete(ID)
                self.market.store.read = Mock(side_effect=fault)
                with self.assertRaises(type(fault)):
                    self.tick(99)
                self.market.store.read = Mock(side_effect=read)
                afterwards()
                self.tick(99, seconds=1)
                self.assertEqual(self.market.store.read.call_count, 1)

    def crossed_at_the_open(self, keys):
        """Two trades of every instrument in the first second, the second one across the price of its rule; nothing is evaluated yet."""
        self.market.watchlist = tuple(key for key in keys if not key.startswith('INDEX:'))
        for key in keys:
            self.add(AlertRule('r' + key[-4:], AlertKind.PRICE_CROSS, instrument_id=key))
        asked, read = [], self.market.store.read
        self.market.store.read = lambda instrument_id, *args: (asked.append(instrument_id), read(instrument_id, *args))[1]
        for second, price in ((0, 99), (1, 101)):
            self.market.time = BASE + timedelta(seconds=second)
            for key in keys:
                self.market.on_tick(Tick(key, D(price), 1, self.market.time, self.market.time, BASE.date()), ())
        return asked

    def test_one_round_reads_the_history_of_one_instrument_in_the_order_of_arrival(self):
        """The first trade of a day reads a year of minutes. Sixteen of them in one round kept protective exits waiting for half a minute."""
        keys = (OTHER, 'INDEX:IX0001', ID)
        asked, progress = self.crossed_at_the_open(keys), []
        for _ in range(4):
            self.alerts.poll()
            progress.append((len(asked), len(self.snapshot().events)))
        self.assertEqual(progress, [(1, 1), (2, 2), (3, 3), (3, 3)])
        self.assertEqual(asked, list(keys))

    def test_a_trade_that_waits_for_its_turn_is_judged_as_it_arrived(self):
        """Without another trade an instrument counts as delayed after ten seconds, which the reads of the others can take."""
        self.crossed_at_the_open((ID, OTHER, 'INDEX:IX0001'))
        self.alerts.poll()
        self.market.freshness = 'DELAYED'
        self.tick(99, seconds=20)  # evaluated in a later round, and this one did arrive late
        self.tick(101, seconds=21)
        for _ in range(3):
            self.alerts.poll()
        self.assertEqual(sorted(event.instrument_id for event in self.snapshot().events), sorted((ID, OTHER, 'INDEX:IX0001')))

    def test_every_waiting_trade_of_one_instrument_keeps_the_table_of_its_own_round(self):
        for live, delayed, events in (((99, 101), (99,), 1), ((99,), (101,), 0)):
            with self.subTest(live=live, delayed=delayed):
                self.setUp()
                self.crossed_at_the_open((ID, 'INDEX:IX0001'))
                self.add(AlertRule('last', AlertKind.PRICE_CROSS, instrument_id=OTHER))
                self.market.watchlist = (ID, OTHER)
                for second, price in enumerate(live):
                    self.market.on_tick(Tick(OTHER, D(price), 1, BASE + timedelta(seconds=second), BASE + timedelta(seconds=second), BASE.date()), ())
                self.alerts.poll()
                self.market.freshness = 'DELAYED'
                for second, price in enumerate(delayed, 20):
                    self.tick(price, instrument_id=OTHER, seconds=second)
                self.alerts.poll()
                self.assertEqual(sum(event.instrument_id == OTHER for event in self.snapshot().events), events)

    def test_a_disconnect_also_drops_what_waited_for_its_turn(self):
        self.crossed_at_the_open((ID, OTHER))
        self.alerts.poll()  # the second instrument waits
        self.connection.on_disconnected()
        self.alerts.poll()
        self.assertEqual([event.instrument_id for event in self.snapshot().events], [ID])

    def test_a_missing_quote_table_costs_only_the_trades_of_that_round(self):
        self.crossed_at_the_open((ID, OTHER))
        self.alerts.poll()
        views, self.market.views = self.market.views, Mock(side_effect=DomainError('operation_failed', 'views'))
        with self.assertRaises(DomainError):
            self.tick(99, seconds=5)
        self.market.views = views
        self.alerts.poll()
        self.assertEqual([event.instrument_id for event in self.snapshot().events], [ID, OTHER])
        self.assertEqual((self.alerts._arrived, self.alerts._pending), ({}, {}))

    def test_a_broken_scanner_stays_visible_and_holds_nobody_up(self):
        self.crossed_at_the_open((ID, OTHER, 'INDEX:IX0001'))
        scan = self.alerts.service.poll_scanner
        self.alerts.service.poll_scanner = Mock(side_effect=DomainError('operation_failed', 'scanner'))
        for events in (1, 2, 3):
            with self.assertRaises(DomainError):
                self.alerts.poll()
            self.alerts.poll_failed()  # as the engine loop does
            self.assertEqual((self.snapshot().warning, len(self.snapshot().events)), ('alert.scanner_gap', events))
        self.alerts.service.poll_scanner = scan
        self.alerts.poll()
        self.assertEqual(self.snapshot().warning, '')

    def test_a_broken_instrument_does_not_silence_the_scanner(self):
        self.crossed_at_the_open((ID,))
        self.market.store.read = Mock(side_effect=OSError('damaged'))
        self.alerts.service.poll_scanner = Mock(return_value=())
        with self.assertRaises(OSError):
            self.alerts.poll()
        self.alerts.service.poll_scanner.assert_called_once_with()

    def test_the_quote_table_is_built_once_for_a_whole_round(self):
        """Building it reads the bars of every row; it was built for every single tick."""
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.market.views = Mock(side_effect=self.market.views)
        for second in range(5):
            stamp = BASE + timedelta(seconds=second)
            self.market.on_tick(Tick(ID, D(99), 1, stamp, stamp, stamp.date()), ())
        self.alerts.poll()
        self.assertEqual(self.market.views.call_count, 1)
        self.market.freshness = 'STOPPED'
        self.tick(101, seconds=6)
        self.assertEqual((), self.snapshot().events, 'the next round sees the new facts')

    def test_a_round_that_failed_leaves_no_old_quote_table_behind(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        read, self.market.store.read = self.market.store.read, Mock(side_effect=OSError('damaged'))
        with patch('quantlab.trading.runtime.market_alerts.monotonic', return_value=1000.0), self.assertRaises(OSError):
            self.tick(99)
        self.market.store.read, self.market.freshness = read, 'STOPPED'
        with patch('quantlab.trading.runtime.market_alerts.monotonic', return_value=1010.0):
            self.tick(99, seconds=1)
            self.tick(101, seconds=2)
        self.assertEqual((), self.snapshot().events)

    def test_an_instrument_that_left_the_screen_is_skipped(self):
        stamp = BASE + timedelta(seconds=1)
        self.market.on_tick(Tick('TWSE:9999', D(5), 1, stamp, stamp, stamp.date()), ())
        self.market.on_bars('TWSE:9999', (candle(),), stamp, stamp.date())
        self.assertEqual((), self.alerts.poll())

    def test_a_scan_failure_warning_clears_with_the_next_good_round_and_keeps_an_older_warning(self):
        self.alerts.service.warning = 'alert.rules_corrupt'
        self.alerts.poll_failed()
        self.alerts.poll_failed()
        self.assertEqual('alert.scanner_gap', self.snapshot().warning)
        self.alerts.poll()
        self.assertEqual('alert.rules_corrupt', self.snapshot().warning)

    def test_reconnect_does_not_compare_new_ticks_against_previous_session_price(self):
        self.add(AlertRule('r', AlertKind.PRICE_CROSS, instrument_id=ID))
        self.tick(99)
        self.connection.on_disconnected()
        self.connection.on_connected(FakeSession(self.trace))
        self.tick(101, seconds=10)
        self.assertEqual((), self.snapshot().events)
        self.tick(99, seconds=11)
        self.tick(101, seconds=12)
        self.assertEqual(1, len(self.snapshot().events))


if __name__ == '__main__':
    unittest.main()
