"""Fake-only scheduling, coverage, quota, reconnect and history identity tests."""

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from threading import Event, Thread, get_ident
import tempfile
from time import sleep
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.history_sync import RETRY_DELAYS, HistorySettings, HistorySync
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage

NOW = datetime(2026, 10, 30, 6, tzinfo=timezone.utc)
STOCK = WatchInstrument('TWSE:2330', WatchKind.STOCK, 'TSE', '2330', 'TSMC')
OTHER = WatchInstrument('TWSE:2317', WatchKind.STOCK, 'TSE', '2317', 'Hon Hai')
INDEX = WatchInstrument('INDEX:IX0001', WatchKind.INDEX, 'INDEX', 'IX0001', 'TAIEX')


def bar(instrument, start):
    price = Decimal('123.456789')
    return LiveBar(instrument.instrument_id, start, start + timedelta(minutes=1), start.date(), 'REGULAR', price, price, price, price, 1, final=True)


class FakeSession:
    def __init__(self):
        self.calls = []
        self.quota = HistoryUsage(0, 500 * 1024 * 1024)
        self.error = None
        self.refused = {}
        self.empty = True
        self.called = Event()
        self.thread_id = None

    def usage(self):
        if self.quota == 'error':
            raise RuntimeError('secret-key-must-not-leak')
        return self.quota

    def history(self, instrument, start, end):
        self.thread_id = get_ident()
        self.calls.append((instrument, start, end))
        self.called.set()
        if self.error:
            raise self.error
        if instrument.instrument_id in self.refused:
            raise self.refused[instrument.instrument_id]
        return () if self.empty else (bar(instrument, start),)


class HistorySyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = KlineStore(Path(self.temp.name) / 'klines.sqlite3')
        self.session = FakeSession()
        self.now = NOW
        self.elapsed = 0.0
        self.waits = []
        self.sync = HistorySync(self.store, self.session, now=lambda: self.now, clock=lambda: self.elapsed, wait=self.wait, autostart=False)

    def tearDown(self):
        self.sync.close()
        self.store.close()
        self.temp.cleanup()

    def wait(self, seconds):
        self.waits.append(seconds)
        self.elapsed += seconds

    def drain(self):
        count = 0
        while self.sync.run_next():
            count += 1
            self.assertLess(count, 100)

    def test_29_day_chunk_boundaries_cross_month_and_empty_holiday_coverage(self):
        start = datetime(2026, 8, 1, tzinfo=timezone.utc)
        self.sync.request(STOCK, start, start + timedelta(days=60))
        self.drain()
        self.assertEqual([(b - a).days for _, a, b in self.session.calls], [29, 29, 2])
        self.assertEqual(self.session.calls[0][2], self.session.calls[1][1])
        self.sync.request(STOCK, start, start + timedelta(days=60))
        self.drain()
        self.assertEqual(len(self.session.calls), 3)

    def test_empty_watchlist_fetches_indices_only_then_add_fetches_year(self):
        self.sync.connected((INDEX,), ())
        self.drain()
        self.assertTrue(all(item[0] == INDEX for item in self.session.calls))
        self.session.calls.clear()
        self.sync.watch_added(STOCK)
        self.drain()
        self.assertEqual(self.session.calls[0][1], NOW - timedelta(days=365))
        self.assertEqual(self.session.calls[-1][2], NOW)
        self.assertTrue(all(item[0] == STOCK for item in self.session.calls))

    def test_browse_gets_60_days_then_daily_extends_to_year_only_missing(self):
        self.sync.browse(STOCK)
        self.drain()
        self.assertEqual(self.session.calls[0][1], NOW - timedelta(days=60))
        self.session.calls.clear()
        self.sync.browse(STOCK, '1d')
        self.drain()
        self.assertEqual(self.session.calls[0][1], NOW - timedelta(days=365))
        self.assertEqual(self.session.calls[-1][2], NOW - timedelta(days=60))

    def test_priority_and_duplicate_queue_merging(self):
        self.sync.watch_added(OTHER)
        self.sync.watch_added(STOCK)
        self.sync.browse(STOCK, '1d')
        self.sync.connected((INDEX,), ())
        self.assertEqual(self.sync.state().pending, 3)
        self.drain()
        order = []
        for instrument, _, _ in self.session.calls:
            if instrument not in order:
                order.append(instrument)
        self.assertEqual(order, [STOCK, OTHER, INDEX])

    def test_quota_pause_retains_work_and_resume_continues(self):
        self.session.quota = HistoryUsage(96, 100)
        self.sync.browse(STOCK)
        self.sync.run_next()
        state = self.sync.state()
        self.assertTrue(state.paused)
        self.assertEqual(state.pending, 1)
        self.assertEqual(dict(state.history_error)[STOCK.instrument_id], 'history_quota_low')
        self.assertEqual(self.session.calls, [])
        self.session.quota = HistoryUsage(10, 100)
        self.sync.resume()
        self.drain()
        self.assertFalse(self.sync.state().paused)
        self.assertEqual(self.sync.state().history_error, ())
        self.assertEqual(len(self.session.calls), 3)

    def test_unknown_usage_proceeds_and_exposes_unknown(self):
        self.session.quota = 'error'
        self.sync.browse(STOCK)
        self.drain()
        self.assertFalse(self.sync.state().quota_known)
        self.assertEqual(len(self.session.calls), 3)

    def test_disconnect_recovery_only_fetches_uncovered_gap(self):
        self.sync.browse(STOCK)
        self.drain()
        self.session.calls.clear()
        self.sync.disconnected()
        self.now += timedelta(hours=2)
        self.sync.reconnected((STOCK,))
        self.drain()
        self.assertEqual(self.session.calls, [(STOCK, NOW, self.now)])

    def test_after_close_refresh_overrides_live_once_and_not_during_intraday(self):
        start = NOW.replace(hour=1)
        self.store.upsert((bar(STOCK, start),), source='LIVE_TICKS')
        self.store.mark_coverage(STOCK.instrument_id, start, NOW)
        self.sync.after_close((STOCK,))
        self.sync.after_close((STOCK,))
        self.drain()
        self.assertEqual(len(self.session.calls), 1)
        self.assertEqual(self.session.calls[0][1], start)
        self.now = NOW.replace(hour=3)
        self.sync.request(STOCK, start, self.now, force=True)
        self.drain()
        self.assertEqual(len(self.session.calls), 1)

    def test_per_day_persisted_bar_cap_pauses_and_resets_next_day(self):
        self.store.record_queried_bars(NOW.date(), 3_000_000)
        self.sync.browse(STOCK)
        self.sync.run_next()
        self.assertTrue(self.sync.state().paused)
        self.now += timedelta(days=1)
        self.sync.resume()
        self.drain()
        self.assertEqual(len(self.session.calls), 3)

    def test_next_trading_date_automatically_rearms_paused_history(self):
        self.store.record_queried_bars(NOW.date(), 3_000_000)
        self.sync.browse(STOCK)
        self.sync.run_next()
        self.assertTrue(self.sync.state().paused)
        self.now += timedelta(days=1)
        self.sync.resume_if_new_day()
        self.assertFalse(self.sync.state().paused)
        self.drain()
        self.assertEqual(len(self.session.calls), 3)

    def drain_with_retries(self):
        self.drain()
        while (delay := self.sync.next_retry_in()) is not None:
            self.elapsed += delay
            self.drain()

    def test_sdk_failure_retains_only_code_and_does_not_claim_coverage(self):
        self.session.error = RuntimeError('secret-key-must-not-leak')
        self.sync.browse(STOCK)
        self.drain_with_retries()
        self.assertEqual(dict(self.sync.state().history_error)[STOCK.instrument_id], 'history_query_failed')
        self.assertNotIn('secret', repr(self.sync.state()))
        self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, NOW - timedelta(days=60), NOW), ((NOW - timedelta(days=60), NOW),))

    def test_failed_query_is_retried_after_backoff_without_showing_an_error(self):
        self.session.error = DomainError('history_query_failed')
        self.sync.request(STOCK, NOW - timedelta(minutes=10), NOW)
        self.drain()
        self.assertEqual(len(self.session.calls), 1)
        self.assertEqual(self.sync.state().history_error, ())
        self.assertTrue(self.sync.is_backfilling(STOCK.instrument_id))
        self.assertEqual(self.sync.next_retry_in(), RETRY_DELAYS[0])
        self.elapsed += RETRY_DELAYS[0] - 1
        self.drain()
        self.assertEqual(len(self.session.calls), 1)  # not before its delay
        self.session.error = None
        self.elapsed += 1
        self.drain()
        self.assertEqual(len(self.session.calls), 2)
        self.assertEqual(self.sync.state().history_error, ())
        self.assertFalse(self.sync.is_backfilling(STOCK.instrument_id))
        self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, NOW - timedelta(minutes=10), NOW), ())
        self.assertIsNone(self.sync.next_retry_in())

    def test_error_is_shown_only_after_every_backoff_retry_failed(self):
        self.session.error = DomainError('history_query_failed')
        self.sync.request(STOCK, NOW - timedelta(minutes=10), NOW)
        self.drain_with_retries()
        self.assertEqual(len(self.session.calls), 1 + len(RETRY_DELAYS))
        self.assertEqual(dict(self.sync.state().history_error), {STOCK.instrument_id: 'history_query_failed'})
        self.assertFalse(self.sync.is_backfilling(STOCK.instrument_id))
        self.session.error = None
        self.sync.refresh(STOCK)  # the retry button starts a fresh set of attempts at once
        self.drain()
        self.assertEqual(self.sync.state().history_error, ())

    def test_a_locked_store_is_retried_with_backoff_and_shown_only_while_it_stays_locked(self):
        self.store._db.execute('PRAGMA busy_timeout=0')  # the real two-second wait would only slow the test
        window = NOW - timedelta(minutes=10), NOW
        with closing(sqlite3.connect(self.store.path, isolation_level=None)) as other:
            other.execute('BEGIN IMMEDIATE')
            self.sync.request(STOCK, *window)
            self.drain()
            self.assertEqual(self.sync.state().history_error, ())
            self.assertEqual(self.sync.next_retry_in(), RETRY_DELAYS[0])
            self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, *window), (window,))  # nothing is claimed as covered
            self.drain_with_retries()
            self.assertEqual(dict(self.sync.state().history_error), {STOCK.instrument_id: 'history_query_failed'})
            self.assertFalse(self.sync.is_backfilling(STOCK.instrument_id))
            other.execute('ROLLBACK')
        self.sync.refresh(STOCK)
        self.drain()
        self.assertEqual(self.sync.state().history_error, ())
        self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, *window), ())

    def test_a_failure_in_any_store_write_is_retried_and_claims_no_coverage(self):
        window = NOW - timedelta(minutes=10), NOW

        class FullDisk:
            def __init__(self, database, statement):
                self.database, self.statement = database, statement

            def __getattr__(self, name):
                return getattr(self.database, name)

            def __enter__(self):
                return self.database.__enter__()

            def __exit__(self, *args):
                return self.database.__exit__(*args)

            def execute(self, sql, *args):
                self.refuse(sql)
                return self.database.execute(sql, *args)

            def executemany(self, sql, *args):
                self.refuse(sql)
                return self.database.executemany(sql, *args)

            def refuse(self, sql):
                if self.statement in sql:
                    raise sqlite3.OperationalError('database or disk is full')

        for statement in ('INSERT INTO bars_1m', 'INSERT INTO coverage'):
            with self.subTest(statement=statement):
                database, self.store._db = self.store._db, FullDisk(self.store._db, statement)
                try:
                    self.sync.request(STOCK, *window)
                    self.drain()
                    self.assertEqual(self.sync.next_retry_in(), RETRY_DELAYS[0])
                    self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, *window), (window,))
                finally:
                    self.store._db = database
                self.sync._deferred.clear()
                self.sync._attempts.clear()

    def test_a_repeating_unexpected_failure_cannot_spin(self):
        self.sync.close()
        steps = []

        def fail():
            steps.append(None)
            raise KeyError('fixture')

        with (
            patch('quantlab.trading.application.history_sync.UNEXPECTED_FAILURE_PAUSE', 0.2),
            self.assertLogs('quantlab.trading.application.history_sync', 'WARNING'),
        ):
            self.sync = HistorySync(self.store, self.session, now=lambda: NOW, autostart=False)
            self.sync._wait_for_request = lambda: None
            self.sync.run_next = fail
            worker = Thread(target=self.sync._work, daemon=True)
            worker.start()
            sleep(0.5)
            self.sync._stopped.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(1 <= len(steps) <= 4, len(steps))

    def test_background_worker_survives_an_unexpected_failure_shows_it_and_serves_the_next_request(self):
        self.sync.close()
        self.session.refused[STOCK.instrument_id] = KeyError('secret-key-must-not-leak')
        completed = Event()
        with self.assertLogs('quantlab.trading.application.history_sync', 'WARNING') as logs:
            self.sync = HistorySync(self.store, self.session, now=lambda: NOW)
            self.sync.on_complete = lambda instrument_id: completed.set()
            self.sync.request(STOCK, NOW - timedelta(minutes=10), NOW, 0)
            self.sync.request(OTHER, NOW - timedelta(minutes=10), NOW, 1)
            self.assertTrue(completed.wait(5), 'the request after the failed one was never served')
        self.assertEqual(dict(self.sync.state().history_error), {STOCK.instrument_id: 'history_query_failed'})
        self.assertFalse(self.sync.is_backfilling(STOCK.instrument_id))
        self.assertEqual(self.store.missing_ranges(OTHER.instrument_id, NOW - timedelta(minutes=10), NOW), ())
        self.assertIn('KeyError', logs.output[0])
        self.assertNotIn('secret', repr((logs.output, self.sync.state())))
        # The retry button serves the failed range again on the same thread.
        self.session.refused.clear()
        completed.clear()
        self.sync.refresh(STOCK)
        self.assertTrue(completed.wait(5))
        self.assertEqual(self.sync.state().history_error, ())

    def test_lost_connection_is_not_retried_by_backoff(self):
        self.session.error = DomainError('market_data_not_connected')
        self.sync.request(STOCK, NOW - timedelta(minutes=10), NOW)
        self.drain()
        self.assertIsNone(self.sync.next_retry_in())
        self.assertEqual(dict(self.sync.state().history_error), {STOCK.instrument_id: 'market_data_not_connected'})

    def test_retry_button_and_removal_cancel_a_waiting_backoff(self):
        self.session.error = DomainError('history_query_failed')
        self.sync.request(STOCK, NOW - timedelta(minutes=10), NOW)
        self.drain()
        self.session.error = None
        self.sync.refresh(STOCK)
        self.drain()
        self.assertIsNone(self.sync.next_retry_in())
        self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, NOW - timedelta(minutes=10), NOW), ())
        self.session.error = DomainError('history_query_failed')
        self.sync.request(OTHER, NOW - timedelta(minutes=10), NOW)
        self.drain()
        self.assertTrue(self.sync.watch_removed(OTHER.instrument_id))
        self.assertIsNone(self.sync.next_retry_in())
        self.assertFalse(self.sync.is_backfilling(OTHER.instrument_id))

    def test_retry_retains_failed_after_close_force_even_with_existing_coverage(self):
        start = NOW.replace(hour=1)
        self.store.mark_coverage(STOCK.instrument_id, start, NOW)
        self.session.error = RuntimeError('fixture sdk unavailable')
        self.sync.after_close((STOCK,))
        self.drain()
        self.assertEqual(len(self.session.calls), 1)
        self.session.error = None
        self.sync.refresh(STOCK)
        self.drain()
        self.assertGreaterEqual(len(self.session.calls), 2)
        self.assertEqual(self.session.calls[1][1], start)
        self.assertEqual(self.session.calls[1][2], start.replace(hour=5, minute=31))
        self.assertEqual(self.sync.state().history_error, ())

    def test_rate_limiter_never_starts_more_than_40_queries_per_10_seconds(self):
        self.sync.settings = HistorySettings(chunk_days=1)
        self.sync.request(STOCK, NOW - timedelta(days=45), NOW)
        self.drain()
        self.assertEqual(len(self.session.calls), 45)
        self.assertEqual(self.waits, [10.0])

    def test_the_queries_of_all_workers_leave_room_for_the_quotes_of_the_engine(self):
        moments, clock = [], [0.0]
        self.sync.clock = lambda: clock[0]
        self.sync.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        for _ in range(100):
            self.sync.reserve_rate()
            moments.append(clock[0])
        engine = 21  # a round every half second, both ends of the ten seconds counted
        self.assertLessEqual(max(sum(start <= moment < start + 10 for moment in moments) for start in moments) + engine, 50)

    def test_successful_sparse_bars_persist_without_synthesizing_minutes(self):
        self.session.empty = False
        self.sync.request(STOCK, NOW - timedelta(minutes=10), NOW)
        self.drain()
        self.assertEqual(len(self.store.read(STOCK.instrument_id, NOW - timedelta(minutes=10), NOW)), 1)
        self.assertEqual(self.store.queried_bars(NOW.date()), 1)
        self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, NOW - timedelta(minutes=10), NOW), ())

    def test_removed_watch_is_not_updated_and_existing_data_retained(self):
        self.store.upsert((bar(STOCK, NOW - timedelta(minutes=1)),))
        self.sync.watch_added(STOCK)
        self.sync.watch_removed(STOCK.instrument_id)
        self.drain()
        self.assertEqual(self.session.calls, [])
        self.assertIsNotNone(self.store.last_bar(STOCK.instrument_id))

    def test_remove_watch_during_inflight_query_cancels_remaining_chunks_and_publication(self):
        self.session.empty = False
        original = self.session.history

        def history(instrument, start, end):
            result = original(instrument, start, end)
            self.sync.watch_removed(instrument.instrument_id)
            return result

        self.session.history = history
        self.sync.watch_added(STOCK)
        self.drain()
        self.assertEqual(len(self.session.calls), 1)
        self.assertIsNone(self.store.last_bar(STOCK.instrument_id))
        self.assertEqual(self.store.queried_bars(NOW.date()), 1)
        self.assertEqual(self.store.missing_ranges(STOCK.instrument_id, NOW - timedelta(days=365), NOW), ((NOW - timedelta(days=365), NOW),))

    def test_default_background_worker_issues_io_off_ui_thread(self):
        self.sync.close()
        self.sync = HistorySync(self.store, self.session, now=lambda: NOW)
        self.sync.request(STOCK, NOW - timedelta(minutes=1), NOW)
        self.assertTrue(self.session.called.wait(2))
        self.sync.close()
        self.assertNotEqual(self.session.thread_id, get_ident())

    def test_invalid_settings_rejected(self):
        for values in (
            {'chunk_days': 30},
            {'minute_lookback_days': 366},
            {'quota_reserve_ratio': Decimal('1')},
            {'daily_bar_limit': 0},
            {'earliest': date(2019, 1, 1)},
        ):
            with self.subTest(values=values), self.assertRaises(DomainError):
                HistorySettings(**values)


if __name__ == '__main__':
    unittest.main()
