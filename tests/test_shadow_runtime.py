"""M12-A composition: the subscription that gives way, the feed nothing else hears, the thread, and no path to an order."""

import ast
from collections import deque
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
import logging
from pathlib import Path
from random import Random
import sqlite3
import tempfile
import threading
from time import perf_counter
from types import FunctionType, MethodType, ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from test_market_session import FakeApi, FakeSecrets
from test_shadow_events import NORMAL_DAY, SETTLEMENT_DAY, batch_ds18, ds18_day, short
from test_shadow_record import ticks_of
from quantlab.trading.adapters.shioaji.market_session import MarketSession
from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION
from quantlab.trading.adapters.shioaji.symbol_directory import SymbolDirectory
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application import market_terminal_service
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.contracts import MarketSeriesQuery
from quantlab.trading.application.market_settings import MarketDataSettings
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.application.shadow_contracts import ShadowComparison, ShadowMinuteDifference, ShadowQuery, ShadowView
from quantlab.trading.domain import shadow_events as rules
from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import FIXED_INDICES, WatchInstrument, WatchKind, watch_future
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.ports.tick_stream import TickLoss
from quantlab.trading.runtime.market_terminal import SessionBridge
from quantlab.trading.runtime.protocol import Response
from quantlab.trading.runtime.shadow import attach_shadow

ROOT = Path(__file__).resolve().parents[1]
FUTURE = watch_future('TMFR1')
STOCKS = tuple(WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, code) for code in ('2330', '2317', '2454', '2881'))


class Session:
    def __init__(self):
        self.connected = False
        self.subscribed, self.unsubscribed, self.pending, self.refuse = {}, [], [], ''
        self.stale = False  # the reference read at subscribe time serves an earlier trade date
        self.details: dict[str, dict] = {}
        self.losses: list[TickLoss] = []

    def subscribe(self, item):
        if self.refuse and item.instrument_id == FUTURE.instrument_id:
            raise DomainError(self.refuse)
        if item.instrument_id not in self.subscribed:
            self.details.setdefault(item.instrument_id, {})['reference_price'] = Decimal('20000')
        self.subscribed[item.instrument_id] = item

    def unsubscribe(self, key):
        self.unsubscribed.append(key)
        self.subscribed.pop(key, None)

    def hand_over(self, key):
        return tuple(tick for tick in self.pending if tick.instrument_id == key), None

    def forget(self, key):
        self.subscribed.pop(key, None)

    def renew(self, item):
        self.subscribe(item)

    def drain_ticks(self, limit):
        ticks, self.pending = tuple(self.pending[:limit]), self.pending[limit:]
        for tick in ticks:
            if tick.instrument_id in self.subscribed:
                self.details.setdefault(tick.instrument_id, {})['total_volume'] = tick.source_at.minute * 100 + tick.source_at.second
        return ticks

    def drain_tick_losses(self):
        losses, self.losses = tuple(self.losses), []
        return losses

    def usage(self):
        return HistoryUsage(0, 100)

    def quote_details(self, instrument_id):
        """As the broker session: read when subscribed, moved by each trade and kept after the unsubscribe."""
        return {} if self.stale else dict(self.details.get(instrument_id, {}))

    def subscribe_bidask(self, item):
        pass

    def unsubscribe_bidask(self, key):
        pass

    def bidask(self, instrument_id):
        return None

    def history(self, item, start, end):
        return ()


class Terminal(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.store = KlineStore(self.root / 'klines.sqlite3')
        self.session = Session()
        self.clock = rules.session_open(NORMAL_DAY) - timedelta(minutes=15)
        self.history = HistorySync(self.store, self.session, now=lambda: self.clock, autostart=False)
        self.closers = []

    def tearDown(self):
        for close in self.closers:
            close()
        self.history.close()
        self.store.close()
        self.folder.cleanup()

    def service(self, *, limit=20, watchlist=(), selected='INDEX:IX0001'):
        return MarketTerminalService(
            self.store,
            self.history,
            self.session,
            lambda: (*FIXED_INDICES, FUTURE, *STOCKS),
            now=lambda: self.clock,
            watchlist=watchlist,
            selected=selected,
            settings=LiveMarketSettings(subscription_limit=limit),
        )

    def connect(self, service):
        self.session.connected = True
        service.connected()


class SubscriptionTests(Terminal):
    def test_it_is_subscribed_last_and_stays_through_selections_and_the_watchlist(self):
        service = self.service(watchlist=(STOCKS[0].instrument_id,))
        service.observe(FUTURE)
        self.assertEqual(service.observed_code, 'market_data_not_connected')
        self.connect(service)
        self.assertEqual(list(self.session.subscribed)[-1], FUTURE.instrument_id)
        self.assertEqual(service.observed_code, '')
        service.select(FUTURE.instrument_id)
        service.select(STOCKS[1].instrument_id)  # leaving it must not unsubscribe what the shadow uses
        service.set_watchlist((STOCKS[0].instrument_id, FUTURE.instrument_id))
        service.set_watchlist((STOCKS[0].instrument_id,))  # nor removing it from the watched
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertNotIn(FUTURE.instrument_id, self.session.unsubscribed)

    def test_the_user_viewing_it_first_keeps_it_when_leaving(self):
        service = self.service()
        self.connect(service)
        service.select(FUTURE.instrument_id)
        service.observe(FUTURE)
        service.select(STOCKS[0].instrument_id)
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)

    def test_a_reference_of_an_earlier_trade_date_is_read_again_for_the_one_who_views_it(self):
        service = self.service()
        seen = []
        service.on_observed_tick = lambda tick, bars: seen.append(bars[-1])
        service.observe(FUTURE)
        self.connect(service)
        row = ds18_day('normal')[1][2]
        first, second, *_ = (tick for tick, _ in ticks_of(row))
        self.clock, self.session.pending = first.received_at, [first]
        service.poll()
        self.session.stale = True
        service.select(FUTURE.instrument_id)
        self.assertEqual(self.session.unsubscribed, [FUTURE.instrument_id])  # as the broker reads it only when subscribing
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        self.clock, self.session.pending = second.received_at, [second]
        service.poll()
        self.assertTrue(seen[-1].incomplete)  # the break may have lost trades of the record's minute

    def test_no_free_slot_is_unobserved_and_the_watched_come_first(self):
        indices = len(FIXED_INDICES)
        service = self.service(limit=indices + 1, watchlist=(STOCKS[0].instrument_id,), selected=STOCKS[0].instrument_id)
        service.observe(FUTURE)
        self.connect(service)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)

    def test_the_shadow_slot_is_given_up_to_the_user_and_taken_back(self):
        indices = len(FIXED_INDICES)
        service = self.service(limit=indices + 1)
        service.observe(FUTURE)
        self.connect(service)
        self.assertEqual(service.observed_code, '')
        service.set_watchlist((STOCKS[0].instrument_id,))
        self.assertIn(STOCKS[0].instrument_id, self.session.subscribed)
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')
        service.set_watchlist(())
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertEqual(service.observed_code, '')

    def test_the_five_levels_of_the_selected_stock_take_the_shadow_slot(self):
        service = self.service(limit=len(FIXED_INDICES) + 2)
        service.observe(FUTURE)
        self.connect(service)
        service.select(STOCKS[0].instrument_id)
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')
        self.assertFalse(service.order_book(STOCKS[0].instrument_id).bidask_limited)
        self.assertEqual(service._bidask_id, STOCKS[0].instrument_id)

    def test_a_new_connection_receives_it_whatever_happened_while_the_old_one_ended(self):
        """S2: between the end of a connection and the next one another thread subscribed it with the old session."""

        def selected(service):
            service.select(STOCKS[0].instrument_id)

        def renewed(service):
            self.clock = datetime.combine(NORMAL_DAY + timedelta(days=1), time(8, 10), TAIPEI)
            service.poll()

        for meanwhile in (selected, renewed):
            with self.subTest(meanwhile.__name__):
                service = self.service()
                service.observe(FUTURE)
                self.connect(service)
                service.disconnected()
                meanwhile(service)
                self.session.subscribed.clear()  # a session of its own
                service.connected()
                self.assertIn(FUTURE.instrument_id, self.session.subscribed)
                self.assertEqual(service.observed_code, '')

    def test_while_a_connection_is_being_built_the_record_does_not_go_ahead_of_the_user(self):
        """The new session is connected before the service hears of it; with every slot taken the last watched one lost its quotes."""
        watched = tuple(item.instrument_id for item in STOCKS[:2])
        wanted = {*(item.instrument_id for item in FIXED_INDICES), *watched}
        service = self.service(limit=len(wanted), watchlist=watched, selected=watched[0])
        accept = self.session.subscribe

        def limited(item):
            if item.instrument_id not in self.session.subscribed and len(self.session.subscribed) >= len(wanted):
                raise DomainError('subscription_limit_reached')
            accept(item)

        self.session.subscribe = limited
        service.observe(FUTURE)
        self.connect(service)
        service.disconnected()
        self.session.subscribed.clear()  # a session of its own, connected while the accounts are still being read
        self.clock += timedelta(minutes=2)
        service.poll()
        self.assertEqual(self.session.subscribed, {})
        service.connected()
        self.assertEqual(set(self.session.subscribed), wanted)
        self.assertEqual(set(service.subscriptions), wanted)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')

    def test_a_refused_subscription_is_tried_again_while_the_program_runs(self):
        service = self.service()
        self.session.refuse = 'market_data_subscription_failed'
        service.observe(FUTURE)
        with self.assertLogs(market_terminal_service.logger, 'WARNING') as logged:
            self.connect(service)
            for _ in range(20):
                self.clock += timedelta(seconds=10)
                service.poll()
        self.assertEqual(len(logged.output), 1)  # said once
        self.session.refuse = ''
        self.clock += timedelta(seconds=40)
        service.poll()
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)  # once a minute, not at every round
        self.clock += timedelta(seconds=11)
        service.poll()
        self.assertEqual((FUTURE.instrument_id in self.session.subscribed, service.observed_code), (True, ''))

    def test_a_clock_set_back_by_a_day_does_not_put_the_next_attempt_off_by_a_day(self):
        service = self.service()
        self.session.refuse = 'market_data_subscription_failed'
        service.observe(FUTURE)
        with self.assertLogs(market_terminal_service.logger, 'WARNING'):
            self.connect(service)
            service.poll()
        self.session.refuse = ''
        self.clock -= timedelta(days=1)
        service.poll()
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)

    def test_a_loss_of_the_record_is_none_of_the_user_even_when_the_round_fails(self):
        service = self.service()
        service.observe(FUTURE)
        self.connect(service)
        self.session.losses = [TickLoss(FUTURE.instrument_id, self.clock, self.clock, 1)]
        with patch.object(self.session, 'drain_ticks', side_effect=DomainError('market_data_not_connected')), self.assertRaises(DomainError):
            service.poll()
        self.assertEqual(service._lost, {})

    def test_a_refused_subscription_names_its_reason(self):
        service = self.service()
        self.session.refuse = 'market_data_subscription_failed'
        service.observe(FUTURE)
        with self.assertLogs(level='WARNING'):
            self.connect(service)
        self.assertEqual(service.observed_code, 'market_data_subscription_failed')

    def test_nothing_else_hears_of_it_unless_the_user_asks_for_it(self):
        service = self.service()
        others, shadow = [], []
        service.on_tick = lambda tick, bars: others.append(tick.instrument_id)
        service.on_bars = lambda key, bars, now, day: others.append(key)
        service.on_observed_tick = lambda tick, bars: shadow.append(bars)
        service.observe(FUTURE)
        self.connect(service)
        _, bars = ds18_day('normal')
        for row in bars[:4]:
            for tick, _ in ticks_of(row):
                self.clock = tick.received_at
                self.session.pending = [tick]
                service.poll()
        self.assertEqual(others, [])
        self.assertEqual(len(shadow), 16)
        self.assertLessEqual(len(shadow[-1]), 3)  # the last finished minutes and the forming one, not the month kept
        service.select(FUTURE.instrument_id)
        self.clock += timedelta(minutes=1)
        service.poll()
        for tick, _ in ticks_of(bars[5]):
            self.clock = tick.received_at
            self.session.pending = [tick]
            service.poll()
        self.assertEqual(set(others), {FUTURE.instrument_id})

    def test_it_is_not_in_the_watched_stocks_after_close_reads(self):
        service = self.service()
        service.observe(FUTURE)
        self.connect(service)
        asked = []
        self.history.after_close = lambda instruments, *rest, **named: asked.extend(item.instrument_id for item in instruments)
        self.clock = datetime.combine(NORMAL_DAY, time(15, 0), TAIPEI)
        service.poll()
        self.assertNotIn(FUTURE.instrument_id, asked)


def _minutes(days: int, per_day: int = 4):
    """The first minutes of as many trading days, from ``NORMAL_DAY`` on."""
    _, bars = ds18_day('normal')
    result, day = [], NORMAL_DAY
    while len(result) < days * per_day:
        if day.weekday() < 5:
            shift = day - NORMAL_DAY
            result.extend(replace(bar, start=bar.start + shift, end=bar.end + shift, trade_date=day) for bar in bars[:per_day])
        day += timedelta(days=1)
    return result


class Heard:
    """One run of the terminal with everything it hands to the rest of the program written down."""

    def __init__(self, test: 'Terminal', observing: bool, **named):
        self.folder = tempfile.TemporaryDirectory()
        test.addCleanup(self.folder.cleanup)
        self.store = KlineStore(Path(self.folder.name) / 'klines.sqlite3')
        test.addCleanup(self.store.close)
        self.session = Session()
        self.clock = rules.session_open(NORMAL_DAY) - timedelta(minutes=15)
        self.history = HistorySync(self.store, self.session, now=lambda: self.clock, autostart=False)
        test.addCleanup(self.history.close)
        self.service = MarketTerminalService(
            self.store,
            self.history,
            self.session,
            lambda: (*FIXED_INDICES, FUTURE, *STOCKS),
            now=lambda: self.clock,
            settings=LiveMarketSettings(**named),
        )
        self.ticks, self.bars, self.shadow = [], [], []
        self.service.on_tick = lambda tick, bars: self.ticks.append((tick, bars))
        self.service.on_bars = lambda key, bars, now, day: self.bars.append((key, bars, now, day))
        self.service.on_observed_tick = lambda tick, bars: self.shadow.append(bars)
        if observing:
            self.service.observe(FUTURE)
        self.session.connected = True
        self.service.connected()

    def trade(self, *minutes):
        """The broker sends the trades of what is subscribed; a minute is closed by the clock afterwards."""
        for row in minutes:
            for tick, _ in ticks_of(row):
                self.clock = tick.received_at
                if tick.instrument_id in self.session.subscribed:
                    self.session.pending.append(tick)
                self.service.poll()
            self.clock = row.end + timedelta(seconds=1)  # before the first trade of the next minute
            self.service.poll()

    def part(self, row, first: bool):
        """One half of the trades of a minute, without closing it."""
        for tick, _ in tuple(ticks_of(row))[:2] if first else tuple(ticks_of(row))[2:]:
            self.clock = tick.received_at
            if tick.instrument_id in self.session.subscribed:
                self.session.pending.append(tick)
            self.service.poll()

    def seen(self):
        """What the alerts, the automatic trading and the screen can read."""
        service = self.service
        start = rules.session_open(NORMAL_DAY) - timedelta(days=1)
        page = service.series(MarketSeriesQuery(FUTURE.instrument_id, '1m'))
        return {
            'ticks': list(self.ticks),
            'bars': list(self.bars),
            'stored': self.store.read(FUTURE.instrument_id, start, self.clock + timedelta(days=1)),
            'last_bar': self.store.last_bar(FUTURE.instrument_id),
            'chart': page.bars,
            'book': service.order_book(FUTURE.instrument_id),
            'temporary': service.temporary_id,
            'slots': service.status().subscription_count,
            'views': service.views(),
        }


class SameAsWithoutTheShadowTests(Terminal):
    """B1-B3: the run with the shadow record hands the rest of the program what the run without it hands it."""

    def same(self, script, **named):
        with_shadow, without = Heard(self, True, **named), Heard(self, False, **named)
        script(with_shadow)
        script(without)
        expected, actual = without.seen(), with_shadow.seen()
        for name, value in expected.items():
            self.assertEqual(actual[name], value, name)
        return with_shadow

    def test_alone_it_reaches_neither_the_bar_store_nor_the_charts(self):
        minutes = _minutes(4)
        run = self.same(lambda heard: heard.trade(*minutes))
        self.assertIsNone(run.store.last_bar(FUTURE.instrument_id))  # nothing of it on disk: the models see no new minute
        self.assertEqual((run.ticks, run.bars, run.service._live.get(FUTURE.instrument_id, ())), ([], [], ()))
        self.assertEqual(len(run.shadow), 64)  # while the record heard every trade

    def test_viewing_it_after_days_of_shadow_shows_what_it_would_have_shown(self):
        minutes = _minutes(5)

        def script(heard):
            heard.trade(*minutes[:16])
            heard.part(minutes[16], True)
            heard.service.select(FUTURE.instrument_id)  # in the middle of a minute
            heard.part(minutes[16], False)
            heard.trade(*minutes[17:])

        run = self.same(script)
        self.assertEqual(run.service.temporary_id, FUTURE.instrument_id)
        self.assertLess(max(len(bars) for _, bars in run.ticks), 6)  # not the days the shadow had already seen

    def test_watching_leaving_and_watching_again(self):
        minutes = _minutes(2, 12)

        def script(heard):
            heard.trade(*minutes[:3])
            heard.service.set_watchlist((FUTURE.instrument_id,))
            heard.trade(*minutes[3:6])
            heard.service.set_watchlist(())
            heard.trade(*minutes[6:9])
            heard.service.select(FUTURE.instrument_id)
            heard.trade(*minutes[9:12])
            heard.service.select(STOCKS[0].instrument_id)
            heard.trade(*minutes[12:15])
            heard.service.select(FUTURE.instrument_id)
            heard.trade(*minutes[15:])

        self.same(script)

    def test_the_quote_table_of_a_watched_one_no_longer_subscribed_does_not_move(self):
        minutes = _minutes(1, 6)

        def script(heard):
            heard.service.select(STOCKS[0].instrument_id)  # with its five levels every slot is taken
            heard.service.set_watchlist((FUTURE.instrument_id,))  # so the watched future is not subscribed yet
            heard.service.select(FUTURE.instrument_id)  # and is now held as the passing one as well
            heard.trade(*minutes[:3])
            heard.service.select(FIXED_INDICES[0].instrument_id)  # which lets go of it although it is watched, and leaves room
            heard.trade(*minutes[3:])

        run = self.same(script, subscription_limit=len(FIXED_INDICES) + 2)
        self.assertNotIn(FUTURE.instrument_id, run.service.subscriptions)
        self.assertIn(FUTURE.instrument_id, run.service.watchlist)
        self.assertGreater(len(run.shadow), 12)  # while the record goes on receiving it

    def test_a_trade_still_waiting_when_it_is_viewed_is_not_shown(self):
        minutes = _minutes(1, 6)

        def script(heard):
            heard.trade(*minutes[:3])
            tick = next(ticks_of(minutes[3]))[0]
            heard.clock = tick.received_at
            if tick.instrument_id in heard.session.subscribed:  # the broker has sent it, the market thread has not taken it
                heard.session.pending.append(tick)
            heard.clock += timedelta(seconds=1)
            heard.service.select(FUTURE.instrument_id)
            heard.service.poll()
            heard.trade(*minutes[4:])

        self.same(script)

    def test_the_record_keeps_building_its_minutes_while_the_user_comes_and_goes(self):
        minutes = _minutes(1, 6)

        def script(heard):
            heard.trade(*minutes[:2])
            heard.service.select(FUTURE.instrument_id)
            heard.trade(*minutes[2:4])
            heard.service.select(STOCKS[0].instrument_id)
            heard.trade(*minutes[4:])

        run = self.same(script)
        forming = [bars[-1] for bars in run.shadow]
        self.assertEqual(len(forming), 24)
        self.assertEqual({bar.incomplete for bar in forming[4:]}, {False})  # only the first minute after connecting is in doubt
        self.assertEqual([bar.start for bar in run.shadow[-1][:-1]], [minutes[3].start, minutes[4].start])


class ObservedMinutesTests(Terminal):
    """A minute the record's own feed cannot call complete is said to be so, and is not handed on as finished."""

    def run_with(self, disturb):
        heard = Heard(self, True)
        minutes = _minutes(1, 6)
        heard.trade(minutes[0])
        disturb(heard, minutes[1])
        heard.trade(*minutes[2:])
        return heard, minutes

    def doubtful(self, heard, minutes):
        """Which of the minutes were ever handed to the record as forming and incomplete."""
        return sorted({minutes.index(row) for handed in heard.shadow for row in minutes if handed[-1].start == row.start and handed[-1].incomplete})

    def finished(self, heard):
        return {bar.start for handed in heard.shadow for bar in handed[:-1]}

    def test_the_minute_the_delivery_began_in(self):
        heard = Heard(self, True)
        minutes = _minutes(1, 4)
        heard.service.disconnected()
        heard.clock = minutes[0].start + timedelta(seconds=1)
        heard.service.connected()
        heard.trade(*minutes)
        self.assertEqual(self.doubtful(heard, minutes), [0])
        self.assertNotIn(minutes[0].start, self.finished(heard))

    def test_a_minute_with_a_lost_trade(self):
        def disturb(heard, row):
            heard.part(row, True)
            heard.session.losses.append(TickLoss(FUTURE.instrument_id, row.start, row.start + timedelta(seconds=5), 1))
            heard.part(row, False)
            heard.trade()

        heard, minutes = self.run_with(disturb)
        self.assertEqual(self.doubtful(heard, minutes), [1])
        self.assertNotIn(minutes[1].start, self.finished(heard))
        self.assertIn(minutes[2].start, self.finished(heard))

    def test_the_minutes_around_a_round_that_failed(self):
        def disturb(heard, row):
            heard.part(row, True)
            heard.service.poll_failed('market_poll_failed')
            heard.part(row, False)

        heard, minutes = self.run_with(disturb)
        self.assertEqual(self.doubtful(heard, minutes), [1])
        self.assertNotIn(minutes[1].start, self.finished(heard))

    def test_the_first_minute_after_a_round_that_failed_between_two(self):
        def disturb(heard, row):
            heard.service.poll_failed('market_poll_failed')  # it may have drained trades of the next minute
            heard.trade(row)

        heard, minutes = self.run_with(disturb)
        self.assertEqual(self.doubtful(heard, minutes), [1])


class RuntimeTests(Terminal):
    def bundle(self, service):
        connection = SimpleNamespace(on_disconnected=lambda: None)
        return SimpleNamespace(
            market_terminal=service,
            market_connection=connection,
            market_history=self.history,
            research_strategies=SimpleNamespace(settlement_days=lambda: frozenset(), is_trading_day=None),
            kline_store=self.store,
            launch=SimpleNamespace(root=self.root),
            shadow=None,
        )

    def test_the_market_feed_reaches_the_record(self):
        service = self.service()
        bundle = self.bundle(service)
        shadow = attach_shadow(bundle, autostart=False)
        self.closers.append(shadow.close)
        self.assertIs(bundle.shadow, shadow)
        self.connect(service)
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        _, bars = ds18_day('normal')
        self.clock = bars[0].start
        for row in bars[:3]:
            for tick, _ in ticks_of(row):
                self.clock = tick.received_at
                self.session.pending = [tick]
                service.poll()
                while not shadow.recorder.queue.empty():
                    shadow.turn()
        path = self.root / 'market' / 'shadow_record.sqlite3'
        self.assertTrue(path.exists())
        self.assertEqual(sorted(shadow.recorder.store.minutes(NORMAL_DAY)), [0, 1])
        self.clock = bars[2].end + timedelta(seconds=1)  # a trade of it may still be on its way
        service.poll()
        shadow.turn()
        self.assertEqual(sorted(shadow.recorder.store.minutes(NORMAL_DAY)), [0, 1])
        self.clock = bars[2].end + timedelta(seconds=2)  # no further trade: the round itself closes the minute
        service.poll()
        shadow.turn()
        self.assertEqual(sorted(shadow.recorder.store.minutes(NORMAL_DAY)), [0, 1, 2])
        late = next(ticks_of(bars[2]))[0]
        self.session.pending = [replace(late, received_at=self.clock)]
        service.poll()
        shadow.turn()
        self.assertIn(('*', 'shadow_minute_incomplete'), shadow.recorder.store.notes(NORMAL_DAY))
        bundle.market_connection.on_disconnected()
        shadow.turn()
        self.assertEqual(shadow.view(ShadowQuery('DS18')).code, 'market_data_not_connected')

    def test_reading_a_year_before_the_open_never_waits_for_the_bar_store_nor_keeps_it(self):
        """Between 08:00 and 08:45 the record reads its history; the daily strategies ask the store for its state meanwhile."""
        self.store.upsert(tuple(replace(bar, final=True) for bar in _minutes(3)))
        service = self.service()
        shadow = attach_shadow(self.bundle(service), autostart=False)
        self.closers.append(shadow.close)
        service.poll()
        held, release, read = threading.Event(), threading.Event(), []

        def hold():
            with self.store._lock:
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold, daemon=True)
        reader = threading.Thread(target=lambda: read.append(shadow.recorder.history_sessions(self.clock.date())), daemon=True)
        holder.start()
        self.assertTrue(held.wait(5))
        reader.start()
        reader.join(5)
        self.assertEqual(len(read), 1)
        release.set()
        holder.join(5)

    def test_the_market_thread_hands_over_the_dates_and_the_states_as_values(self):
        service = self.service()
        bundle = self.bundle(service)
        holiday = NORMAL_DAY - timedelta(days=1)
        settles = [frozenset()]
        bundle.research_strategies = SimpleNamespace(settlement_days=lambda: settles[0], is_trading_day=lambda day: day.weekday() < 5 and day != holiday)
        shadow = attach_shadow(bundle, autostart=False)
        self.closers.append(shadow.close)
        recorder = shadow.recorder
        self.assertEqual(recorder.subscription(), 'market_data_not_connected')
        before = holiday - timedelta(days=1)
        while before.weekday() >= 5:
            before -= timedelta(days=1)
        self.assertEqual(recorder.previous_trading_day(NORMAL_DAY), before)
        self.assertEqual(recorder.previous_trading_day(date(2000, 1, 3)), date(1999, 12, 31))  # beyond the calendar: weekdays
        self.connect(service)
        settles[0] = frozenset({NORMAL_DAY})
        self.clock += timedelta(minutes=2)
        service.poll()
        self.assertEqual((recorder.subscription(), recorder.settlement_days()), ('', frozenset({NORMAL_DAY})))
        self.assertFalse(recorder.history_pending())

    def test_the_history_still_loading_is_handed_over(self):
        service = self.service()
        shadow = attach_shadow(self.bundle(service), autostart=False)
        self.closers.append(shadow.close)
        self.connect(service)
        for wanted, other in ((STOCKS[0], False), (FUTURE, True)):
            self.history.request(wanted, self.clock - timedelta(days=2), self.clock - timedelta(days=1))
            service.poll()
            self.assertEqual(shadow.recorder.history_pending(), other)
        self.history.watch_removed(FUTURE.instrument_id)
        service.poll()
        self.assertFalse(shadow.recorder.history_pending())

    def test_an_earlier_day_completed_without_a_later_minute_is_seen(self):
        shadow = attach_shadow(self.bundle(self.service()), autostart=False)
        self.closers.append(shadow.close)
        bars = tuple(replace(bar, final=True) for bar in ds18_day('normal')[1])
        self.store.upsert((*bars[:200], bars[-1]))
        day = NORMAL_DAY + timedelta(days=1)
        self.assertEqual(len(shadow.recorder.history_sessions(day).sessions[0].minutes), 201)
        self.store.upsert(bars[200:-1])
        self.assertEqual(len(shadow.recorder.history_sessions(day).sessions[0].minutes), 300)

    def test_the_calendar_follows_the_day(self):
        service = self.service()
        bundle = self.bundle(service)
        closed = NORMAL_DAY + timedelta(days=1)
        bundle.research_strategies.is_trading_day = lambda day: day.weekday() < 5 and day != closed
        shadow = attach_shadow(bundle, autostart=False)
        self.closers.append(shadow.close)
        self.connect(service)
        self.clock += timedelta(days=2)
        service.poll()
        self.assertEqual(shadow.recorder.previous_trading_day(NORMAL_DAY + timedelta(days=2)), NORMAL_DAY)
        self.assertEqual(shadow.recorder.previous_trading_day(NORMAL_DAY + timedelta(days=3)), NORMAL_DAY + timedelta(days=2))

    def test_the_day_before_is_downloaded_again_behind_everything_the_user_waits_for(self):
        service = self.service()
        shadow = attach_shadow(self.bundle(service), autostart=False)
        self.closers.append(shadow.close)
        shadow.recorder.ask_again(NORMAL_DAY)
        service.poll()
        self.assertEqual(self.history._queue, [])  # not connected: kept until it can be asked
        self.connect(service)
        self.history._queue.clear()
        self.history.request(STOCKS[0], self.clock - timedelta(days=1), self.clock, 2)
        service.poll()
        users, again = self.history._queue
        self.history._queue.clear()
        service.poll()
        self.assertEqual(self.history._queue, [])  # once
        self.assertEqual((again.instrument, again.force), (FUTURE, True))
        self.assertGreater(again.priority, users.priority)
        self.assertGreaterEqual(again.priority, market_terminal_service._BACKGROUND_PRIORITY)
        self.assertEqual((again.start, again.end), (rules.session_open(NORMAL_DAY), rules.session_end(NORMAL_DAY, False)))

    def test_a_fault_while_handing_over_stays_out_of_the_market_round(self):
        service = self.service()
        bundle = self.bundle(service)

        def broken():
            raise DomainError('settlement_days_unavailable')

        bundle.research_strategies.settlement_days = broken
        with self.assertLogs('quantlab.trading.runtime.shadow', 'ERROR'):
            shadow = attach_shadow(bundle, autostart=False)
        self.closers.append(shadow.close)
        self.connect(service)
        service.poll()  # nothing raises
        with self.assertRaises(DomainError):
            shadow.recorder.settlement_days()

    def test_the_thread_works_and_closes_within_two_seconds(self):
        service = self.service()
        bundle = self.bundle(service)
        shadow = attach_shadow(bundle)
        self.connect(service)
        tick, forming = next(ticks_of(ds18_day('normal')[1][0]))
        self.clock = tick.received_at
        shadow.recorder.offer_tick(tick, (forming,))
        deadline = perf_counter() + 5
        while not shadow.recorder.queue.empty() and perf_counter() < deadline:
            pass
        started = perf_counter()
        shadow.close()
        self.assertLess(perf_counter() - started, 2)
        self.assertFalse(shadow._thread.is_alive())

    def test_the_screen_gets_every_field_over_the_wire(self):
        row = ShadowComparison(
            NORMAL_DAY, 'PRICE', 1, leg='ds18_morn_L', exit_date=NORMAL_DAY, quantity=1, price_gap_points=Decimal('2'), price_gap_twd=Decimal('100')
        )
        view = ShadowView(
            'DS18',
            'RECORDING',
            comparisons=(row,),
            today=(row,),
            version='D-0043.abcd1234',
            differences=(ShadowMinuteDifference(3, (), (Decimal('1'),) * 4),),
            differences_date=NORMAL_DAY,
        )
        query = ShadowQuery('DS18', NORMAL_DAY, all_rows=True)
        response = loads(dumps(Response('request', shadow=view)))
        self.assertEqual(response.shadow, view)
        self.assertEqual(loads(dumps(query)), query)

    def test_attaching_writes_nothing(self):
        shadow = attach_shadow(self.bundle(self.service()), autostart=False)
        self.closers.append(shadow.close)
        view = shadow.view(ShadowQuery('ES10'))
        self.assertEqual((view.state, view.observed_days, view.shadow_net_pnl), ('OFFLINE', 0, None))
        self.assertFalse((self.root / 'market' / 'shadow_record.sqlite3').exists())


def _file(name: str) -> Path | None:
    base = ROOT.joinpath(*name.split('.'))
    for path in (base.with_suffix('.py'), base / '__init__.py'):
        if path.is_file():
            return path
    return None


def _imports(name: str):
    path = _file(name)
    package = name if path.name == '__init__.py' else name.rpartition('.')[0]
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):  # also the imports inside functions
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split('.')[: len(package.split('.')) - node.level + 1] if node.level else []
            base = '.'.join(parts + ([node.module] if node.module else []))
            yield base
            yield from (f'{base}.{alias.name}' for alias in node.names)


def import_graph(*starts: str) -> set[str]:
    seen, todo = set(starts), list(starts)
    while todo:
        name = todo.pop()
        parents = ['.'.join(name.split('.')[:count]) for count in range(1, len(name.split('.')))]
        for other in (*_imports(name), *parents):
            if other.split('.')[0] in ('quantlab', 'desktop_app') and other not in seen and _file(other):
                seen.add(other)
                todo.append(other)
    return seen


def reachable(root) -> list:
    """Every object the given one can get hold of: by attributes, closures, bound methods and containers.

    The bar store is where the walk stops: it holds bars and takes no order.
    """
    seen, todo = {}, [root]
    while todo:
        value = todo.pop()
        if id(value) in seen or isinstance(value, (type, ModuleType, str, bytes, int, float, Decimal, date, KlineStore, logging.Logger)):
            continue
        seen[id(value)] = value
        if isinstance(value, dict):
            todo += [*value.keys(), *value.values()]
        elif isinstance(value, (list, tuple, set, frozenset, deque)):
            todo += value
        elif isinstance(value, partial):
            todo += [value.func, *value.args, *value.keywords.values()]
        elif isinstance(value, MethodType):
            todo += [value.__self__, value.__func__]
        elif isinstance(value, FunctionType):
            todo += [cell.cell_contents for cell in value.__closure__ or ()]
            todo += [*(value.__defaults__ or ()), *(value.__kwdefaults__ or {}).values()]
        else:
            todo += getattr(value, '__dict__', {}).values()
            todo += [getattr(value, name) for cls in type(value).__mro__ for name in getattr(cls, '__slots__', ()) if hasattr(value, name)]
    return list(seen.values())


class Exchange:
    """The real broker session on a fake SDK: trades leave at the time of the exchange and arrive by the clock of this computer."""

    def __init__(
        self, test: unittest.TestCase, *, day=NORMAL_DAY, skew=0.0, observing=True, at=None, settlements=frozenset(), limit=20, service=MarketTerminalService
    ):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.skew = timedelta(seconds=skew)  # positive: the clock of this computer is fast
        self.at = self.began = at or rules.session_open(day) - timedelta(minutes=15)
        self.api, self.reference = FakeApi(), Decimal('20000')
        self.api.contracts.values['TMFR1'] = SimpleNamespace(code='TMFR1', security_type='FUT', exchange='TAIFEX', target_code='TMFL6')
        self.api.contracts.info = lambda base: SimpleNamespace(name=base.code, reference=self.reference)
        sdk = SimpleNamespace(__version__=SDK_VERSION, Shioaji=lambda **named: self.api, QuoteType=lambda value: value, QuoteVersion=lambda value: value)
        self.session = MarketSession(
            MarketDataSettings(enabled=True), FakeSecrets(), sdk, SimpleNamespace(now=self.now), SymbolDirectory(self.root / 'directory.json')
        )
        self.store = KlineStore(self.root / 'klines.sqlite3')
        test.addCleanup(self.store.close)
        self.history = HistorySync(self.store, self.session, now=self.now, autostart=False)
        test.addCleanup(self.history.close)
        self.session.connect()
        self.session.tick_stream.elapsed = lambda: (self.at - self.began).total_seconds()
        self.session.live_settings = LiveMarketSettings(subscription_limit=limit)
        bridge = SessionBridge(SimpleNamespace(session=self.session, settings=SimpleNamespace(environment=SimpleNamespace(value=''))))
        self.service = service(
            self.store,
            self.history,
            bridge,
            lambda: (*FIXED_INDICES, FUTURE, *STOCKS),
            now=self.now,
            clock_behind=bridge.clock_behind,
            settings=LiveMarketSettings(subscription_limit=limit),
        )
        self.heard = []  # what the alerts and the automatic trading hear, each trade with the row of the quote table then
        self.service.on_tick = lambda tick, bars: self.heard.append((tick, bars, self.quote()))
        self.service.on_bars = lambda key, bars, now, day: self.heard.append((key, bars, now, day))
        self.shadow = None
        if observing:
            bundle = SimpleNamespace(
                market_terminal=self.service,
                market_connection=SimpleNamespace(on_disconnected=lambda: None),
                market_history=self.history,
                research_strategies=SimpleNamespace(settlement_days=lambda: settlements, is_trading_day=None),
                kline_store=self.store,
                launch=SimpleNamespace(root=self.root),
                shadow=None,
            )
            self.shadow = attach_shadow(bundle, autostart=False)
            test.addCleanup(self.shadow.close)
        self.service.connected()

    def now(self):
        return self.at + self.skew

    def quote(self):
        return next((view for view in self.service.views() if view.instrument_id == FUTURE.instrument_id), None)

    def poll(self, at=None):
        self.at = max(self.at, at or self.at)
        self.service.poll()
        while self.shadow is not None and not self.shadow.recorder.queue.empty():
            self.shadow.turn()

    def send(self, price, source, latency=0.02):
        """A trade stamped by the exchange, handed to the callback when it arrives. Nothing is polled yet."""
        self.at = max(self.at, source + timedelta(seconds=latency))
        stamp = source.astimezone(TAIPEI).replace(tzinfo=None)
        self.api.callbacks['fop'](SimpleNamespace(code='TMFL6', datetime=stamp, close=price, volume=1))

    def trade_day(self, bars, random):
        """The trades of these minutes, each 10 to 30 ms on its way, the last of a minute some of them after its end."""
        for row in bars:
            path = (row.open, row.open, row.low, row.high, row.close) if row.close >= row.open else (row.open, row.open, row.high, row.low, row.close)
            for seconds, price in zip((0.005, 0.2, 20, 40, 59.985 + random.random() / 100), path):
                source = row.start + timedelta(seconds=seconds)
                if self.at < row.end - self.skew <= source + timedelta(seconds=0.01):
                    self.poll(row.end - self.skew)  # the round in which the clock of this computer ends the minute
                self.send(price, source, random.uniform(0.01, 0.03))
                self.poll()

    def verdict(self, bars, day=NORMAL_DAY):
        """The day after the download of its minutes."""
        start, end = rules.session_open(day), bars[-1].end
        self.store.upsert(tuple(replace(bar, final=True) for bar in bars))
        self.store.mark_coverage(FUTURE.instrument_id, start, end)
        self.at = end + timedelta(minutes=20)
        self.shadow.turn()
        return self.shadow.recorder.store.days('DS18', rules.strategy_version('DS18')).get(day)


class DelayTests(unittest.TestCase):
    """N1: a trade takes 10 to 30 ms, and the clock of this computer is never quite that of the exchange."""

    def test_a_whole_day_under_normal_delays_is_observed(self):
        _, bars = ds18_day('normal')
        for skew in (0.0, 0.5, -0.5, 1.5):
            with self.subTest(skew=skew):
                exchange = Exchange(self, skew=skew)
                exchange.trade_day(bars, Random(7))
                exchange.poll(bars[-1].end + timedelta(seconds=4))
                self.assertEqual(exchange.verdict(bars), ('OBSERVED', ''))
                recorder = exchange.shadow.recorder
                decisions = recorder.store.decisions('DS18', rules.strategy_version('DS18'))
                self.assertEqual([short(row.event) for row in decisions], batch_ds18(bars))
                for row in decisions:
                    # Decided by the first trade of the next minute, not two seconds later; what is seen is a trade after that.
                    ended = bars[row.decision_minute].end
                    self.assertGreater(row.source_at, ended)
                    self.assertLess(row.source_at - ended, timedelta(seconds=0.3))
                    self.assertEqual(row.delay_seconds, Decimal(str((row.received_at - ended).total_seconds())).quantize(Decimal('0.001')))
                    self.assertEqual(row.seen_price, bars[row.event.minute].open)

    def test_a_trade_later_than_the_margin_still_gives_up_the_day(self):
        _, bars = ds18_day('normal')
        exchange = Exchange(self)
        exchange.trade_day(bars[:3], Random(7))
        exchange.poll(bars[2].end + timedelta(seconds=2))
        self.assertNotIn('*', dict(exchange.shadow.recorder.store.notes(NORMAL_DAY)))
        exchange.send(Decimal('20001'), bars[2].end - timedelta(seconds=0.01), 2.1)
        exchange.poll()
        self.assertIn(('*', 'shadow_minute_incomplete'), exchange.shadow.recorder.store.notes(NORMAL_DAY))

    def test_a_trade_after_one_of_the_next_minute_still_gives_up_the_day(self):
        _, bars = ds18_day('normal')
        exchange = Exchange(self)
        exchange.trade_day(bars[:3], Random(7))
        exchange.send(Decimal('20001'), bars[2].end + timedelta(seconds=0.01))
        exchange.poll()
        exchange.send(Decimal('20001'), bars[2].end - timedelta(seconds=0.01), 0.05)
        exchange.poll()
        self.assertIn(('*', 'shadow_minute_incomplete'), exchange.shadow.recorder.store.notes(NORMAL_DAY))

    def test_the_closing_match_ends_the_last_minute_at_once(self):
        """It is stamped 13:45:00; the program may be closed before the margin is over."""
        for kind, day in (('normal', NORMAL_DAY), ('settlement', SETTLEMENT_DAY)):
            with self.subTest(kind):
                _, bars = ds18_day(kind)
                exchange = Exchange(self, day=day, settlements=frozenset({SETTLEMENT_DAY}))
                exchange.trade_day(bars[:2], Random(7))
                exchange.trade_day(bars[-3:], Random(7))
                exchange.send(bars[-1].close, bars[-1].end)
                exchange.poll()
                self.assertIn(len(bars) - 1, exchange.shadow.recorder.store.minutes(day))
                self.assertNotIn(len(bars), exchange.shadow.recorder.store.minutes(day))
                self.assertFalse(exchange.shadow.recorder.store.minutes(day)[len(bars) - 1][1])

    def test_the_margin_changes_nothing_of_what_the_user_watches(self):
        _, bars = ds18_day('normal')
        heard = []
        for margin in (timedelta(0), timedelta(seconds=2)):
            with patch.object(market_terminal_service, '_OBSERVED_MARGIN', margin):
                exchange, rows = Exchange(self), []
                exchange.service.on_bars = lambda key, bars, now, day, rows=rows: rows.append((key, bars, now, day))
                exchange.service.on_tick = lambda tick, bars, rows=rows: rows.append((tick, bars))
                exchange.service.select(FUTURE.instrument_id)
                exchange.trade_day(bars[:5], Random(7))
                exchange.poll(bars[4].end + timedelta(seconds=3))
                heard.append(rows)
        self.assertEqual(*heard)
        self.assertTrue(heard[0])


class TakenOverTests(unittest.TestCase):
    """N4 and N6: the user opens the instrument the record already receives, and gets what he would get without the record."""

    NEXT = NORMAL_DAY + timedelta(days=1)

    def both(self, script, **named):
        """The script with and without the record: the same heard; the one with it is returned."""
        runs = Exchange(self, **named), Exchange(self, observing=False, **named)
        for run in runs:
            script(run)
        self.assertEqual(runs[0].heard, runs[1].heard)
        self.assertEqual(runs[0].quote(), runs[1].quote())
        self.assertEqual(runs[0].service.order_book(FUTURE.instrument_id), runs[1].service.order_book(FUTURE.instrument_id))
        first, last = runs[0].began - timedelta(days=1), runs[0].at + timedelta(days=1)
        self.assertEqual(*(run.store.read(FUTURE.instrument_id, first, last) for run in runs))
        return runs[0]

    @staticmethod
    def trades(run, first, count, price=20000, latency=0.02):
        for index in range(count):
            run.send(Decimal(price + index), first + timedelta(seconds=index * 0.3 + 0.01), latency)
            run.poll()

    def unsubscribed(self, run):
        return [call for call in run.api.calls if call[:2] == ('unsubscribe', 'TMFR1')]

    def test_opened_between_the_sessions_it_has_the_reference_of_the_next_trading_day(self):
        open_ = rules.session_open(NORMAL_DAY)
        for skew in (0.0, 0.5, -0.5):
            for clicked in (time(13, 45, 1), time(13, 45, 30), time(14, 20), time(14, 59, 58)):
                with self.subTest(clicked=clicked, skew=skew):

                    def script(run, clicked=clicked):
                        self.trades(run, open_, 3)
                        self.trades(run, open_ + timedelta(minutes=299), 3)
                        run.poll(open_ + timedelta(minutes=299, seconds=59))
                        run.reference = Decimal('20010')
                        run.poll(datetime.combine(NORMAL_DAY, clicked, TAIPEI))
                        run.service.select(FUTURE.instrument_id)
                        self.trades(run, datetime.combine(NORMAL_DAY, time(15), TAIPEI), 3)

                    run = self.both(script, skew=skew)
                    self.assertEqual(run.quote().reference_price, Decimal('20010'))
                    self.assertEqual({row[2].reference_price for row in run.heard}, {Decimal('20010')})

    def test_opened_before_the_first_trade_of_a_later_day(self):
        for clicked in (time(8, 30), time(8, 41)):  # the computer slept through the night, and through the time to renew
            with self.subTest(clicked=clicked):

                def script(run, clicked=clicked):
                    self.trades(run, rules.session_open(NORMAL_DAY), 3)
                    run.reference = Decimal('20010')
                    run.poll(datetime.combine(self.NEXT, clicked, TAIPEI))
                    run.service.select(FUTURE.instrument_id)
                    self.trades(run, rules.session_open(self.NEXT), 3)

                self.assertEqual(self.both(script).quote().reference_price, Decimal('20010'))

    def test_left_and_opened_again_between_the_sessions(self):
        def script(run):
            run.service.select(FUTURE.instrument_id)
            self.trades(run, rules.session_open(NORMAL_DAY), 3)
            run.service.select(STOCKS[0].instrument_id)
            run.reference = Decimal('20010')
            run.poll(datetime.combine(NORMAL_DAY, time(14, 0), TAIPEI))
            run.service.select(FUTURE.instrument_id)
            self.trades(run, datetime.combine(NORMAL_DAY, time(15), TAIPEI), 3)

        self.assertEqual(self.both(script).quote().reference_price, Decimal('20010'))

    def test_opened_within_the_trading_day_the_record_goes_on_without_a_break(self):
        night, day = datetime.combine(NORMAL_DAY - timedelta(days=1), time(15), TAIPEI), rules.session_open(NORMAL_DAY)
        for began, clicked in ((day - timedelta(minutes=15), day + timedelta(hours=1)), (day - timedelta(minutes=15), day), (night, day + timedelta(hours=1))):
            with self.subTest(began=began, clicked=clicked):

                def script(run, clicked=clicked):
                    run.poll(clicked)
                    run.service.select(FUTURE.instrument_id)
                    self.trades(run, clicked + timedelta(minutes=1), 3)

                run = self.both(script, at=began)
                self.assertEqual(self.unsubscribed(run), [])
                self.assertFalse(run.service._observed_feed.minute.bar.incomplete)

    def test_a_reference_set_some_time_after_the_close_is_read_again(self):
        def script(run):
            run.reference = Decimal('20010')  # the broker sets it after the program was started and before the night session
            run.poll(datetime.combine(NORMAL_DAY, time(20), TAIPEI))
            run.service.select(FUTURE.instrument_id)
            self.trades(run, datetime.combine(NORMAL_DAY, time(20, 1), TAIPEI), 3)

        run = self.both(script, at=datetime.combine(NORMAL_DAY, time(13, 50), TAIPEI))
        self.assertEqual(run.quote().reference_price, Decimal('20010'))

    def test_after_a_night_the_delivery_is_renewed_before_the_open_and_a_look_in_the_day_breaks_nothing(self):
        for refused in (0, 1, 44):  # minutes for which the broker refuses it
            with self.subTest(refused=refused):

                def script(run, refused=refused):
                    self.trades(run, rules.session_open(NORMAL_DAY), 3)
                    self.trades(run, datetime.combine(NORMAL_DAY, time(15), TAIPEI), 3)
                    run.reference = Decimal('20010')
                    eight = datetime.combine(self.NEXT, time(8), TAIPEI)
                    asked = []

                    def subscribe(contract, **kwargs):
                        asked.append(run.at)
                        if run.at < eight + timedelta(minutes=refused):
                            raise RuntimeError('refused')

                    run.api.subscribe = subscribe
                    for seconds in range(0, 45 * 60, 20):
                        run.poll(eight + timedelta(seconds=seconds))
                        self.assertEqual(run.service.observed_code, '')  # never without it meanwhile
                    self.assertEqual(len(asked), refused + 1 if run.shadow is not None else 0)  # once a minute until it is done
                    self.trades(run, rules.session_open(self.NEXT), 3)
                    run.poll(rules.session_open(self.NEXT) + timedelta(seconds=30))
                    run.service.select(FUTURE.instrument_id)
                    self.trades(run, rules.session_open(self.NEXT) + timedelta(minutes=1), 3)

                run = self.both(script)
                self.assertEqual(self.unsubscribed(run), [])
                self.assertEqual(run.quote().reference_price, Decimal('20010'))
                self.assertNotIn('*', dict(run.shadow.recorder.store.notes(self.NEXT)))

    def test_a_renewal_that_never_succeeds_costs_nothing(self):
        run = Exchange(self)
        self.trades(run, rules.session_open(NORMAL_DAY), 3)

        def refuse(contract, **kwargs):
            raise RuntimeError('refused')

        run.api.subscribe = refuse
        for minute in range(0, 46):
            run.poll(datetime.combine(self.NEXT, time(8), TAIPEI) + timedelta(minutes=minute, seconds=0 if minute < 45 else -0.5))
        for minute in (0, 1, 2):
            self.trades(run, rules.session_open(self.NEXT) + timedelta(minutes=minute), 3)
        self.assertEqual(sorted(run.shadow.recorder.store.minutes(self.NEXT)), [0, 1])
        self.assertNotIn('*', dict(run.shadow.recorder.store.notes(self.NEXT)))

    def test_what_a_refused_renewal_may_have_lost_is_not_called_complete(self):
        """The clock is a second behind: the day has begun, and its first trade still waits when the renewal is refused."""

        def refuse(contract, **kwargs):
            raise RuntimeError('refused')

        run = Exchange(self, skew=-1)
        self.trades(run, rules.session_open(NORMAL_DAY), 3)
        run.api.subscribe = refuse
        open_ = rules.session_open(self.NEXT)
        run.send(Decimal(20000), open_ + timedelta(seconds=0.1))
        run.poll(open_ + timedelta(seconds=0.3))
        self.trades(run, open_ + timedelta(seconds=5), 3)
        run.poll(open_ + timedelta(seconds=10))
        self.assertIn(('*', 'shadow_minute_incomplete'), run.shadow.recorder.store.notes(self.NEXT))

    def test_what_was_given_up_is_not_received_any_more(self):
        run = Exchange(self)
        run.service.session.forget(FUTURE.instrument_id)
        run.send(Decimal(20000), rules.session_open(NORMAL_DAY))
        self.assertEqual(run.session.drain_ticks(9), ())
        self.assertNotIn(FUTURE.instrument_id, run.session.subscriptions)

    def test_a_slot_changes_hands_only_when_no_other_thread_is_subscribing(self):
        """Sector monitoring subscribes on a thread of its own and names the active ones from what it read before."""
        for change in (lambda run: run.session.forget(FUTURE.instrument_id), lambda run: run.session.renew(FUTURE)):
            run = Exchange(self)
            thread = threading.Thread(target=change, args=(run,), daemon=True)
            with run.session._subscription_lock:
                thread.start()
                thread.join(0.2)
                self.assertTrue(thread.is_alive())
                self.assertIn(FUTURE.instrument_id, run.session.subscriptions)
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_giving_up_without_a_session_is_no_fault(self):
        SessionBridge(SimpleNamespace(session=None)).forget(FUTURE.instrument_id)

    def test_a_slot_is_given_up_even_when_the_broker_refuses_to_end_it(self):
        def refuse(contract, **kwargs):
            raise RuntimeError('refused')

        def script(run):
            run.api.unsubscribe = refuse
            run.service.set_watchlist((STOCKS[0].instrument_id,))
            run.send(Decimal(20000), rules.session_open(NORMAL_DAY))  # still sent by the broker
            self.assertEqual(run.session.drain_ticks(9), ())
            run.poll()

        run = self.both(script, limit=len(FIXED_INDICES) + 1)
        self.assertIn(STOCKS[0].instrument_id, run.service.subscriptions)
        self.assertEqual(run.service.observed_code, 'subscription_limit_reached')

    def test_a_clock_too_far_behind_is_named(self):
        """Every trade is refused then, and nothing else would say why the day is empty."""
        run = Exchange(self, skew=-5)
        self.trades(run, rules.session_open(NORMAL_DAY) + timedelta(seconds=30), 3)
        run.poll()
        self.assertIn(('*', 'shadow_clock_behind'), run.shadow.recorder.store.notes(NORMAL_DAY))
        shown = run.shadow.view(ShadowQuery('DS18'))
        self.assertEqual((shown.state, shown.code), ('UNOBSERVED', 'shadow_clock_behind'))

    def test_a_clock_too_far_behind_at_night_is_not_of_the_day(self):
        run = Exchange(self, skew=-5)
        self.trades(run, datetime.combine(NORMAL_DAY, time(16), TAIPEI), 3)
        run.poll()
        self.assertEqual(run.shadow.recorder.store.notes(NORMAL_DAY), [])

    def test_what_the_user_left_in_the_day_he_opens_again_without_a_break(self):
        def script(run):
            run.at = rules.session_open(self.NEXT) - timedelta(minutes=2)
            run.service.select(FUTURE.instrument_id)  # subscribed afresh: the record has received it since the day before
            self.trades(run, rules.session_open(self.NEXT), 3)
            run.service.select(STOCKS[0].instrument_id)
            self.trades(run, rules.session_open(self.NEXT) + timedelta(seconds=10), 3)
            run.service.select(FUTURE.instrument_id)
            self.trades(run, rules.session_open(self.NEXT) + timedelta(minutes=1), 3)

        run = self.both(script)
        self.assertEqual(len(self.unsubscribed(run)), 1)
        self.assertFalse(run.service._observed_feed.complete[-1].incomplete)

    def test_a_reference_the_user_held_since_before_the_broker_set_it_is_read_again(self):
        def script(run):
            run.service.select(FUTURE.instrument_id)
            run.reference = Decimal('20010')
            open_ = rules.session_open(self.NEXT)
            self.trades(run, open_, 3)
            run.service.select(STOCKS[0].instrument_id)
            run.poll(open_ + timedelta(seconds=30))
            run.service.select(FUTURE.instrument_id)
            self.trades(run, open_ + timedelta(minutes=1), 3)

        run = self.both(script, at=datetime.combine(NORMAL_DAY, time(13, 50), TAIPEI))
        self.assertEqual(run.quote().reference_price, Decimal('20010'))

    def test_the_doubt_after_a_failed_round_waits_for_a_trade_of_the_user(self):
        """A trade only the record gets does not end it: the next minute of the user may still lack trades."""
        open_ = rules.session_open(NORMAL_DAY)

        def still_queued(run):
            run.send(Decimal(20000), open_ + timedelta(seconds=1))
            run.poll(open_ + timedelta(seconds=2)) if run.shadow is None else None
            run.at = open_ + timedelta(seconds=2)
            run.service.select(FUTURE.instrument_id)
            run.service.poll_failed('market_poll_failed')

        def left_and_opened_again(run):
            run.service.select(FUTURE.instrument_id)
            self.trades(run, open_, 2)
            run.service.poll_failed('market_poll_failed')
            run.service.select(STOCKS[0].instrument_id)
            self.trades(run, open_ + timedelta(seconds=10), 2)
            run.service.select(FUTURE.instrument_id)

        for begin in (still_queued, left_and_opened_again):
            with self.subTest(begin.__name__):

                def script(run, begin=begin):
                    begin(run)
                    for minute in (1, 2, 3):
                        self.trades(run, open_ + timedelta(minutes=minute), 3)

                run = self.both(script)
                stored = run.store.read(FUTURE.instrument_id, open_, open_ + timedelta(hours=1))
                self.assertEqual([bar.start for bar in stored], [open_ + timedelta(minutes=2)])

    def test_a_clock_set_after_the_first_trade_of_the_record(self):
        """S1: how far the clock is behind dates the subscription of the user, not the one the record made in the morning."""
        open_ = rules.session_open(NORMAL_DAY)
        for moved in (-1.5, -0.5, 0.5, 1.5):
            for clicked in (59.2, 59.8, 60.3):  # by the clock of this computer
                with self.subTest(moved=moved, clicked=clicked):

                    def script(run, moved=moved, clicked=clicked):
                        self.trades(run, open_, 3)
                        run.poll(open_ + timedelta(seconds=30))
                        run.skew = timedelta(seconds=moved)
                        for tenth in range(560, 640):  # ten trades a second over the end of the minute
                            source = open_ + timedelta(seconds=tenth / 10)
                            if run.service.selected != FUTURE.instrument_id and source + run.skew >= open_ + timedelta(seconds=clicked):
                                run.service.select(FUTURE.instrument_id)
                            run.send(Decimal(20000 + tenth % 7), source)
                            run.poll()
                        for minute in (2, 3):
                            self.trades(run, open_ + timedelta(minutes=minute), 3)

                    self.both(script)

    def test_a_clock_set_back_after_the_user_opened_it_hides_none_of_his_trades(self):
        open_ = rules.session_open(NORMAL_DAY)

        def script(run):
            self.trades(run, open_, 3)
            run.poll(open_ + timedelta(seconds=20))
            run.send(Decimal(20050), open_ + timedelta(seconds=20))  # received by the clock as it was, taken after it was set
            run.skew = timedelta(seconds=-1.5)
            run.service.select(FUTURE.instrument_id)
            self.trades(run, open_ + timedelta(seconds=21), 6)
            run.skew = timedelta(seconds=-1.9)
            self.trades(run, open_ + timedelta(seconds=23), 6)
            run.poll(open_ + timedelta(seconds=40))

        self.assertGreater(len(self.both(script).heard), 6)

    def test_a_trade_lost_before_the_user_opened_it_is_no_loss_of_his(self):
        """A clock 2.5 s behind refuses them. The record lacks them; the minute the user has whole is his."""
        open_ = rules.session_open(NORMAL_DAY)

        def script(run):
            self.trades(run, open_, 3)
            run.poll(open_ + timedelta(seconds=50))
            run.skew = timedelta(seconds=-20)
            run.send(Decimal(20050), open_ + timedelta(seconds=62))
            run.skew = timedelta(0)
            run.at = open_ + timedelta(seconds=59)
            run.service.select(FUTURE.instrument_id)
            for minute in (1, 2, 3):
                self.trades(run, open_ + timedelta(minutes=minute), 3)

        run = self.both(script)
        self.assertTrue(run.store.read(FUTURE.instrument_id, open_, open_ + timedelta(minutes=2)))
        self.assertIn('*', dict(run.shadow.recorder.store.notes(NORMAL_DAY)))

    def test_what_the_user_holds_is_never_renewed(self):
        def script(run):
            run.service.select(FUTURE.instrument_id)
            self.trades(run, rules.session_open(NORMAL_DAY), 3)
            run.poll(datetime.combine(self.NEXT, time(8, 10), TAIPEI))

        self.assertEqual(self.unsubscribed(self.both(script)), [])

    def test_a_trade_the_clock_still_holds_back_is_not_shown(self):
        open_ = rules.session_open(NORMAL_DAY)

        def script(run):
            self.trades(run, open_, 3)
            for index in range(4):  # arrived, but by the clock of this computer they are still to come
                run.send(Decimal(20100 + index), open_ + timedelta(seconds=30 + index * 0.05))
            run.service.select(FUTURE.instrument_id)
            for index in range(4):
                run.send(Decimal(20200 + index), open_ + timedelta(seconds=30.2 + index * 0.05))
            run.poll(open_ + timedelta(seconds=32))
            self.trades(run, open_ + timedelta(minutes=1), 3)

        run = self.both(script, skew=-0.5)
        self.assertEqual([row[0].price for row in run.heard if len(row) == 3][:4], [Decimal(20200 + index) for index in range(4)])
        self.assertEqual(run.service._observed_feed.complete[-1].volume, 11)  # while the record has every one


class DownloadedTests(Terminal):
    def test_only_the_history_download_counts_as_downloaded(self):
        bars = tuple(replace(bar, final=True) for bar in ds18_day('normal')[1][:4])
        start, end = rules.session_open(NORMAL_DAY), rules.session_end(NORMAL_DAY, False)
        self.store.upsert(bars[:3])  # from the download
        asked = self.store.history_downloaded
        revision = self.store.revision
        self.assertTrue(asked(FUTURE.instrument_id, start, end))
        self.store.upsert((bars[3],), source='LIVE_TICKS')
        self.assertFalse(asked(FUTURE.instrument_id, start, end))
        self.assertTrue(asked(FUTURE.instrument_id, start, bars[3].start))
        self.assertTrue(asked('TWSE:2330', start, end))
        self.store.upsert((bars[3],))  # the download replaces it
        self.assertTrue(asked(FUTURE.instrument_id, start, end))
        self.assertGreater(self.store.revision, revision)
        revision = self.store.revision
        asked(FUTURE.instrument_id, start, end)
        self.assertEqual(self.store.revision, revision)  # asking writes nothing
        with patch.object(self.store, '_checking', True), self.assertRaises(DomainError) as caught:
            asked(FUTURE.instrument_id, start, end)
        self.assertEqual(caught.exception.code, 'kline_store_checking')
        with closing(sqlite3.connect(self.store.path, isolation_level=None)) as other:
            other.execute('DROP TABLE bars_1m')
        with self.assertRaises(OSError):  # as the other reads of the store report a file they cannot read
            asked(FUTURE.instrument_id, start, end)


class NoWayBackTests(Terminal):
    """AC6, along the objects: from what the record holds there is no way to the rest of the program."""

    def test_nothing_the_record_holds_leads_to_the_program(self):
        service = MarketTerminalService(self.store, self.history, self.session, lambda: (*FIXED_INDICES, FUTURE))
        engine = object()
        connection = SimpleNamespace(on_disconnected=lambda: None, engine=engine)
        board = SimpleNamespace(settlement_days=lambda: frozenset(engine and ()), is_trading_day=None)
        bundle = SimpleNamespace(
            market_terminal=service,
            market_connection=connection,
            market_history=self.history,
            research_strategies=board,
            kline_store=self.store,
            launch=SimpleNamespace(root=self.root),
            shadow=None,
            engine=engine,
        )
        shadow = attach_shadow(bundle)
        self.closers.append(shadow.close)
        service.on_tick = lambda tick, bars: engine  # as automatic trading hears the market
        self.connect(service)
        tick, forming = next(ticks_of(ds18_day('normal')[1][0]))
        shadow.recorder.offer_tick(tick, (forming,))
        found = reachable(shadow)
        self.assertTrue(any(value is shadow.recorder.store for value in found))  # the walk really goes in
        forbidden = {'engine': engine, 'bundle': bundle, 'market': service, 'connection': connection, 'history': self.history}
        forbidden.update(session=self.session, board=board)
        self.assertEqual([name for name, value in forbidden.items() if any(other is value for other in found)], [])

    def test_the_walk_would_find_a_way_back(self):
        engine = object()
        holder = SimpleNamespace(call=lambda: engine)
        self.assertIn(engine, reachable(SimpleNamespace(deep=[{'one': partial(print, holder)}])))


class NoOrderPathTests(unittest.TestCase):
    """AC6, along the imports: nothing the shadow record loads can create, submit or cancel an order."""

    MODULES = (
        'quantlab.trading.domain.shadow_events',
        'quantlab.trading.application.shadow_contracts',
        'quantlab.trading.application.shadow_record',
        'quantlab.trading.adapters.storage.shadow_store',
        'quantlab.trading.runtime.shadow',
    )
    # Everything the record may load. A new name here has to be shown to order nothing before it is added.
    ALLOWED = {
        'quantlab',
        'quantlab.build_info',
        'quantlab.trading',
        'quantlab.trading.adapters',
        'quantlab.trading.adapters.storage',
        'quantlab.trading.application',
        'quantlab.trading.application.research_strategy_board',
        'quantlab.trading.application.research_strategy_contracts',
        'quantlab.trading.domain',
        'quantlab.trading.domain.intraday_models',
        'quantlab.trading.domain.live_bars',
        'quantlab.trading.domain.research_strategies',
        'quantlab.trading.domain.ticks',
        'quantlab.trading.domain.validation',
        'quantlab.trading.domain.watch',
        'quantlab.trading.runtime',
        *MODULES,
    }

    def test_the_import_graph_holds_only_modules_without_an_order_path(self):
        graph = import_graph(*self.MODULES)
        self.assertIn('quantlab.trading.domain.intraday_models', graph)  # the walk really follows the imports
        self.assertEqual(graph - self.ALLOWED, set())

    def test_the_walk_would_find_an_order_path(self):
        found = import_graph('quantlab.trading.runtime.automatic')
        self.assertIn('quantlab.trading.application.automatic', found)

    def test_only_read_only_parts_of_the_program_are_handed_to_it(self):
        tree = ast.parse((ROOT / 'quantlab/trading/runtime/shadow.py').read_text(encoding='utf-8'))
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and getattr(node.value, 'id', '') == 'bundle'}
        self.assertEqual(used, {'market_terminal', 'market_connection', 'market_history', 'research_strategies', 'kline_store', 'launch', 'shadow'})
        names = {
            node.attr for module in self.MODULES for node in ast.walk(ast.parse(_file(module).read_text(encoding='utf-8'))) if isinstance(node, ast.Attribute)
        }
        words = {part for name in names for part in name.lower().split('_')}
        self.assertEqual(words & {'submit', 'order', 'orders', 'cancel', 'gateway', 'engine', 'facade', 'broker'}, set())


if __name__ == '__main__':
    unittest.main()
