"""Offline integration of independent subscriptions, durable history and chart pages."""

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from desktop_app.features.trading import series_reader
from desktop_app.features.trading.series_reader import SERIES_TAIL_BARS, read_latest, read_series
from quantlab.trading.adapters.shioaji.market_session import WatchSessionResolver, watch_tick
from quantlab.trading.adapters.shioaji.tick_stream import ShioajiTickStream
from quantlab.trading.adapters.storage import kline_store
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import market_terminal_service
from quantlab.trading.application.contracts import MarketSeriesPage, MarketSeriesQuery
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import DAY_CHART_LOOKBACK_DAYS, MarketTerminalService
from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.live_bars import DataGap, LiveBar, MinuteState, aggregate_bars
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import FIXED_INDICES, WatchInstrument, WatchKind, watch_future
from quantlab.trading.ports.history import HistoryUsage, StoreUnavailable
from quantlab.trading.ports.tick_stream import TickLoss
from tests import series_read_simulator as simulator

NOW = datetime(2026, 10, 30, 2, tzinfo=timezone.utc)
TAIPEI = ZoneInfo('Asia/Taipei')
STOCK = WatchInstrument('TWSE:2330', WatchKind.STOCK, 'TSE', '2330', 'TSMC')
OTHER = WatchInstrument('TPEX:6104', WatchKind.STOCK, 'OTC', '6104', 'Other')


def bar(start=NOW, value='10', **values):
    price = Decimal(value)
    return replace(LiveBar(STOCK.instrument_id, start, start + timedelta(minutes=1), start.date(), 'DAY', price, price, price, price, 2, final=True), **values)


class Session:
    def __init__(self):
        self.connected = False
        self.subscribed, self.unsubscribed, self.pending, self.queries = [], [], [], []
        self.bidask_subscribed, self.bidask_unsubscribed, self.latest_bidask = [], [], None

    def subscribe(self, item):
        self.subscribed.append(item.instrument_id)

    def unsubscribe(self, key):
        self.unsubscribed.append(key)

    def drain_ticks(self, limit):
        ticks, self.pending = tuple(self.pending[:limit]), self.pending[limit:]
        return ticks

    def drain_tick_losses(self):
        return ()

    def usage(self):
        return HistoryUsage(0, 100)

    def quote_details(self, instrument_id):
        return {}

    def subscribe_bidask(self, item):
        self.bidask_subscribed.append(item.instrument_id)

    def unsubscribe_bidask(self, key):
        self.bidask_unsubscribed.append(key)

    def bidask(self, instrument_id):
        return self.latest_bidask

    def history(self, item, start, end):
        self.queries.append((item.instrument_id, start, end))
        return ()


class StreamSession(Session):
    """The real tick stream behind the port, fed by the test."""

    def __init__(self, clock, elapsed):
        super().__init__()
        self.stream = ShioajiTickStream(
            None, clock, (), WatchSessionResolver(), lambda: True, LiveMarketSettings(), None, watch_instruments=(STOCK,), tick_normalizer=watch_tick
        )
        self.stream.elapsed = elapsed

    def subscribe(self, item):
        super().subscribe(item)
        self.stream.set_active(set(self.subscribed))

    def drain_ticks(self, limit):
        return self.stream.drain_ticks(limit)

    def drain_tick_losses(self):
        return self.stream.drain_tick_losses()


class SlowClockMinuteTests(unittest.TestCase):
    """What a minute lacks because the clock refused it must never be called complete: strategies enter on complete minutes."""

    START = datetime(2026, 10, 30, 1, 0, tzinfo=timezone.utc)

    def minutes(self, behind, *, every=2.0, seconds=240, connect_at=-10.0):
        """The market runs in true time; the clock of the computer is `behind(second)` seconds late. A trade needs 30 ms."""
        with tempfile.TemporaryDirectory() as folder, closing(KlineStore(Path(folder) / 'klines.sqlite3')) as store:
            true, truth, bars = [connect_at], Counter(), {}
            now = lambda: self.START + timedelta(seconds=true[0] - behind(true[0]))
            session = StreamSession(SimpleNamespace(now=now), lambda: true[0])
            history = HistorySync(store, session, now=now, autostart=False)
            service = MarketTerminalService(
                store, history, session, lambda: (*FIXED_INDICES, STOCK), now=now, watchlist=(STOCK.instrument_id,), clock_behind=session.stream.lag
            )
            service.on_bars = lambda key, live, now, day: bars.update((row.start, row) for row in live)
            service.on_tick = lambda tick, live: bars.update((row.start, row) for row in live)
            session.connected = True
            service.connected()
            trades = [(number * every + 0.03, number * every) for number in range(int(seconds / every))]
            rounds = [(connect_at + number / 2, None) for number in range(int((seconds + 10 - connect_at) * 2))]
            moments = sorted(trades + rounds, key=lambda row: row[0])
            for moment, traded in moments:
                at = self.START + timedelta(seconds=traded or 0)
                if traded is not None:
                    truth[at.replace(second=0, microsecond=0)] += 1
                    if moment < connect_at:
                        continue
                true[0] = moment
                if traded is None:
                    service.poll()
                    continue
                session.stream.on_tick(
                    SimpleNamespace(code='2330', datetime=at.astimezone(TAIPEI).replace(tzinfo=None), close=Decimal('100'), volume=1, tick_type=1)
                )
            history.close()
        final = {start: row for start, row in bars.items() if row.final}
        self.assertEqual([start for start, row in final.items() if not row.incomplete and row.volume != truth[start]], [], 'called complete, and is not')
        return [start in final and not final[start].incomplete for start in sorted(truth)]

    def test_within_the_bound_every_minute_is_complete_and_right(self):
        for behind in (0.0, 0.171, 1.0, 1.99):
            with self.subTest(behind=behind):
                self.assertEqual(self.minutes(lambda second: behind), [True] * 4)

    def test_beyond_the_bound_no_minute_is_called_complete(self):
        self.assertEqual(self.minutes(lambda second: 3.0), [False] * 4)
        for every in (2.0, 5.0, 7.0):
            with self.subTest(every=every):  # around the bound some trades of a minute come through and some do not
                self.assertEqual(self.minutes(lambda second: 2.03 + 0.02 * (-1) ** int(second / 3), every=every), [False] * 4)

    def test_a_clock_that_is_set_during_a_minute_leaves_only_that_minute_incomplete(self):
        self.assertEqual(self.minutes(lambda second: 3.0 if second < 100 else 0.0), [False, False, True, True])

    def test_a_clock_that_falls_behind_during_a_minute_spoils_it_and_what_follows(self):
        self.assertEqual(self.minutes(lambda second: 0.0 if second < 80 else 3.0), [True, False, False, False])

    def test_a_subscription_just_after_the_start_of_a_minute_misses_its_first_trades(self):
        """By a clock 1.5 s behind it was made before the minute began."""
        self.assertEqual(self.minutes(lambda second: 1.5, every=0.25, connect_at=61.0), [False, False, True, True])

    def test_a_clock_that_is_set_between_a_subscription_and_its_first_trade(self):
        """Only the time that passed tells how late the subscription was; the first trade comes with the right clock."""
        for behind, connect_at, set_at, every, expected in (
            (3.0, 62.0, 65.0, 6.0, [False, False, True, True]),
            (300.0, 90.0, 95.0, 20.0, [False, False, True, True]),
            (3.64, 0.5, 5.7, 9.0, [False, True, True, True]),
            (-3.0, 62.0, 65.0, 6.0, [False, False, True, True]),
        ):
            with self.subTest(behind=behind, connect_at=connect_at):
                self.assertEqual(self.minutes(lambda second: behind if second < set_at else 0.0, every=every, connect_at=connect_at), expected)

    def test_one_wrong_stamp_spoils_no_other_minute(self):
        """An hour ahead with an exact clock: it is refused, and says nothing about the clock of the hour before it."""
        original = ShioajiTickStream.on_tick

        def with_a_wrong_one(stream, raw):
            original(stream, raw)
            if raw.datetime.minute == 1 and raw.datetime.second == 10:
                original(stream, SimpleNamespace(**{**vars(raw), 'datetime': raw.datetime + timedelta(hours=1)}))

        with patch.object(ShioajiTickStream, 'on_tick', with_a_wrong_one):
            self.assertEqual(self.minutes(lambda second: 0.0), [True] * 4)
            self.assertEqual(self.minutes(lambda second: 0.171), [True] * 4)

    def test_a_clock_that_was_far_behind_and_was_set_spoils_only_the_minute_of_a_later_subscription(self):
        for connect_at, expected in ((95.0, [False, False, True, True]), (119.9, [False, False, True, True])):
            with self.subTest(connect_at=connect_at):
                self.assertEqual(self.minutes(lambda second: 300.0 if second < 90 else 0.0, connect_at=connect_at), expected)

    def test_a_loss_concerns_the_minutes_between_its_first_and_its_last_trade(self):
        """Also of several losses, before any trade is accepted; the minutes before, between and after them stay whole."""
        at = lambda minute, second: self.START + timedelta(minutes=minute, seconds=second)
        with tempfile.TemporaryDirectory() as folder, closing(KlineStore(Path(folder) / 'klines.sqlite3')) as store:
            session, now = Session(), [at(0, 0)]
            losses, session.drain_tick_losses = [], lambda: tuple(losses.pop() for _ in range(len(losses)))
            history = HistorySync(store, session, now=lambda: now[0], autostart=False)
            service = MarketTerminalService(store, history, session, lambda: (*FIXED_INDICES, STOCK), now=lambda: now[0], watchlist=(STOCK.instrument_id,))
            session.connected = True
            service.connected()
            whole = []
            for minute, lost in (
                (0, ()),
                (1, ((2, 40), (4, 0))),
                (2, ()),
                (3, ()),
                (4, ()),
                (5, ((63, 5),)),
                (6, ()),
                (7, ((7, 50), (8, 40))),
                (8, ()),
                (9, ()),
            ):
                now[0] = at(minute, 30)
                losses.extend(TickLoss(STOCK.instrument_id, at(*moment), at(*moment), 1) for moment in lost)
                session.pending = [Tick(STOCK.instrument_id, Decimal('100'), 1, at(minute, 20), now[0], NOW.date())]
                service.poll()
                whole.append(not service._minutes[STOCK.instrument_id].bar.incomplete)
            for second in range(0, 600, 20):
                service._remember_loss(TickLoss(STOCK.instrument_id, at(20, second), at(20, second), 1))
            self.assertEqual(service._lost[STOCK.instrument_id], ((at(63, 5), at(63, 5)), (at(20, 0), at(29, 40))), 'one stretch, however long it lasts')
            service.subscriptions.pop(STOCK.instrument_id)
            service.poll()
            self.assertEqual(service._lost, {}, 'an instrument that is no longer watched leaves nothing behind')
            history.close()
        self.assertEqual(whole, [True, True, False, True, False, True, True, False, False, True], 'one stamp an hour ahead spoils nothing before it')

    def test_a_new_warning_repaints_an_idle_screen(self):
        """Nothing is traded or stored when every trade is refused, and the page draws only a new revision."""
        with tempfile.TemporaryDirectory() as folder, closing(KlineStore(Path(folder) / 'klines.sqlite3')) as store:
            session, code = Session(), ['']
            history = HistorySync(store, session, now=lambda: NOW, autostart=False)
            service = MarketTerminalService(store, history, session, lambda: (*FIXED_INDICES, STOCK), now=lambda: NOW, warning_code=lambda: code[0])
            session.connected = True
            service.connected()
            service.poll()
            seen = [service.market_revision]
            for new in ('', 'market_clock_behind', 'market_clock_behind', ''):
                code[0] = new
                service.poll()
                seen.append(service.market_revision)
            history.close()
        self.assertEqual([b - a for a, b in zip(seen, seen[1:])], [0, 1, 0, 1])


class TerminalServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = KlineStore(Path(self.temp.name) / 'klines.sqlite3')
        self.session = Session()
        self.now = NOW
        self.history = HistorySync(self.store, self.session, now=lambda: self.now, autostart=False)
        self.saved = []
        self.service = MarketTerminalService(
            self.store, self.history, self.session, lambda: (*FIXED_INDICES, STOCK, OTHER), now=lambda: self.now, save_watchlist=self.saved.append
        )

    def tearDown(self):
        self.history.close()
        self.store.close()
        self.temp.cleanup()

    def connect(self):
        self.session.connected = True
        self.service.connected()

    def view_bars(self):
        """The stored minutes each quote row is computed from, by instrument."""
        used = {}
        original = market_terminal_service.watch_view

        def capture(key, tick, bars, *rest):
            used[key] = bars
            return original(key, tick, bars, *rest)

        with patch.object(market_terminal_service, 'watch_view', capture):
            self.service.views()
        return used

    def assert_views_equal_plain_reads(self):
        used, start = self.view_bars(), self.now - timedelta(days=30)
        self.assertEqual(used, {key: self.store.read(key, start, self.now) for key in used})
        # Exactly the instruments of the table stay decoded, and nothing older than its window does.
        self.assertEqual(set(self.store._watched), set(used))
        self.assertTrue(all(kept.start >= start for key in used for kept in self.store._watched[key][3]))
        self.assertLessEqual(set(self.store._watched_dirty), set(self.store._watched))

    def test_quote_rows_decode_only_the_minutes_written_since_the_last_snapshot(self):
        keys = (STOCK.instrument_id, OTHER.instrument_id)
        self.service.watchlist = keys
        for key in keys:
            self.store.upsert(tuple(bar(NOW - timedelta(minutes=minute), instrument_id=key) for minute in range(1, 41)), source='LIVE_TICKS')
        decoded = Counter()
        original = kline_store._decode

        def counting(row):
            decoded[row[0]] += 1
            return original(row)

        def official(start, key=STOCK.instrument_id):
            self.store.upsert((bar(start, '20', instrument_id=key),))

        live = {'source': 'LIVE_TICKS'}
        steps = (
            ('the first snapshot reads every stored minute', lambda: None, (40, 40)),
            ('nothing written', lambda: None, (0, 0)),
            ('one live minute of one stock', lambda: self.store.upsert((bar(NOW, '11'),), **live), (1, 0)),
            ('one live minute of every stock', lambda: [self.store.upsert((bar(NOW, '12', instrument_id=key),), **live) for key in keys], (1, 1)),
            ('an official correction of an old minute', lambda: official(NOW - timedelta(minutes=30)), (1, 0)),
            ('two corrections', lambda: (official(NOW - timedelta(minutes=10)), official(NOW - timedelta(minutes=20))), (11, 0)),
            ('history older than the window', lambda: official(NOW - timedelta(days=200)), (0, 0)),
            ('coverage of an empty holiday', lambda: self.store.mark_coverage(keys[0], NOW - timedelta(days=9), NOW), (0, 0)),
            ('a stock nobody watches', lambda: official(NOW, 'TWSE:9999'), (0, 0)),
            ('only the clock moves', lambda: None, (0, 0)),
        )
        for name, write, expected in steps:
            write()
            self.now += timedelta(seconds=61)
            decoded.clear()
            with self.subTest(name), patch.object(kline_store, '_decode', counting):
                self.service.views()
                self.assertEqual(tuple(decoded[key] for key in keys), expected)
            self.assert_views_equal_plain_reads()

    def test_quote_rows_equal_plain_reads_through_every_kind_of_store_change(self):
        import random

        rng = random.Random(20261222)
        pool = ['TWSE:' + str(2300 + number) for number in range(30)]
        self.service.watchlist = tuple(pool[:18])
        self.service.selected = pool[18]
        actions = Counter()
        for number in range(300):
            action = rng.choices(
                ('live', 'minute', 'correct', 'backfill', 'future', 'outside', 'coverage', 'clock', 'back', 'watch', 'browse', 'recover'),
                (20, 10, 12, 8, 4, 6, 4, 14, 2, 8, 10, 1),
            )[0]
            actions[action] += 1
            key = rng.choice((*self.service.watchlist, self.service.selected, rng.choice(pool)))
            minute = self.now.replace(second=0, microsecond=0)
            price = str(rng.randrange(5, 50))
            old = minute - timedelta(days=rng.randrange(0, 33), minutes=rng.randrange(0, 200))
            if action == 'live':
                self.store.upsert((bar(minute - timedelta(minutes=1), price, instrument_id=key),), source='LIVE_TICKS')
            elif action == 'minute':  # every subscribed instrument closes its minute at about the same time
                for item in self.service.watchlist:
                    self.store.upsert((bar(minute - timedelta(minutes=1), price, instrument_id=item),), source='LIVE_TICKS')
            elif action == 'correct':  # a live row must not replace an official one; an official row replaces either
                self.store.upsert((bar(old, price, instrument_id=key),), source=rng.choice(('LIVE_TICKS', 'SHIOAJI_KBARS')))
            elif action == 'backfill':
                self.store.upsert(tuple(bar(old + timedelta(minutes=step), price, instrument_id=key) for step in range(rng.randrange(1, 60))))
            elif action == 'future':  # stored before the clock reaches it
                self.store.upsert((bar(minute + timedelta(minutes=rng.randrange(0, 90)), price, instrument_id=key),))
            elif action == 'outside':  # another process adds, rewrites or deletes rows
                with closing(KlineStore(self.store.path)) as other:
                    other.upsert((bar(old, price, instrument_id=key), bar(minute - timedelta(minutes=2), price, instrument_id=key)))
                    with other._db:
                        other._db.execute('DELETE FROM bars_1m WHERE instrument_id=? AND start_utc>?', (rng.choice(pool), old.isoformat()))
            elif action == 'coverage':
                self.store.mark_coverage(key, old, minute)
            elif action == 'clock':
                self.now += timedelta(seconds=rng.choice((1, 30, 61, 3600, 86400, 10 * 86400)))
            elif action == 'back':
                self.now -= timedelta(minutes=rng.randrange(1, 3000))
            elif action == 'watch':
                self.service.watchlist = tuple(rng.sample(pool, rng.randrange(0, 19)))
            elif action == 'browse':
                self.service.selected = rng.choice(pool)
            else:
                self.store._preserve_and_reopen()
            if rng.random() < 0.7:  # several writes may pass between two snapshots
                with self.subTest(round=number, action=action):
                    self.assert_views_equal_plain_reads()
        self.assertEqual(len(actions), 12)

    def test_a_minute_that_left_the_quote_window_is_read_again_when_the_clock_steps_back(self):
        self.service.selected = STOCK.instrument_id
        self.store.upsert((bar(NOW - timedelta(days=30)), bar(NOW - timedelta(minutes=1))))
        for seconds, expected in ((0, 2), (5, 1), (-5, 2), (5, 1)):
            self.now += timedelta(seconds=seconds)
            self.assertEqual(len(self.view_bars()[STOCK.instrument_id]), expected)
            self.assert_views_equal_plain_reads()

    def test_quote_rows_follow_the_store_through_a_background_check_and_a_recovery(self):
        self.service.watchlist = (STOCK.instrument_id,)
        self.store.upsert((bar(NOW - timedelta(minutes=2)),))
        self.assertEqual(len(self.view_bars()[STOCK.instrument_id]), 1)
        self.store._checking = True
        self.assertEqual(self.view_bars()[STOCK.instrument_id], ())
        self.assertEqual({view.health.history_error for view in self.service.views()}, {'kline_store_checking'})
        self.store._checking = False
        self.store.upsert((bar(NOW - timedelta(minutes=1)),))
        self.assertEqual(len(self.view_bars()[STOCK.instrument_id]), 2)
        self.assert_views_equal_plain_reads()
        self.store._preserve_and_reopen()  # the damaged file is set aside and an empty one takes its place
        self.assertEqual(self.view_bars()[STOCK.instrument_id], ())

    def test_empty_watchlist_only_indices_and_browse_is_temporary(self):
        self.connect()
        self.assertEqual(self.session.subscribed, [item.instrument_id for item in FIXED_INDICES])
        self.assertEqual(self.service.watchlist, ())
        self.assertTrue(self.service.select(STOCK.instrument_id))
        self.assertEqual(self.service.watchlist, ())
        self.assertTrue(self.service.select(OTHER.instrument_id))
        self.assertEqual(self.session.unsubscribed, [STOCK.instrument_id])
        self.assertEqual(self.service.temporary_id, OTHER.instrument_id)

    def test_unsubscribable_main_and_watched_instruments_do_not_fail_the_connection(self):
        def refuse(item):
            if item.instrument_id in (STOCK.instrument_id, OTHER.instrument_id):
                raise DomainError('market_data_not_connected')
            self.session.subscribed.append(item.instrument_id)

        self.session.subscribe = refuse
        self.service.selected = STOCK.instrument_id
        self.service.set_watchlist((OTHER.instrument_id,))
        self.session.connected = True
        self.service.connected()
        self.assertEqual(self.session.subscribed, [item.instrument_id for item in FIXED_INDICES])
        self.assertEqual(self.service.temporary_id, '')
        self.assertEqual(self.service.watchlist, (OTHER.instrument_id,))

    def test_refused_subscriptions_keep_the_connection_and_log_only_the_code(self):
        def refuse(item):
            if item.instrument_id in (STOCK.instrument_id, OTHER.instrument_id):
                raise DomainError('market_data_not_connected', 'C:/Users/private account 0001234')
            self.session.subscribed.append(item.instrument_id)

        self.session.subscribe = refuse
        self.service.selected = STOCK.instrument_id
        self.service.set_watchlist((OTHER.instrument_id,))
        self.session.connected = True
        with self.assertLogs('quantlab.trading.application.market_terminal_service', 'WARNING') as logs:
            self.service.connected()
        self.assertEqual(self.session.subscribed, [item.instrument_id for item in FIXED_INDICES])
        self.assertEqual(self.service.temporary_id, '')
        self.assertEqual(self.service.watchlist, (OTHER.instrument_id,))
        self.assertEqual(
            logs.output,
            ['WARNING:quantlab.trading.application.market_terminal_service:market subscription refused (market_data_not_connected)'] * 2,
        )

    def test_watch_promotion_and_demotion_do_not_duplicate_subscriptions(self):
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.service.set_watchlist((STOCK.instrument_id,))
        self.assertEqual(self.service.temporary_id, '')
        self.assertEqual(self.session.subscribed.count(STOCK.instrument_id), 1)
        self.service.set_watchlist(())
        self.assertEqual(self.service.temporary_id, STOCK.instrument_id)
        self.assertEqual(self.session.unsubscribed, [])
        self.service.select(FIXED_INDICES[0].instrument_id)
        self.assertEqual(self.session.unsubscribed, [STOCK.instrument_id])
        self.assertEqual(self.saved, [(STOCK.instrument_id,), ()])

    def test_full_quota_keeps_history_access_and_rejected_watch_unchanged(self):
        self.service.settings = LiveMarketSettings(subscription_limit=3)
        self.connect()
        self.service.set_watchlist((STOCK.instrument_id,))
        self.assertFalse(self.service.select(OTHER.instrument_id))
        self.assertEqual(self.service.selected, OTHER.instrument_id)
        with self.assertRaises(DomainError) as caught:
            self.service.set_watchlist((STOCK.instrument_id, OTHER.instrument_id))
        self.assertEqual(caught.exception.code, 'subscription_limit_reached')
        self.assertEqual(self.service.watchlist, (STOCK.instrument_id,))
        self.assertEqual(self.service.series(MarketSeriesQuery(OTHER.instrument_id)).bars, ())

    def test_offline_directory_only_cached_instruments_and_fixed_indices(self):
        self.assertEqual(self.service.instruments(), FIXED_INDICES)
        self.store.upsert((bar(),))
        self.assertEqual(self.service.instruments(), (*FIXED_INDICES, STOCK))

    def test_corrupt_or_missing_directory_still_resolves_cached_stock_identity(self):
        self.store.upsert((bar(),))
        self.service.directory = lambda: FIXED_INDICES
        cached = self.service.resolve(STOCK.instrument_id)
        self.assertEqual((cached.instrument_id, cached.code, cached.name), (STOCK.instrument_id, '2330', '2330'))
        self.assertIn(cached, self.service.instruments())
        self.assertFalse(self.service.select(STOCK.instrument_id))
        self.assertEqual(len(self.service.series(MarketSeriesQuery(STOCK.instrument_id)).bars), 0)

    def test_tick_rollover_persists_only_completed_minutes_official_remains_authoritative(self):
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('11'), 2, NOW, NOW, NOW.date())]
        self.service.poll()
        self.assertIsNone(self.store.last_bar(STOCK.instrument_id))
        forming = self.service.series(MarketSeriesQuery(STOCK.instrument_id)).bars
        self.assertFalse(forming[-1].final)
        self.now += timedelta(minutes=1)
        self.service.poll()
        self.assertTrue(self.store.last_bar(STOCK.instrument_id).final)
        self.store.upsert((bar(value='15'),))
        self.assertEqual(self.service.series(MarketSeriesQuery(STOCK.instrument_id)).bars[0].close, Decimal('15'))

    def test_all_seven_api_periods_remain_and_daily_final_is_per_trade_date(self):
        self.store.upsert(tuple(bar(NOW - timedelta(days=1) + timedelta(minutes=i), str(10 + i)) for i in range(15)))
        self.store.upsert((bar(NOW - timedelta(minutes=1), '30'),))
        for period in ('1m', '3m', '5m', '15m', '30m', '60m', '1d'):
            with self.subTest(period=period):
                page = self.service.series(MarketSeriesQuery(STOCK.instrument_id, period))
                self.assertTrue(page.bars)
        daily = self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars
        self.assertTrue(daily[0].final)
        self.assertFalse(daily[-1].final)
        self.assertEqual(daily[0].volume, 30)
        self.assertEqual(daily[0].open, Decimal('10'))
        self.assertEqual(daily[0].close, Decimal('24'))

    def test_a_chart_gets_the_newest_minutes_that_it_can_show_from_the_start_of_a_trade_date(self):
        """A year of futures minutes is 260,000 bars: the chart refused them and stayed empty."""
        for days_ago in range(6):
            self.store.upsert(tuple(bar(NOW - timedelta(days=days_ago) + timedelta(minutes=i - 30), '10') for i in range(20)))
        query, starts = MarketSeriesQuery(STOCK.instrument_id, '1m'), NOW - timedelta(minutes=30)
        for limit, days in ((120, 6), (119, 5), (100, 5), (99, 4), (20, 1)):
            with self.subTest(limit=limit), patch.object(market_terminal_service, 'CHART_BAR_LIMIT', limit):
                page = self.service.series(query)
                self.assertEqual((len(page.bars), page.total), (days * 20, days * 20))
                self.assertEqual((page.bars[0].start, page.bars[-1].start), (starts - timedelta(days=days - 1), starts + timedelta(minutes=19)))
        with patch.object(market_terminal_service, 'CHART_BAR_LIMIT', 99):
            before = self.service.series(query)
            self.store.upsert((bar(NOW - timedelta(minutes=10), '11'),))
            after = self.service.series(query)
            self.assertEqual(after.bars[:-1], before.bars, 'a new minute moves no other: the reader needs only the end again')

    def test_a_chart_is_cut_after_its_period_is_made_and_before_its_pages(self):
        for days_ago in range(6):
            self.store.upsert(tuple(bar(NOW - timedelta(days=days_ago) + timedelta(minutes=i - 30), '10') for i in range(20)))
        for period, limit, shown in (('5m', 99, 24), ('5m', 10, 8), ('1d', 3, 6), ('1m', 99, 80)):
            with self.subTest(period=period, limit=limit), patch.object(market_terminal_service, 'CHART_BAR_LIMIT', limit):
                whole = self.service.series(MarketSeriesQuery(STOCK.instrument_id, period))
                self.assertEqual(whole.total, shown)
                paged, page = (), self.service.series(MarketSeriesQuery(STOCK.instrument_id, period, limit=7))
                while True:
                    paged += page.bars
                    if page.next_offset is None:
                        break
                    page = self.service.series(
                        MarketSeriesQuery(STOCK.instrument_id, period, limit=7, offset=page.next_offset, market_revision=page.market_revision)
                    )
                self.assertEqual(paged, whole.bars)

    def test_a_night_session_is_cut_at_its_start_and_not_at_midnight(self):
        """A trade date of a future is the night before and the day: 20 minutes around midnight in Taipei, then 10 in the morning."""
        midnight = datetime(2026, 10, 29, 16, tzinfo=timezone.utc)
        for ago in (2, 1, 0):
            starts = (*(midnight + timedelta(minutes=i - 10) for i in range(20)), *(NOW + timedelta(minutes=i - 30) for i in range(10)))
            self.store.upsert(tuple(replace(bar(at - timedelta(days=ago), '10'), trade_date=(NOW - timedelta(days=ago)).date()) for at in starts))
        for limit, ago in ((65, 1), (60, 1), (55, 0), (35, 0)):
            with self.subTest(limit=limit), patch.object(market_terminal_service, 'CHART_BAR_LIMIT', limit):
                first = self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1m')).bars[0].start
                self.assertEqual(first, midnight - timedelta(days=ago, minutes=10))

    def test_the_beginning_of_a_chart_does_not_move_with_every_minute(self):
        """The reader reads everything again, and the chart jumps back to its end, whenever the first bar changes."""
        year = timedelta(days=self.history.settings.daily_lookback_days)
        self.store.upsert(tuple(bar(NOW - year + timedelta(minutes=i), '10') for i in range(-5, 30)))
        self.store.upsert((bar(NOW - timedelta(minutes=1), '11'),))
        first = []
        for minutes in (0, 1, 7, 20):
            self.now = NOW + timedelta(minutes=minutes)
            first.append(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1m')).bars[0].start)
        self.assertEqual(first, [NOW - year - timedelta(minutes=5)] * 4)

    def oracle_days(self, start, end, instrument_id=STOCK.instrument_id):
        """The trade dates of the stored minutes aggregated one by one from a plain read, finality as the engine decides it."""
        groups = {}
        for item in self.store.read(instrument_id, start, end):
            groups.setdefault(item.trade_date, []).append(item)
        local = self.now.astimezone(TAIPEI)
        return tuple(
            aggregate_bars(
                tuple(members),
                '1d',
                now=self.now,
                trade_date_closed=day < local.date() or day == local.date() and local.hour * 60 + local.minute >= 13 * 60 + 30,
            )[0]
            for day, members in groups.items()
        )

    def oracle_weeks(self, days):
        """ISO weeks of the oracle days; a week is closed after it, or on its own Saturday and Sunday."""
        local = self.now.astimezone(TAIPEI).date()
        groups = {}
        for item in days:
            groups.setdefault(item.trade_date.isocalendar()[:2], []).append(item)
        closed = lambda key: key < local.isocalendar()[:2] or key == local.isocalendar()[:2] and local.isoweekday() >= 6
        return tuple(aggregate_bars(tuple(members), '1w', now=self.now, trade_date_closed=closed(key))[0] for key, members in groups.items())

    def test_daily_and_weekly_caches_past_their_cap_follow_interleaved_writes_and_clock_moves(self):
        import random

        rng = random.Random(20261126)
        keys = [STOCK.instrument_id, OTHER.instrument_id, 'TWSE:1101', 'TWSE:1102', 'TWSE:1103', 'TWSE:1104']  # past the four kept
        self.store.upsert(tuple(replace(bar(NOW - timedelta(days=1)), instrument_id=key) for key in keys))
        for number in range(400):
            action, key = rng.random(), rng.choice(keys)
            if action < 0.45:
                start = NOW - timedelta(days=rng.randrange(0, 900), minutes=rng.randrange(0, 300))
                self.store.upsert((replace(bar(start, str(rng.randrange(5, 50))), instrument_id=key, volume=rng.randrange(1, 9)),))
            elif action < 0.55:
                self.now += timedelta(hours=rng.randrange(1, 30))
            else:
                start = self.now - timedelta(days=DAY_CHART_LOOKBACK_DAYS)
                daily = self.service.series(MarketSeriesQuery(key, '1d')).bars
                with self.subTest(round=number, key=key):
                    self.assertEqual(daily, self.oracle_days(start, self.now, key))
                    self.assertEqual(self.service.series(MarketSeriesQuery(key, '1w')).bars, self.oracle_weeks(daily))

    def test_daily_and_weekly_charts_show_every_stored_trade_date_past_the_minute_lookback(self):
        three_years = NOW - timedelta(days=3 * 365)
        self.store.upsert((bar(three_years, '50'), bar(three_years + timedelta(minutes=1), '52'), bar(NOW - timedelta(days=1), '60')))
        self.assertEqual(len(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1m')).bars), 1)  # the minute chart keeps its year
        daily = self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars
        self.assertEqual(
            [(item.trade_date, item.open, item.close, item.volume) for item in daily],
            [(three_years.date(), Decimal('50'), Decimal('52'), 4), ((NOW - timedelta(days=1)).date(), Decimal('60'), Decimal('60'), 2)],
        )
        weekly = self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1w')).bars
        self.assertEqual([item.trade_date for item in weekly], [item.trade_date for item in daily])  # two different weeks
        self.assertEqual([item.final for item in weekly], [True, False])  # NOW is a Friday morning: this week still trades

    def test_daily_bars_equal_a_plain_aggregation_after_every_store_change(self):
        self.store.upsert(
            tuple(bar(NOW - timedelta(days=day, minutes=minute), str(10 + (day * 7 + minute) % 9)) for day in range(1, 6) for minute in range(1, 40, 3))
        )
        start = NOW - timedelta(days=DAY_CHART_LOOKBACK_DAYS)
        steps = (
            lambda: None,
            lambda: self.store.upsert((bar(NOW - timedelta(days=40), '7'),)),  # older history arrives
            lambda: self.store.upsert((bar(NOW - timedelta(days=3, minutes=1), '99'),)),  # an old minute is rewritten in place
            lambda: setattr(self, 'now', self.now + timedelta(hours=6)),  # only the clock moves: today closes
        )
        for number, step in enumerate(steps):
            step()
            with self.subTest(step=number):
                self.assertEqual(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars, self.oracle_days(start, self.now))

    def test_a_minute_stored_after_the_previous_read_end_is_shown_once_the_clock_reaches_it(self):
        self.store.upsert((bar(NOW - timedelta(days=1)), bar(NOW + timedelta(minutes=5), '30')))
        self.assertEqual(len(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars), 1)
        self.now = NOW + timedelta(minutes=10)
        daily = self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars
        self.assertEqual([item.close for item in daily], [Decimal('10'), Decimal('30')])

    def test_the_forming_minute_joins_todays_daily_and_weekly_bar(self):
        # The usual live case: the last stored minute ends exactly where the forming minute starts.
        self.store.upsert((bar(NOW - timedelta(days=1), '10'), bar(NOW - timedelta(minutes=1), '12')))
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('15'), 3, NOW, NOW, NOW.date())]
        self.service.poll()
        for period in ('1d', '1w'):
            with self.subTest(period=period):
                latest = self.service.series(MarketSeriesQuery(STOCK.instrument_id, period)).bars[-1]
                self.assertEqual((latest.close, latest.high, latest.final), (Decimal('15'), Decimal('15'), False))
        self.assertEqual(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars[-1].volume, 5)

    def test_a_forming_minute_without_any_stored_minute_makes_todays_bar(self):
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('15'), 3, NOW, NOW, NOW.date())]
        self.service.poll()
        for period in ('1d', '1w'):
            with self.subTest(period=period):
                (latest,) = self.service.series(MarketSeriesQuery(STOCK.instrument_id, period)).bars
                self.assertEqual((latest.close, latest.trade_date, latest.volume, latest.final), (Decimal('15'), NOW.date(), 3, False))

    def test_a_stale_forming_minute_counts_in_its_day_as_aggregating_the_minutes_would(self):
        stored = (bar(NOW - timedelta(minutes=3), '10'), bar(NOW - timedelta(minutes=1), '11'))
        self.store.upsert(stored)
        for start, close in ((NOW - timedelta(minutes=2), '9'), (NOW - timedelta(minutes=5), '8'), (NOW - timedelta(minutes=1), '50'), (NOW, '13')):
            price = Decimal(close)
            minute = LiveBar(STOCK.instrument_id, start, start + timedelta(minutes=1), start.date(), 'DAY', price, price, price, price, 1, incomplete=True)
            self.service._minutes[STOCK.instrument_id] = MinuteState(minute, (start, -1), (start, -1), ('TEST', start.date(), 'DAY'))
            # The previous code merged the forming minute into the stored minutes unless its start was already stored.
            minutes = stored if start in {item.start for item in stored} else (*stored, minute)
            expected = aggregate_bars(minutes, '1d', now=self.now, trade_date_closed=False)
            with self.subTest(start=start):
                self.assertEqual(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars, expected)

    def test_a_stale_forming_minute_keeps_a_closed_day_from_being_final(self):
        stored = (bar(NOW - timedelta(minutes=3), '10'), bar(NOW - timedelta(minutes=1), '11'))
        self.store.upsert(stored)
        self.now = NOW + timedelta(hours=4)  # 14:00 in Taipei: the stock day has closed
        stale = LiveBar(STOCK.instrument_id, NOW - timedelta(minutes=2), NOW - timedelta(minutes=1), NOW.date(), 'DAY', *[Decimal('9')] * 4, 1, incomplete=True)
        self.service._minutes[STOCK.instrument_id] = MinuteState(stale, (stale.start, -1), (stale.start, -1), ('TEST', stale.start.date(), 'DAY'))
        expected = aggregate_bars((stored[0], stale, stored[1]), '1d', now=self.now, trade_date_closed=True)
        self.assertFalse(expected[0].final)  # the stale minute is not final, so neither is its day
        self.assertEqual(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars, expected)

    def test_a_stock_day_is_final_from_1330_in_taipei(self):
        self.store.upsert((bar(NOW - timedelta(hours=1)),))  # 09:00 in Taipei
        for now, final in ((datetime(2026, 10, 30, 5, 29, tzinfo=timezone.utc), False), (datetime(2026, 10, 30, 5, 30, tzinfo=timezone.utc), True)):
            self.now = now
            with self.subTest(now=now):
                self.assertEqual(self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1d')).bars[0].final, final)

    def test_browsing_the_weekly_chart_requests_the_annual_history(self):
        calls = []
        self.history._lookback = lambda instrument, days, priority: calls.append(days)
        self.history.browse(STOCK, '1w')
        self.history.browse(STOCK, '1m')
        self.assertEqual(calls, [self.history.settings.daily_lookback_days, self.history.settings.minute_lookback_days])

    def test_a_week_closes_once_the_next_begins_or_on_its_weekend(self):
        friday = datetime(2026, 10, 30, 1, tzinfo=timezone.utc)  # 09:00 in Taipei on a Friday
        self.store.upsert(tuple(bar(friday - timedelta(days=days)) for days in (7, 4, 3, 2, 1)))  # last Friday, then Monday to Thursday
        for now, current_final in (
            (friday, False),  # Friday morning: today's session is open
            (friday + timedelta(hours=6), False),  # Friday 15:00: the week may still trade on its Saturday
            (friday + timedelta(days=1), True),  # Saturday: every day of the week has closed
            (friday + timedelta(days=3), True),  # Monday: the next week has begun
        ):
            self.now = now
            with self.subTest(now=now):
                weekly = self.service.series(MarketSeriesQuery(STOCK.instrument_id, '1w')).bars
                self.assertEqual([item.trade_date for item in weekly], [date(2026, 10, 23), date(2026, 10, 26)])
                self.assertEqual([item.final for item in weekly], [True, current_final])
                self.assertEqual(weekly[-1].volume, 8)

    def test_page_revision_survives_history_growth_and_unknown_quotes_stay_none(self):
        self.store.upsert(tuple(bar(NOW - timedelta(minutes=i)) for i in range(1, 5)))
        page = self.service.series(MarketSeriesQuery(STOCK.instrument_id, limit=2))
        self.store.upsert((bar(NOW - timedelta(minutes=5)),))
        tail = self.service.series(MarketSeriesQuery(STOCK.instrument_id, offset=2, limit=2, market_revision=page.market_revision))
        self.assertEqual(tail.total, 4)
        self.assertEqual(len(tail.bars), 2)
        self.assertTrue(all(view.price is None for view in self.service.views()))

    def test_watch_removed_does_not_delete_cached_bars(self):
        self.store.upsert((bar(),))
        self.service.set_watchlist((STOCK.instrument_id,))
        self.service.set_watchlist(())
        self.assertEqual(self.store.last_bar(STOCK.instrument_id), bar())

    def test_fast_reconnect_keeps_previous_quote_stopped_and_interrupted_bar_incomplete(self):
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('11'), 2, NOW, NOW, NOW.date())]
        self.service.poll()
        self.assertEqual(self.service.views()[-1].health.freshness, 'LIVE')
        self.service.disconnected()
        self.service.connected()
        self.assertEqual(self.service.views()[-1].price, Decimal('11'))
        self.assertEqual(self.service.views()[-1].health.freshness, 'STOPPED')
        self.assertTrue(self.service.views()[-1].health.incomplete)
        self.now += timedelta(seconds=2)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('12'), 2, self.now, self.now, NOW.date())]
        self.service.poll()
        self.assertEqual(self.service.views()[-1].health.freshness, 'LIVE')
        self.now += timedelta(minutes=1)
        self.service.poll()
        self.assertIsNone(self.store.last_bar(STOCK.instrument_id))

    def test_a_failed_poll_is_shown_and_no_minute_that_may_miss_its_lost_ticks_becomes_a_bar(self):
        def tick(seconds, price):
            at = NOW + timedelta(seconds=seconds)
            return Tick(STOCK.instrument_id, Decimal(price), 2, at, at, NOW.date())

        delivered = []
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [tick(0, '11')]
        self.service.poll()
        # The second poll drains three ticks and dies on the first: 99 and 98 are gone for good.
        self.service.on_tick = lambda *args: (_ for _ in ()).throw(ValueError('fixture'))
        self.session.pending = [tick(10, '12'), tick(20, '99'), tick(65, '98')]
        self.now = NOW + timedelta(seconds=66)
        with self.assertRaises(ValueError):
            self.service.poll()
        self.service.poll_failed('operation_failed')
        revision = self.service.market_revision
        self.service.poll_failed('operation_failed')
        self.assertEqual(self.service.market_revision, revision)
        self.assertEqual((self.service.views()[-1].health.history_error, self.service.views()[-1].health.incomplete), ('operation_failed', True))

        self.service.on_tick = lambda tick, bars: delivered.extend(bars)
        for seconds, price in ((70, '13'), (130, '14'), (190, '15')):
            self.now = NOW + timedelta(seconds=seconds)
            self.session.pending = [tick(seconds, price)]
            self.service.poll()
        # Both minutes touched by the lost ticks stay unavailable; the first untouched one is stored again.
        self.assertEqual([row.start for row in self.store.read(STOCK.instrument_id, NOW, NOW + timedelta(hours=1))], [NOW + timedelta(minutes=2)])
        complete = {row.start for row in delivered if row.final and not row.incomplete}
        self.assertEqual(complete, {NOW + timedelta(minutes=2)})
        self.assertEqual(self.service.views()[-1].health.history_error, '')

    def test_recovery_from_a_failed_poll_changes_the_revision_so_the_screen_repaints(self):
        self.connect()
        self.service.poll_failed('operation_failed')
        revision = self.service.market_revision
        self.service.poll()
        self.assertEqual(self.service.market_revision, revision + 1)
        self.service.poll()
        self.assertEqual(self.service.market_revision, revision + 1)

    def test_a_minute_of_an_instrument_no_longer_subscribed_is_dropped(self):
        """Its ticks stopped midway: it is no complete bar, and nobody on the screen can receive it."""
        closed = []
        self.connect()
        self.service.on_bars = lambda key, bars, now, day: closed.append(key)
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('11'), 2, NOW, NOW, NOW.date())]
        self.service.poll()
        self.service.select(OTHER.instrument_id)
        self.now += timedelta(minutes=2)
        self.service.poll()
        self.assertEqual(closed, [])
        self.assertIsNone(self.store.last_bar(STOCK.instrument_id))

    @contextmanager
    def failing_database(self):
        """Every use of the database fails as SQLite reports it; the test moves the clock."""
        clock, error = SimpleNamespace(value=1000.0, tries=0), sqlite3.OperationalError('disk I/O error')
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR

        def execute(*args):
            clock.tries += 1
            raise error

        database, broken = self.store._db, SimpleNamespace(execute=execute)
        with patch('quantlab.trading.application.market_terminal_service.monotonic', lambda: clock.value):
            self.store._db = self.store.daily.db = broken
            clock.repair = lambda: (setattr(self.store, '_db', database), setattr(self.store.daily, 'db', database))
            try:
                yield clock
            finally:
                clock.repair()

    def test_a_database_that_does_not_answer_is_tried_once_whoever_asks(self):
        """Each try can wait for seconds while the caller holds locks that the trading loop needs."""
        self.service.set_watchlist((STOCK.instrument_id, OTHER.instrument_id))
        self.store.upsert((bar(),))
        with self.failing_database() as disk:
            self.connect()
            self.assertEqual(len(self.session.subscribed), len(FIXED_INDICES) + 2, 'the broker connection does not need the bars')
            self.service.set_watchlist((OTHER.instrument_id, STOCK.instrument_id))
            self.service.select(STOCK.instrument_id)
            for period in ('1m', '1d'):
                with self.assertRaises(DomainError) as refused:
                    self.service.series(MarketSeriesQuery(STOCK.instrument_id, period))
                self.assertEqual(refused.exception.code, 'kline_store_unavailable')
            for _ in range(3):
                self.assertEqual({view.health.history_error for view in self.service.views()}, {'kline_store_unavailable'})
                self.assertGreaterEqual(self.service.market_revision, 0)
                self.service.poll()  # no market data is missing, so automatic trading must not pause
            self.assertEqual(disk.tries, 1)
            disk.value += 9.9
            self.service.views()
            self.assertEqual(disk.tries, 1)
            disk.value += 0.1
            self.assertGreaterEqual(self.service.market_revision, 0)
            self.service.views()
            self.assertEqual(disk.tries, 2)
            disk.repair()
            disk.value += 10
            self.assertEqual({view.health.history_error for view in self.service.views()}, {''})

    def test_after_the_close_a_store_left_alone_only_delays_the_follow_up(self):
        self.connect()
        with self.failing_database() as disk:
            self.service.poll()
            self.assertEqual(disk.tries, 0, 'nobody needs the answer before the close')
        self.now = NOW + timedelta(hours=4)  # 14:00 in Taipei, and no trade today
        with self.failing_database() as disk:
            self.service.views()
            self.service.poll()
            self.assertEqual(disk.tries, 1)
            disk.value += 10
            with self.assertRaises(DomainError):  # a read that was really tried and failed still counts as a gap
                self.service.poll()
            self.service.poll()
            self.assertEqual(disk.tries, 2)

    def test_a_damaged_page_costs_only_the_stock_it_belongs_to(self):
        self.damage_costs_one_stock(lambda content, page, size: content.__setitem__(slice(page, page + size), bytes(size)))

    def test_a_single_damaged_letter_costs_only_the_stock_it_belongs_to(self):
        """SQLite reads such a row without complaint; Python fails to decode it and calls that an OperationalError too."""

        def flip(content, page, size):
            letter = content.index(b'DAY', content.index(STOCK.instrument_id.encode(), page))
            self.assertLess(letter, page + size)
            content[letter] |= 0x80

        self.damage_costs_one_stock(flip)

    def damage_costs_one_stock(self, damage):
        path = Path(self.temp.name) / 'klines.sqlite3'
        minutes = [NOW - timedelta(minutes=index) for index in range(1, 2001)]
        for key in (STOCK.instrument_id, OTHER.instrument_id):
            self.store.upsert(tuple(replace(bar(at), instrument_id=key) for at in minutes))
        self.store.close()
        content = bytearray(path.read_bytes())
        size = int.from_bytes(content[16:18], 'big')
        rows = (STOCK.instrument_id.encode(), b'DAY')  # both words: a page of the table, not of its index
        pages = [at for at in range(size, len(content), size) if all(content[at : at + size].count(word) > 5 for word in rows)]
        damage(content, pages[len(pages) // 2], size)
        path.write_bytes(content)
        self.store = self.service.store = KlineStore(path)
        self.assertTrue(self.store.wait_for_check(10))
        self.service.set_watchlist((STOCK.instrument_id, OTHER.instrument_id))
        for _ in range(3):
            self.assertEqual({view.instrument_id for view in self.service.views() if view.health.history_error}, {STOCK.instrument_id})
            with self.assertRaises(DomainError):
                self.service.series(MarketSeriesQuery(STOCK.instrument_id))
            self.assertTrue(self.service.series(MarketSeriesQuery(OTHER.instrument_id)).bars)
            self.assertTrue(self.service.series(MarketSeriesQuery(OTHER.instrument_id, '1d')).bars)

    def test_one_damaged_stock_does_not_hide_the_others(self):
        self.service.set_watchlist((STOCK.instrument_id, OTHER.instrument_id))
        shown = bar(NOW - timedelta(minutes=1))
        self.store.upsert((shown, replace(shown, instrument_id=OTHER.instrument_id)))
        self.store._db.execute("UPDATE bars_1m SET open='damaged' WHERE instrument_id=?", (STOCK.instrument_id,))
        for _ in range(3):
            faults = {view.instrument_id: view.health.history_error for view in self.service.views()}
            self.assertEqual({key for key, code in faults.items() if code}, {STOCK.instrument_id})

    def test_an_instrument_known_only_to_the_store_survives_a_store_fault(self):
        self.store.upsert((replace(bar(), instrument_id='TWSE:2881'),))
        self.service.set_watchlist(('TWSE:2881',))
        with self.failing_database():
            self.connect()
            self.assertIn('TWSE:2881', self.session.subscribed)

    def test_an_idle_screen_learns_when_a_store_fault_begins_and_ends(self):
        def revision():
            self.service.views()
            return self.service.market_revision

        before = revision()
        self.store._check_error = DomainError('kline_store_unavailable', 'fixture')
        during = revision()
        self.assertNotEqual(during, before)
        self.assertEqual(revision(), during, 'a lasting fault must not make every chart read again')
        self.store._check_error = None
        self.assertNotEqual(revision(), during)

    def test_a_finished_minute_is_written_even_while_the_reads_are_paused(self):
        """A refused write would lose the minute and pause automatic trading, although the disk may work again."""
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('11'), 2, NOW, NOW, NOW.date())]
        self.service.poll()
        with self.failing_database() as disk:
            self.service.views()
            disk.repair()
            self.now += timedelta(minutes=1)
            self.service.poll()
        self.assertEqual(self.store.last_bar(STOCK.instrument_id).close, Decimal('11'))

    def test_a_failed_write_is_a_gap_but_says_nothing_about_the_reads(self):
        """In WAL mode a writer elsewhere blocks this write, and no read."""
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('11'), 2, NOW, NOW, NOW.date())]
        self.service.poll()
        self.now += timedelta(minutes=1)
        with patch.object(self.store, 'upsert', side_effect=StoreUnavailable('fixture')), self.assertRaises(OSError):
            self.service.poll()
        self.assertEqual({view.health.history_error for view in self.service.views()}, {''})

    def test_a_lasting_store_fault_does_not_grow_with_every_snapshot(self):
        """One shared exception object would collect the frames of every raise, and with them the memory."""
        self.connect()
        self.store._check_error = DomainError('kline_store_unavailable', 'fixture')
        for _ in range(50):
            self.service.views()
        try:  # assertRaises would clear the traceback that is measured here
            _ = self.store.revision
        except DomainError as error:
            self.assertEqual((error.code, error.detail), ('kline_store_unavailable', 'fixture'))
            self.assertLess(len(traceback.extract_tb(error.__traceback__)), 6)
        else:
            self.fail('an unavailable store has to refuse')
        self.store._check_error = None

    def test_a_broken_store_does_not_refuse_the_broker_connection(self):
        """Accounts, reconciliation and exits all need the connection; only the bars need the store."""
        self.service.set_watchlist((STOCK.instrument_id,))
        self.store._check_error = DomainError('kline_store_unavailable', 'fixture')
        self.connect()
        self.assertEqual(self.session.subscribed, [*(item.instrument_id for item in FIXED_INDICES), STOCK.instrument_id])
        self.assertEqual(len(self.service.instruments()), len((*FIXED_INDICES, STOCK, OTHER)))
        self.store._check_error = None
        database = self.store._db
        self.store._db = SimpleNamespace(execute=lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError('disk I/O error')))
        try:
            self.service.connected()
        finally:
            self.store._db = database

    def test_an_unavailable_store_marks_every_view_and_keeps_the_live_price(self):
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('11'), 2, NOW, NOW, NOW.date())]
        self.service.poll()
        self.store._check_error = DomainError('kline_store_unavailable', 'fixture')
        views = self.service.views()
        self.assertEqual({view.health.history_error for view in views}, {'kline_store_unavailable'})
        self.assertEqual(views[-1].price, Decimal('11'))
        self.assertEqual(self.service.health(views).market_revision, self.service.market_revision)
        self.store._check_error = None
        self.assertEqual({view.health.history_error for view in self.service.views()}, {''})

    def test_the_minute_a_subscription_began_in_is_never_a_complete_bar(self):
        def trade(second):
            at = NOW + timedelta(seconds=second)
            self.now = at
            self.session.pending.append(Tick(STOCK.instrument_id, Decimal(100 + second), 1, at, at, at.date()))
            self.service.poll()

        for polled_between in (True, False):
            with self.subTest(polled_between=polled_between):
                self.now = NOW - timedelta(minutes=1)
                self.connect()
                self.service.select(STOCK.instrument_id)
                trade(0)
                self.now = NOW + timedelta(seconds=20)
                self.service.select(OTHER.instrument_id)
                if polled_between:
                    self.service.poll()
                self.now = NOW + timedelta(seconds=40)
                self.service.select(STOCK.instrument_id)
                trade(45)
                self.assertTrue(self.service._minutes[STOCK.instrument_id].bar.incomplete)
                trade(60)
                self.assertIsNone(self.store.last_bar(STOCK.instrument_id))
                self.assertFalse(self.service._minutes[STOCK.instrument_id].bar.incomplete, 'the next whole minute is complete')
                self.service._minutes.clear()

    def test_leaving_and_returning_between_two_polls_leaves_no_complete_bar(self):
        self.now = NOW - timedelta(minutes=1)
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.now = NOW + timedelta(seconds=1)
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('100'), 1, self.now, self.now, self.now.date())]
        self.service.poll()
        self.now = NOW + timedelta(seconds=20)
        self.service.select(OTHER.instrument_id)
        self.service.select(STOCK.instrument_id)
        self.now = NOW + timedelta(seconds=61)
        self.service.poll()  # and no later trade of that minute reveals the hole
        self.assertIsNone(self.store.last_bar(STOCK.instrument_id))

    def test_leaving_and_returning_after_a_finished_minute_shows_no_gap(self):
        self.now = NOW - timedelta(minutes=1)
        self.connect()
        self.service.select(STOCK.instrument_id)
        self.now = NOW
        self.session.pending = [Tick(STOCK.instrument_id, Decimal('100'), 1, NOW, NOW, NOW.date())]
        self.service.poll()
        self.now = NOW + timedelta(seconds=61)
        self.service.poll()
        self.service.select(OTHER.instrument_id)
        self.service.select(STOCK.instrument_id)
        self.assertFalse(self.service.views()[-1].health.incomplete)


class TerminalEngineReaderTests(unittest.TestCase):
    """OPT-1 P11: the shared tail reader against this engine, round by round (the engine every chart read reaches while the market connection is on)."""

    KEY = simulator.STOCK.instrument_id

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.feed = simulator.TerminalFeed(self.temp.name)
        self.addCleanup(self.feed.close)
        self.facade = self.feed.facade

    def assertSameSeries(self, result, period, key=None):
        page, bars, whole = result
        oracle = self.feed.whole(key or self.KEY, period)
        self.assertEqual(repr(bars), repr(oracle.bars))  # repr keeps Decimal exponents and every flag
        self.assertEqual((page.instrument_id, page.period, page.total, page.gaps), (oracle.instrument_id, oracle.period, oracle.total, oracle.gaps))

    def play(self, rounds=90):
        """The mismatching rounds and the rounds that read the whole series, over a script of every kind of change."""
        cache, mismatches, wholes = {}, [], []
        for number in range(rounds):
            period = '1m' if number < 50 else '5m' if number < 65 else '1d' if number < 75 else '1m'
            self.feed.tick()
            if number % 17 == 5:
                self.feed.backfill_older()
            if number % 11 == 3:
                self.feed.tick(lost=True)
            if number == 30:
                self.feed.tick(6 * 3600)  # the day session closes and the night session opens under the next trade date
            if number == 40:
                for _ in range(4):
                    self.feed.tick(lost=True)
            if number == 45:
                self.feed.tick(14 * 3600)  # the next morning: the day session of that trade date
            del self.facade.queries[:]
            result = read_series(self.facade, self.KEY, period, cache.get(period), pinned_tail=True)
            oracle = self.feed.whole(self.KEY, period)
            if repr(result[1]) != repr(oracle.bars) or result[0].total != oracle.total:
                mismatches.append(number)
            cache[period] = result[:2]
            if result[2]:
                wholes.append(number)
        return mismatches, wholes

    def test_the_engine_serves_a_page_past_the_first_only_from_a_named_snapshot(self):
        total = self.feed.whole(self.KEY, '1m').total
        with self.assertRaises(DomainError) as caught:
            self.facade.market_series(MarketSeriesQuery(self.KEY, '1m', offset=total - SERIES_TAIL_BARS))
        self.assertEqual(caught.exception.code, 'state_conflict')

    def test_cached_reads_equal_whole_reads_through_every_kind_of_change(self):
        mismatches, wholes = self.play()
        self.assertEqual(mismatches, [])
        # The first read of each period and every backfill that shifted the indexes of a long series read the whole series.
        self.assertLessEqual({0, 50, 65, 5, 22, 39, 56}, set(wholes))
        self.assertGreater(90 - len(wholes), 55)  # every other round only re-read the tail

    def test_removing_the_window_comparison_is_caught(self):
        with patch.object(series_reader, '_read_tail', simulator.without_window_check):
            mismatches, _ = self.play()
        self.assertTrue(mismatches)

    def test_a_steady_read_is_one_bar_then_the_tail_of_that_snapshot(self):
        first = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)
        self.assertTrue(first[2])
        self.feed.tick()
        del self.facade.queries[:]
        result = read_series(self.facade, self.KEY, '1m', first[:2], pinned_tail=True)
        self.assertFalse(result[2])
        head, tail = self.facade.queries
        self.assertEqual((head.offset, head.limit, head.market_revision), (0, 1, None))
        self.assertEqual((tail.offset, tail.limit), (len(first[1]) - SERIES_TAIL_BARS, MarketSeriesQuery(self.KEY).limit))
        self.assertIsNotNone(tail.market_revision)
        self.assertSameSeries(result, '1m')

    def test_the_retry_read_is_always_whole_and_its_first_page_asks_for_the_history_again(self):
        first = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)
        del self.facade.queries[:]
        result = read_series(self.facade, self.KEY, '1m', first[:2], retry_history=True, pinned_tail=True)
        self.assertTrue(result[2])
        self.assertTrue(self.facade.queries[0].retry_history)
        self.assertEqual(self.facade.queries[0].offset, 0)
        self.assertTrue(all(query.offset == 0 or query.market_revision is not None for query in self.facade.queries))
        self.assertFalse(any(query.retry_history for query in self.facade.queries[1:]))
        self.assertSameSeries(result, '1m')

    def test_a_snapshot_replaced_between_the_two_reads_falls_back_to_the_whole_series(self):
        first = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)
        feed, key = self.feed, self.KEY

        class Racing:
            """Another reader takes a newer snapshot of the same series right after this one's first-page read."""

            def __init__(self):
                self.queries = []

            def market_series(self, query):
                self.queries.append(query)
                page = feed.service.series(query)
                if query.limit == 1:
                    feed.tick()
                    feed.service.series(MarketSeriesQuery(key, '1m', limit=1))
                return page

        racing = Racing()
        feed.tick()
        result = read_series(racing, self.KEY, '1m', first[:2], pinned_tail=True)
        self.assertTrue(result[2])
        self.assertEqual([(query.offset > 0, query.limit == 1) for query in racing.queries[:2]], [(False, True), (True, False)])  # head, refused tail
        self.assertSameSeries(result, '1m')

    def test_other_errors_and_an_unpinned_refusal_are_not_swallowed(self):
        first = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)

        class Refusing:
            def __init__(self, code):
                self.code = code

            def market_series(self, query):
                raise DomainError(self.code)

        with self.assertRaises(DomainError) as caught:
            read_series(Refusing('capability_missing'), self.KEY, '1m', first[:2], pinned_tail=True)
        self.assertEqual(caught.exception.code, 'capability_missing')
        with self.assertRaises(DomainError) as caught:
            read_series(Refusing('state_conflict'), self.KEY, '1m', first[:2])  # the sector board's own unpinned read
        self.assertEqual(caught.exception.code, 'state_conflict')

    def test_a_short_series_is_read_from_its_first_page_without_pinning(self):
        other = simulator.OTHER.instrument_id
        first = read_series(self.facade, other, '1d', None, pinned_tail=True)
        self.assertLess(len(first[1]), SERIES_TAIL_BARS)
        self.feed.tick(6 * 3600)
        del self.facade.queries[:]
        result = read_series(self.facade, other, '1d', first[:2], pinned_tail=True)
        self.assertFalse(result[2])
        self.assertEqual([(query.offset, query.market_revision) for query in self.facade.queries], [(0, None)])
        self.assertSameSeries(result, '1d', other)

    def test_a_rewrite_of_older_bars_is_shown_after_the_next_whole_read(self):
        cached = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)[:2]
        self.feed.tick()
        self.feed.rewrite_old()  # same size, same tail, different closes for bars older than the tail window
        page, bars, whole = read_series(self.facade, self.KEY, '1m', cached, pinned_tail=True)
        full = self.feed.whole(self.KEY, '1m').bars
        self.assertFalse(whole)
        self.assertNotEqual(repr(bars[:-SERIES_TAIL_BARS]), repr(full[:-SERIES_TAIL_BARS]))  # the documented bound
        self.assertEqual(repr(bars[-SERIES_TAIL_BARS:]), repr(full[-SERIES_TAIL_BARS:]))
        self.assertSameSeries(read_series(self.facade, self.KEY, '1m', None, pinned_tail=True), '1m')  # the resync read

    def test_whole_round_tells_whole_reads_from_tail_reads(self):
        first = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)
        self.assertTrue(simulator.whole_round(self.facade.queries, self.KEY))
        self.assertFalse(simulator.whole_round(self.facade.queries, simulator.OTHER.instrument_id))
        self.feed.tick()
        del self.facade.queries[:]
        read_series(self.facade, self.KEY, '1m', first[:2], pinned_tail=True)
        self.assertFalse(simulator.whole_round(self.facade.queries, self.KEY))


class ScriptedEngine:
    """A series held in memory and served in pages the way the two chart engines do.

    `snapshots` is the market terminal engine: a first-page read takes a snapshot and a page past the first is served only from
    it and only when the read names its revision. Without it (the live engine) every page is read from the current series and
    a read naming a revision other than the current one is refused.
    """

    PAGE_LIMIT = 300

    def __init__(self, bars, gaps=(), *, snapshots):
        self.bars, self.gaps, self.snapshots, self.revision, self.snapshot, self.queries = tuple(bars), tuple(gaps), snapshots, 1, None, []

    def put(self, bars, gaps=()):
        self.bars, self.gaps, self.revision = tuple(bars), tuple(gaps), self.revision + 1

    def market_series(self, query):
        self.queries.append(query)
        if query.offset == 0 and query.market_revision is None:
            self.snapshot = self.revision, self.bars, self.gaps
        if self.snapshots and query.offset:
            if self.snapshot is None or query.market_revision != self.snapshot[0]:
                raise DomainError('state_conflict', 'chart page revision changed')
            revision, bars, gaps = self.snapshot
        else:
            if query.market_revision is not None and query.market_revision != self.revision:
                raise DomainError('state_conflict', 'market changed; restart series read')
            revision, bars, gaps = self.revision, self.bars, self.gaps
        stop = query.offset + min(query.limit, self.PAGE_LIMIT)
        return MarketSeriesPage(
            query.instrument_id, query.period, bars[query.offset : stop], gaps, query.offset, len(bars), stop if stop < len(bars) else None, revision
        )


def scripted_bar(index, close=100):
    start = NOW + timedelta(minutes=index)
    return LiveBar(
        STOCK.instrument_id,
        start,
        start + timedelta(minutes=1),
        start.date(),
        'DAY',
        Decimal(close),
        Decimal(close + 3),
        Decimal(close - 1),
        Decimal(close),
        1,
        True,
    )


class ReaderFallbackTests(unittest.TestCase):
    """OPT-1 P11: each condition under which the tail does not line up must send the reader back to the whole series, on its own."""

    KEY = STOCK.instrument_id
    MODES = (('live engine', False), ('terminal engine', True))  # (label, snapshots): the reader's pinned_tail follows the engine

    def read(self, engine, cached, snapshots):
        page, bars, whole = read_series(engine, self.KEY, '1m', cached, pinned_tail=snapshots)
        self.assertEqual(repr(bars), repr(engine.bars))  # whatever path it took, the answer is the series the engine holds now
        return page, bars, whole

    def test_a_shift_inside_the_window_with_the_same_total_and_the_same_last_bar_reads_the_whole_series(self):
        for label, snapshots in self.MODES:
            with self.subTest(label):
                bars = [scripted_bar(index) for index in range(1, 701)]
                engine = ScriptedEngine(bars, snapshots=snapshots)
                cached = self.read(engine, None, snapshots)[:2]
                # One bar older than everything held arrives and one bar inside the re-read window is gone: the total and
                # the newest bar are what they were, only the content of the window moved.
                engine.put([scripted_bar(0, 177), *bars[:600], *bars[601:]])
                self.assertEqual((len(engine.bars), engine.bars[-1]), (len(bars), bars[-1]))
                self.assertTrue(self.read(engine, cached, snapshots)[2])

    def test_a_changed_gap_list_reads_the_whole_series(self):
        bars = [scripted_bar(index) for index in range(1, 701)]
        gap = DataGap(bars[5].start, bars[9].end)
        engine = ScriptedEngine(bars, (gap,), snapshots=False)  # the terminal engine reports no gaps
        cached = self.read(engine, None, False)[:2]
        recovered = list(bars)
        for index in range(5, 9):  # the gap is filled: old bars, far outside the window, now carry real prices
            recovered[index] = scripted_bar(index + 1, 150)
        engine.put(recovered, ())
        self.assertTrue(self.read(engine, cached, False)[2])

    def test_more_than_one_page_of_new_bars_reads_the_whole_series(self):
        for label, snapshots in self.MODES:
            with self.subTest(label):
                bars = [scripted_bar(index) for index in range(1, 701)]
                engine = ScriptedEngine(bars, snapshots=snapshots)
                cached = self.read(engine, None, snapshots)[:2]
                engine.put([*bars, *(scripted_bar(index) for index in range(701, 1101))])  # 400 new bars, more than a 300-bar page
                self.assertTrue(self.read(engine, cached, snapshots)[2])

    def test_a_series_that_lines_up_is_read_as_a_tail_in_one_or_two_calls(self):
        for label, snapshots in self.MODES:
            with self.subTest(label):
                bars = [scripted_bar(index) for index in range(1, 701)]
                engine = ScriptedEngine(bars, snapshots=snapshots)
                cached = self.read(engine, None, snapshots)[:2]
                engine.put([*bars[:-1], scripted_bar(700, 120), scripted_bar(701)])  # the forming bar changed and a new one began
                del engine.queries[:]
                self.assertFalse(self.read(engine, cached, snapshots)[2])
                self.assertEqual(len(engine.queries), 2 if snapshots else 1)


def day_bar(index, day, close=100):
    """A scripted bar: `index` minutes after NOW, in trade day number `day`."""
    bar = scripted_bar(index, close)
    return replace(bar, trade_date=NOW.date() + timedelta(days=day))


class ReadLatestTests(unittest.TestCase):
    """OPT-1 P11b: the page a chart that draws only the newest trade date reads, against the real engine and a scripted one."""

    KEY = simulator.INDEX_ID

    def old_last_page(self, engine):
        """The read the terminal made before: the first page, then the last page of the snapshot it took."""
        page = engine.market_series(MarketSeriesQuery(self.KEY, '1m'))
        if page.next_offset is not None:
            page = engine.market_series(MarketSeriesQuery(self.KEY, '1m', offset=max(0, page.total - len(page.bars)), market_revision=page.market_revision))
        return page

    def newest_day(self, page):
        latest = page.bars[-1].trade_date if page.bars else None
        return tuple(bar for bar in page.bars if bar.trade_date == latest)

    def scripted(self, bars, *, snapshots=True):
        engine = ScriptedEngine(bars, snapshots=snapshots)
        engine.PAGE_LIMIT = 4000  # the real page limit
        return engine

    def test_the_newest_trade_date_is_the_same_as_in_the_last_page_of_the_whole_read(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            feed = simulator.TerminalFeed(folder, index_days=16)
            try:
                self.assertIsNotNone(feed.service.series(MarketSeriesQuery(self.KEY, '1m')).next_offset)  # the case that needed a second page
                events = ('tick', 'tick', 'tick', 'backfill', 'tick', 'new day', 'tick', 'tick', 'backfill', 'tick')
                for number, event in enumerate(events * 4):
                    if event == 'tick':
                        feed.tick_index()
                    elif event == 'backfill':
                        feed.backfill_index_older()
                    else:
                        feed.tick_index(new_day=True)  # a later trade date begins
                    del feed.facade.queries[:]
                    page = read_latest(feed.facade, self.KEY, '1m')
                    with self.subTest(round=number, event=event):
                        self.assertEqual(repr(self.newest_day(page)), repr(self.newest_day(self.old_last_page(feed.facade))))
                        self.assertLessEqual(len(page.bars), 400)
                        head, tail = feed.facade.queries[:2]
                        self.assertEqual((head.offset, head.limit, head.market_revision), (0, 1, None))
                        self.assertEqual((tail.offset > 0, tail.market_revision is not None), (True, True))
            finally:
                feed.close()

    def test_a_series_no_longer_than_the_window_is_read_whole_from_its_first_page(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            feed = simulator.TerminalFeed(folder, index_days=1)
            try:
                page = read_latest(feed.facade, self.KEY, '1m')
                self.assertEqual(len(page.bars), 270)
                self.assertEqual(
                    [(query.offset, query.limit == 1, query.market_revision) for query in feed.facade.queries], [(0, True, None), (0, False, None)]
                )
                self.assertEqual(repr(page.bars), repr(feed.whole(self.KEY, '1m').bars))
            finally:
                feed.close()

    def test_a_newest_trade_date_that_may_start_before_the_window_reads_the_last_page_of_the_whole_read(self):
        bars = [day_bar(index, 0) for index in range(1000)]  # one trade date of 1,000 bars: longer than the 400-bar window
        for label, snapshots in (('terminal engine', True), ('live engine', False)):
            with self.subTest(label):
                engine = self.scripted(bars, snapshots=snapshots)
                self.assertEqual(repr(read_latest(engine, self.KEY, '1m').bars), repr(self.old_last_page(engine).bars))
                self.assertEqual(len(read_latest(engine, self.KEY, '1m').bars), 1000)

    def test_a_window_that_starts_on_an_earlier_date_is_enough(self):
        bars = [day_bar(index, index // 270) for index in range(1000)]  # 270 bars a day: the newest day starts well inside the window
        engine = self.scripted(bars)
        del engine.queries[:]
        page = read_latest(engine, self.KEY, '1m')
        self.assertEqual((len(page.bars), len(engine.queries)), (400, 2))
        self.assertEqual(repr(self.newest_day(page)), repr(self.newest_day(self.old_last_page(engine))))

    def test_an_error_other_than_state_conflict_at_the_tail_is_raised_without_another_read(self):
        engine = self.scripted([day_bar(index, index // 270) for index in range(1000)])

        class TailFails:
            """The first-page read works; the tail read fails with an error that is not a lost snapshot."""

            def __init__(self):
                self.queries = []

            def market_series(self, query):
                self.queries.append(query)
                if query.offset:
                    raise DomainError('capability_missing')
                return engine.market_series(query)

        failing = TailFails()
        with self.assertRaises(DomainError) as caught:
            read_latest(failing, self.KEY, '1m')
        self.assertEqual(caught.exception.code, 'capability_missing')
        self.assertEqual([(query.offset > 0, query.limit == 1) for query in failing.queries], [(False, True), (True, False)])  # no fallback read

    def test_a_window_that_runs_on_to_a_second_page_reads_the_last_page_of_the_whole_read(self):
        bars = [day_bar(index, index // 270) for index in range(1000)]
        engine = self.scripted(bars)
        engine.PAGE_LIMIT = 300  # an engine whose pages are smaller than the 400-bar window
        page = read_latest(engine, self.KEY, '1m')
        self.assertEqual(repr(page.bars), repr(self.old_last_page(engine).bars))
        self.assertEqual(page.bars[-1], bars[-1])  # still ends at the newest bar

    def test_a_refused_tail_falls_back_to_the_last_page_and_other_errors_are_not_swallowed(self):
        bars = [day_bar(index, index // 270) for index in range(1000)]
        engine = self.scripted(bars)

        class Racing:
            """Another reader takes a newer snapshot of the series right after this one's first-page read."""

            def __init__(self):
                self.queries = []

            def market_series(self, query):
                self.queries.append(query)
                page = engine.market_series(query)
                if query.limit == 1:
                    engine.put([*bars, day_bar(1000, 3)])
                    engine.market_series(MarketSeriesQuery(ReadLatestTests.KEY, '1m', limit=1))
                return page

        racing = Racing()
        page = read_latest(racing, self.KEY, '1m')
        self.assertEqual(repr(page.bars), repr(self.old_last_page(engine).bars))

        class Refusing:
            def market_series(self, query):
                raise DomainError('capability_missing')

        with self.assertRaises(DomainError) as caught:
            read_latest(Refusing(), self.KEY, '1m')
        self.assertEqual(caught.exception.code, 'capability_missing')


class _RecordingHistory:
    def __init__(self):
        self.events = []
        self.connected_calls = []
        self.reconnected_calls = []
        self.after_close_calls = []
        self.requests = []

    def connected(self, indices, watchlist, main=None):
        self.events.append('connected')
        self.connected_calls.append((indices, watchlist, main))

    def reconnected(self, instruments):
        self.events.append('reconnected')
        self.reconnected_calls.append(instruments)

    def disconnected(self):
        self.events.append('disconnected')

    def resume_if_new_day(self):
        pass

    def after_close(self, instruments, *, trading_day=True):
        self.events.append('after_close')
        self.after_close_calls.append((instruments, trading_day))

    def request(self, instrument, start, end, priority=0, *, force=False):
        self.events.append('request')
        self.requests.append((instrument, start, end, priority, force))

    def state(self):
        return type('State', (), {'history_error': (), 'usage': None})()


class BackgroundSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = KlineStore(Path(self.temp.name) / 'klines.sqlite3')
        self.session = Session()
        self.now = NOW
        self.history = _RecordingHistory()
        self.tmf = watch_future('TMFR1')
        self.service = MarketTerminalService(
            self.store,
            self.history,
            self.session,
            lambda: (*FIXED_INDICES, STOCK, OTHER, self.tmf),
            now=lambda: self.now,
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _connect(self):
        self.session.connected = True
        self.service.connected()

    def test_first_connect_requests_365_days_for_background_without_subscribing_or_watchlisting(self):
        self.service.keep_synced((self.tmf,))
        self._connect()
        self.assertNotIn(self.tmf.instrument_id, self.session.subscribed)
        self.assertNotIn(self.tmf.instrument_id, self.service.watchlist)
        self.assertNotIn(self.tmf.instrument_id, [view.instrument_id for view in self.service.views()])
        self.assertEqual(self.history.events, ['connected', 'request'])
        (instrument, start, end, priority, force) = self.history.requests[0]
        self.assertEqual(instrument, self.tmf)
        self.assertEqual(end, self.now.astimezone(timezone.utc).replace(second=0, microsecond=0))
        self.assertEqual(end - start, timedelta(days=365))
        self.assertGreater(priority, 25)
        self.assertFalse(force)

    def test_reconnect_passes_background_merged_and_deduplicated_with_subscriptions(self):
        self.service.keep_synced((self.tmf,))
        self._connect()
        self.history.requests.clear()
        self.service.disconnected()
        self.service.connected()
        self.assertEqual(self.history.requests, [])
        self.assertEqual(len(self.history.reconnected_calls), 1)
        reconnected = self.history.reconnected_calls[0]
        self.assertEqual([item.instrument_id for item in reconnected], [*(item.instrument_id for item in FIXED_INDICES), self.tmf.instrument_id])

        # When the background instrument is also watchlisted, it must appear only once in reconnected().
        self.service.watchlist = (self.tmf.instrument_id,)
        self.service.disconnected()
        self.service.connected()
        self.assertEqual(self.history.requests, [])
        reconnected_dedup = self.history.reconnected_calls[1]
        self.assertEqual([item.instrument_id for item in reconnected_dedup].count(self.tmf.instrument_id), 1)

    def test_after_close_backfills_background_once_per_day_0845_to_1346_forced(self):
        self.service.keep_synced((self.tmf,))
        self._connect()
        self.history.requests.clear()
        self.history.events.clear()

        # Friday 2026-10-30 13:50 Taipei with a Friday tick so trading_day is True.
        friday = date(2026, 10, 30)
        self.now = datetime(2026, 10, 30, 13, 50, tzinfo=TAIPEI).astimezone(timezone.utc)
        self.session.pending = [Tick(FIXED_INDICES[0].instrument_id, Decimal('22000'), 1, self.now, self.now, friday)]
        self.service.poll()
        self.assertEqual(self.history.events, ['after_close', 'request'])
        self.assertEqual(len(self.history.requests), 1)
        instrument, start, end, priority, force = self.history.requests[0]
        self.assertEqual(instrument, self.tmf)
        self.assertEqual(start, datetime(2026, 10, 30, 8, 45, tzinfo=TAIPEI))
        self.assertEqual(end, datetime(2026, 10, 30, 13, 46, tzinfo=TAIPEI))
        self.assertGreater(priority, 25)
        self.assertTrue(force)

        # Polling again later the same trading day does not issue a second backfill.
        self.now = datetime(2026, 10, 30, 14, 10, tzinfo=TAIPEI).astimezone(timezone.utc)
        self.service.poll()
        self.assertEqual(len(self.history.requests), 1)

        # Next trading day (Monday 2026-11-02 13:50 Taipei) backfills once for Monday.
        monday = date(2026, 11, 2)
        self.now = datetime(2026, 11, 2, 13, 50, tzinfo=TAIPEI).astimezone(timezone.utc)
        self.session.pending = [Tick(FIXED_INDICES[0].instrument_id, Decimal('22100'), 1, self.now, self.now, monday)]
        self.service.poll()
        self.assertEqual(len(self.history.requests), 2)
        self.assertEqual(self.history.requests[1][1], datetime(2026, 11, 2, 8, 45, tzinfo=TAIPEI))
        self.assertEqual(self.history.requests[1][2], datetime(2026, 11, 2, 13, 46, tzinfo=TAIPEI))
        self.assertTrue(self.history.requests[1][4])

    def test_after_close_skips_before_1350_on_weekends_and_on_non_trading_days(self):
        self.service.keep_synced((self.tmf,))
        self._connect()
        self.history.requests.clear()

        # Before 13:50 Taipei on a trading weekday -> no background backfill.
        friday = date(2026, 10, 30)
        self.now = datetime(2026, 10, 30, 13, 49, tzinfo=TAIPEI).astimezone(timezone.utc)
        self.session.pending = [Tick(FIXED_INDICES[0].instrument_id, Decimal('22000'), 1, self.now, self.now, friday)]
        self.service.poll()
        self.assertEqual(self.history.requests, [])

        # Weekend (Saturday & Sunday) after 13:50 -> no background backfill even if a tick carries that date.
        for day in (date(2026, 10, 31), date(2026, 11, 1)):
            self.now = datetime(day.year, day.month, day.day, 14, 0, tzinfo=TAIPEI).astimezone(timezone.utc)
            self.session.pending = [Tick(FIXED_INDICES[0].instrument_id, Decimal('22000'), 1, self.now, self.now, day)]
            self.service.poll()
            self.assertEqual(self.history.requests, [])

        # Weekday after 13:50 with trading_day=False (no ticks or stored bars for today, e.g. holiday) -> no backfill.
        self.now = datetime(2026, 11, 3, 14, 0, tzinfo=TAIPEI).astimezone(timezone.utc)
        self.service.poll()
        self.assertEqual(self.history.requests, [])
        self.assertEqual(self.history.after_close_calls[-1][1], False)

    def test_without_keep_synced_behavior_is_unchanged(self):
        self.assertEqual(self.service.background, ())
        self._connect()
        self.assertEqual(self.history.events, ['connected'])
        self.assertEqual(self.history.requests, [])

        self.service.disconnected()
        self.service.connected()
        self.assertEqual(self.history.reconnected_calls[-1], tuple(self.service.subscriptions.values()))

        friday = date(2026, 10, 30)
        self.now = datetime(2026, 10, 30, 14, 0, tzinfo=TAIPEI).astimezone(timezone.utc)
        self.session.pending = [Tick(FIXED_INDICES[0].instrument_id, Decimal('22000'), 1, self.now, self.now, friday)]
        self.service.poll()
        self.assertEqual(self.history.requests, [])
        self.assertEqual(self.history.after_close_calls[-1][1], True)


if __name__ == '__main__':
    unittest.main()
