"""K-line history and the broker's daily traffic: pauses end by themselves, optional downloads give way."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import history_sync
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.stock_screener import SCREENER_PRIORITY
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

    def test_an_empty_answer_of_an_exhausted_quota_is_not_marked_as_covered(self):
        self._usage = HistoryUsage(0, LIMIT)

        def history(instrument, start, end):
            self._usage = HistoryUsage(LIMIT, LIMIT)
            return ()

        self.history = history
        start = self.now - timedelta(days=1)
        self.sync.request(stock('2330'), start, self.now)
        self.sync.run_next()
        self.assertTrue(self.sync.state().paused)
        self.assertEqual(self.store.missing_ranges('TWSE:2330', start, self.now), ((start, self.now),))

    def test_optional_downloads_wait_while_needed_history_goes_on(self):
        self._usage, allowed = HistoryUsage(0, LIMIT), []
        self.sync.optional_allowed = lambda usage: bool(allowed)
        start = self.now - timedelta(days=1)
        for code in ('1101', '1102', '1103'):
            self.sync.request(stock(code), start, self.now, SCREENER_PRIORITY)
        while self.sync.run_next():
            pass
        self.assertEqual((self.calls, self.usages), ([], 1))  # one look at the usage holds the whole group
        self.assertTrue(self.sync.state().optional_held)
        self.assertTrue(self.sync.is_backfilling('TWSE:1101'))
        self.sync.request(stock('2330'), start, self.now, 2)
        while self.sync.run_next():
            pass
        self.assertEqual(self.calls, ['2330'])
        allowed.append(True)
        self.pass_time(60)
        while self.sync.run_next():
            pass
        self.assertEqual(sorted(self.calls), ['1101', '1102', '1103', '2330'])
        self.assertFalse(self.sync.state().optional_held)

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
