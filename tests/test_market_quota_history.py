"""K-line history and the broker's daily traffic: pauses end by themselves, optional downloads give way."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import history_sync
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.stock_screener import SCREENER_PRIORITY
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage

TAIPEI = timezone(timedelta(hours=8))
LIMIT = 500 * 1024 * 1024
OPEN = datetime(2026, 12, 24, 10, 0, tzinfo=TAIPEI)  # a Thursday, in session


def stock(code):
    return WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, 'N' + code, '24')


class HistoryResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = KlineStore(Path(self.temp.name) / 'klines.sqlite3')
        self.addCleanup(self.store.close)
        self.now, self.elapsed, self.usage, self.usages, self.calls = OPEN.replace(hour=7, minute=39), 0.0, HistoryUsage(LIMIT, LIMIT), 0, []
        self.sync = HistorySync(self.store, self, now=lambda: self.now, clock=lambda: self.elapsed, autostart=False)
        self.addCleanup(self.sync.close)
        self._usage = self.usage

        def usage():
            self.usages += 1
            return self._usage

        self.usage = usage

    def history(self, instrument, start, end):
        self.calls.append(instrument.code)
        return ()

    def pass_time(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds
        self.sync.resume_if_new_day()

    def test_a_pause_before_eight_resumes_at_the_reset_of_the_same_date(self):
        self.sync.request(stock('2330'), self.now - timedelta(days=1), self.now)
        self.assertTrue(self.sync.run_next())
        self.assertTrue(self.sync.state().paused)
        self._usage = HistoryUsage(0, LIMIT)
        self.now, self.elapsed = OPEN.replace(hour=8), self.elapsed + 60
        self.sync.resume_if_new_day()
        self.assertTrue(self.sync.run_next())
        self.assertEqual((self.calls, self.sync.state().paused, self.sync.state().history_error), (['2330'], False, ()))

    def test_a_late_reset_is_found_by_a_slow_recheck(self):
        self.now = OPEN.replace(hour=8)
        self.sync.request(stock('2330'), self.now - timedelta(days=1), self.now)
        self.sync.run_next()
        self._usage = HistoryUsage(0, LIMIT)
        self.pass_time(60)
        self.assertTrue(self.sync.state().paused)
        self.pass_time(600)
        self.assertFalse(self.sync.state().paused)

    def test_a_lost_connection_is_not_resumed_by_the_quota_recheck(self):
        self.sync.request(stock('2330'), self.now - timedelta(days=1), self.now)
        self.sync.run_next()
        self.sync.disconnected()
        self.pass_time(3600)
        self.assertTrue(self.sync.state().paused)

    def attach_budget(self):
        self.sync.budget = TrafficBudget(lambda: self.now, lambda: 1998)

    def run_all(self):
        while self.sync.run_next():
            pass

    def bars(self, instrument, start, end):
        self.calls.append(instrument.code)
        price = Decimal(100)
        return (LiveBar(instrument.instrument_id, start, start + timedelta(minutes=1), start.date(), 'DAY', price, price, price, price, 1, final=True),)

    def test_an_empty_answer_counts_as_fetched_only_after_a_later_answer_with_data(self):
        self.now = OPEN.replace(hour=14)
        self._usage = None  # nothing says that the allowance is gone
        self.attach_budget()
        start = self.now - timedelta(days=1)
        self.sync.request(stock('1101'), start, self.now)
        self.run_all()
        self.assertEqual(self.store.missing_ranges('TWSE:1101', start, self.now), ((start, self.now),))
        self.history = self.bars
        self.now += timedelta(minutes=1)
        self.sync.request(stock('2330'), start, self.now)
        self.run_all()
        self.assertEqual(self.store.missing_ranges('TWSE:1101', start, self.now - timedelta(minutes=1)), ())

    def test_an_earlier_answer_with_data_proves_nothing_and_every_reading_reaches_the_shared_tally(self):
        self.now, self._usage = OPEN.replace(hour=14), HistoryUsage(120_000_000, 500_000_000)
        self.attach_budget()
        answers, self.history = self.history, self.bars
        start = self.now - timedelta(days=1)
        self.sync.request(stock('2330'), start, self.now)
        self.run_all()
        self.assertGreaterEqual(self.sync.budget.used(), 120_000_000)
        self.history = answers
        self.now += timedelta(minutes=1)
        self.sync.request(stock('1101'), start, self.now)
        self.run_all()
        self.assertEqual(self.store.missing_ranges('TWSE:1101', start, self.now), ((start, self.now),))

    def test_an_empty_answer_nothing_proved_real_is_asked_for_again_after_the_reset(self):
        self.now = OPEN.replace(hour=14)
        self._usage = HistoryUsage(0, LIMIT)  # a stuck reading
        self.attach_budget()
        start, end = self.now - timedelta(days=1), self.now
        self.sync.request(stock('1101'), start, end)
        self.run_all()
        self.history = self.bars
        self.now = OPEN.replace(hour=8) + timedelta(days=1)
        self.sync.resume_if_new_day()
        self.run_all()
        self.assertEqual(self.calls, ['1101', '1101'])
        self.assertEqual(self.store.missing_ranges('TWSE:1101', start, end), ())

    def test_optional_downloads_wait_while_needed_history_goes_on(self):
        self.now, self._usage = OPEN, HistoryUsage(200_000_000, 500_000_000)
        self.attach_budget()
        self.sync.budget.observe(self._usage)
        self.history = self.bars
        start = self.now - timedelta(days=1)
        for code in ('1101', '1102', '1103'):
            self.sync.request(stock(code), start, self.now, SCREENER_PRIORITY)
        self.run_all()
        self.assertEqual((self.calls, self.usages), ([], 0))
        self.assertTrue(self.sync.state().optional_held)
        self.assertTrue(self.sync.is_backfilling('TWSE:1101'))
        self.sync.request(stock('2330'), start, self.now, 2)
        self.run_all()
        self.assertEqual(self.calls, ['2330'])
        self.pass_time(4 * 3600)  # after the close the same reading leaves room
        self.run_all()
        self.assertEqual(sorted(self.calls), ['1101', '1102', '1103', '2330'])
        self.assertFalse(self.sync.state().optional_held)

    def test_without_a_reading_downloads_are_measured_against_the_smallest_tier(self):
        self.now, self._usage = OPEN.replace(hour=14), None
        self.attach_budget()
        self.sync.budget.spent(rows=1998 * 450, answered=True)  # some 405 MB by our own tally
        self.sync.request(stock('1101'), self.now - timedelta(days=1), self.now, SCREENER_PRIORITY)
        self.run_all()
        self.assertEqual(self.calls, [])

    def test_the_years_behind_a_chart_leave_room_for_the_bars_of_today(self):
        self.now, self._usage = OPEN.replace(hour=14), HistoryUsage(435_000_000, 500_000_000)
        self.attach_budget()
        self.sync.budget.observe(self._usage)
        self.history = self.bars
        self.sync.request(stock('1101'), self.now - timedelta(days=365), self.now, 0)
        self.sync.request(stock('2330'), OPEN, self.now, 5)
        self.run_all()
        self.assertEqual(self.calls, ['2330'])
        self.assertEqual(self.sync.state().history_error, (('TWSE:1101', 'history_quota_low'),))
        self.assertTrue(self.sync.is_backfilling('TWSE:1101'))
        self.now, self.elapsed, self._usage = OPEN.replace(hour=8) + timedelta(days=1), 61.0, HistoryUsage(0, 500_000_000)
        self.sync.run_next()
        self.assertEqual(self.calls[1], '1101')

    def test_queries_of_the_session_are_counted_wherever_they_come_from(self):
        self.now, self._usage = OPEN, HistoryUsage(0, 500_000_000)
        self.attach_budget()
        self.history = self.bars
        self.sync.wait = self.pass_time  # the limit per ten seconds
        for _ in range(129):
            self.sync.reserve_query()  # the minute research shares this
        self.sync.reserve_rate()  # a snapshot is no K-line query
        start = self.now - timedelta(days=1)
        for code in ('1101', '1102'):
            self.sync.request(stock(code), start, self.now, SCREENER_PRIORITY)
        self.run_all()
        self.assertEqual((self.calls, self.sync.budget.tally.queries), (['1101'], 130))

    def test_nothing_lifts_a_pause_while_the_connection_is_lost(self):
        self.sync.request(stock('2330'), self.now - timedelta(days=1), self.now)
        self.sync.disconnected()
        self.sync.resume()  # the retry button
        self.pass_time(3600)
        self.assertTrue(self.sync.state().paused)
        self.sync.reconnected(())
        self.assertFalse(self.sync.state().paused)

    def test_the_background_worker_takes_up_held_downloads_by_itself(self):
        self.now, self._usage = OPEN, HistoryUsage(200_000_000, 500_000_000)
        with closing(KlineStore(Path(self.temp.name) / 'held.sqlite3')) as store, patch.object(history_sync, 'HOLD_RECHECK', 0.2):
            sync = HistorySync(store, self, now=lambda: self.now)
            sync.budget = TrafficBudget(lambda: self.now, lambda: 1998)
            sync.budget.observe(self._usage)
            try:
                sync.request(stock('1101'), self.now - timedelta(days=1), self.now, SCREENER_PRIORITY)
                self.wait_for(lambda: sync.state().optional_held)
                self.now = OPEN.replace(hour=14)
                self.wait_for(lambda: self.calls)
            finally:
                sync.close()
        self.assertEqual(self.calls, ['1101'])

    def test_the_background_worker_wakes_by_itself_after_a_quota_pause(self):
        with closing(KlineStore(Path(self.temp.name) / 'worker.sqlite3')) as store, patch.object(history_sync, 'QUOTA_RECHECK', 0.1):
            sync = HistorySync(store, self, now=lambda: self.now)
            try:
                sync.request(stock('2330'), self.now - timedelta(days=1), self.now)
                self.wait_for(lambda: sync.state().paused)
                self._usage = HistoryUsage(0, LIMIT)
                self.wait_for(lambda: self.calls)
            finally:
                sync.close()
        self.assertEqual(self.calls, ['2330'])

    def wait_for(self, condition):
        until = monotonic() + 5
        while not condition() and monotonic() < until:
            sleep(0.01)
        self.assertTrue(condition())


if __name__ == '__main__':
    unittest.main()
