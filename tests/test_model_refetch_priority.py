"""A day of the daily models' series that is fetched again must not keep the series from getting its own day."""

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import test_research_model_strategies as models
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.stock_screener import SCREENER_PRIORITY
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind, watch_future
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.runtime.market_alerts import RuntimeAlerts
from quantlab.trading.runtime.shadow import Facts, _HandOver

SERIES = watch_future('TMFR1')
DAY = datetime(2026, 12, 24, tzinfo=TAIPEI)  # a Thursday
BEFORE = (DAY - timedelta(days=1)).date()
STEP = timedelta(seconds=30)
MB = 10**6
ROUND = 1998 * 450  # bytes of a market-wide round, one a minute from 08:55 on


def stock(code):
    return WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, 'N' + code, '24')


class RefetchTests(unittest.TestCase):
    connected = True

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bars = [bar for back in range(8) for bar in models._make_day_bars((DAY - timedelta(days=back)).date(), 25000, 25010, 24990, 25000)]
        self.runs = 0

    def open(self, used):
        self.runs += 1
        self.held = False
        self.now, self.used, self.broken, self.asked = DAY + timedelta(hours=8), used * MB, lambda *_: False, []
        self.store = KlineStore(Path(self.temp.name) / f'{self.runs}.sqlite3')
        self.addCleanup(self.store.close)
        self.sync = HistorySync(self.store, self, now=lambda: self.now, clock=lambda: self.now.timestamp(), wait=lambda seconds: None, autostart=False)
        self.addCleanup(self.sync.close)
        self.sync.budget = TrafficBudget(lambda: self.now, lambda: 1998)
        self.sync.budget.observe(self.usage())
        market = SimpleNamespace(observed_code='', session=self, now=lambda: self.now, history=self.sync, background=(SERIES,))
        board = SimpleNamespace(settlement_days=frozenset, is_trading_day=None)
        self.facts = Facts()
        self.hand_over = _HandOver(self.facts, SimpleNamespace(market_terminal=market, market_history=self.sync, research_strategies=board))
        self.market = market

    def usage(self):
        rounds = max(0, min(280, int((self.now - DAY - timedelta(hours=8, minutes=55)).total_seconds() // 60)))
        return HistoryUsage(max(self.used, min(420 * MB, self.used + rounds * ROUND)), 500 * MB)

    def history(self, instrument, start, end):
        self.asked.append((instrument.instrument_id, start, end))
        if self.broken(instrument, start, end):
            raise DomainError('history_query_failed')
        return tuple(bar for bar in self.bars if instrument.instrument_id == SERIES.instrument_id and start <= bar.start and bar.end <= min(end, self.now))

    def step(self):
        self.sync.resume_if_new_day()
        while self.sync.run_next():
            pass
        self.held |= self.sync.state().optional_held
        self.now += STEP

    def until(self, hour, minute):
        while self.now < DAY + timedelta(hours=hour, minutes=minute):
            self.step()

    def fetched(self, hour, minute):
        """When that minute of today was there for the first time, or None when it was not by 15:00."""
        start = (DAY + timedelta(hours=hour, minutes=minute)).astimezone(timezone.utc)
        while self.now < DAY + timedelta(hours=15):
            self.step()
            if self.store.read(SERIES.instrument_id, start, start + timedelta(minutes=1)):
                return self.now
        return None

    def close_download(self):
        self.sync.request(SERIES, datetime.combine(DAY, time(8, 45), TAIPEI), datetime.combine(DAY, time(13, 46), TAIPEI), 50, force=True)

    def trading_day(self, used, shadow):
        self.open(used)
        if shadow:
            self.facts.ask_again(BEFORE)
            self.hand_over()
        self.until(9, 50)
        self.sync.disconnected()
        self.until(10, 5)
        self.sync.reconnected((SERIES,))
        gap = self.fetched(9, 55)
        self.until(10, 10)
        busy = RuntimeAlerts._backfilling(SimpleNamespace(market=self.market), SERIES.instrument_id)
        self.until(13, 50)
        self.close_download()
        return gap, self.fetched(13, 44), busy, self.held

    def test_the_day_arrives_as_early_with_the_shadows_download_as_without_it(self):
        for used in (140, 160, 300):
            with self.subTest(used_mb=used):
                without, given = self.trading_day(used, False), self.trading_day(used, True)
                self.assertEqual(without[2:], (False, False))
                self.assertEqual(given[2:], (False, False), 'alerts judge again and the screener does not say its downloads wait')
                self.assertNotIn(None, given)
                for plain, other in zip(without[:2], given[:2]):
                    self.assertLessEqual(plain, other)
                    self.assertLessEqual(other - plain, timedelta(minutes=2))
                self.assertTrue(self.store.read(SERIES.instrument_id, *(datetime.combine(BEFORE, time(13, m), TAIPEI) for m in (44, 45))))

    def test_downloads_that_fail_hold_the_day_back_no_longer_than_one_set_of_retries(self):
        self.open(100)
        today = DAY.astimezone(timezone.utc)
        self.broken = lambda _instrument, start, _end: start < today
        self.until(13, 50)
        self.facts.ask_again(BEFORE)
        self.hand_over()
        holes = [DAY - timedelta(days=back) for back in (7, 3, 1)]
        MarketTerminalService.download_background(self.market, tuple((day.replace(hour=8), day.replace(hour=14)) for day in holes))
        self.close_download()
        arrived = self.fetched(13, 44)
        self.assertIsNotNone(arrived)
        self.assertLessEqual(arrived - DAY, timedelta(hours=14, minutes=4))
        self.assertFalse(self.sync.is_backfilling(SERIES.instrument_id))

    def test_a_download_of_the_day_keeps_all_of_its_own_retries_after_others_were_given_up(self):
        self.open(100)
        self.until(13, 50)
        self.broken = lambda _instrument, start, _end: self.now < DAY + timedelta(hours=14, minutes=10)
        MarketTerminalService.download_background(self.market, tuple((DAY - timedelta(days=back), DAY - timedelta(days=back - 0.5)) for back in (7, 3)))
        self.close_download()
        self.assertIsNotNone(self.fetched(13, 44))

    def test_missing_days_wait_for_the_user_and_the_chart_of_the_series_does_not_wait_for_the_others(self):
        self.open(100)
        MarketTerminalService.download_background(self.market, ((DAY - timedelta(days=100), DAY - timedelta(days=99)),))
        for index in range(3):
            self.sync.request(stock(f'23{index}0'), self.now - timedelta(days=1), self.now, 2 + index)
        while self.sync.run_next():
            pass
        self.assertEqual([key for key, *_ in self.asked], ['TWSE:2300', 'TWSE:2310', 'TWSE:2320', SERIES.instrument_id])
        self.asked.clear()
        MarketTerminalService.download_background(self.market, ((DAY - timedelta(days=90), DAY - timedelta(days=89)),))
        self.sync.request(stock('2330'), self.now - timedelta(days=1), self.now, 2)
        self.sync.browse(SERIES)
        while self.sync.run_next():
            pass
        starts = [start for key, start, _ in self.asked if key == SERIES.instrument_id]
        self.assertEqual(starts, sorted(starts))  # oldest first, as ever
        self.assertEqual([key for key, *_ in self.asked][-1], 'TWSE:2330')

    def test_an_old_missing_day_is_fetched_while_older_charts_already_wait_for_the_next_allowance(self):
        long_ago = DAY - timedelta(days=40), DAY - timedelta(days=39)
        self.open(430)  # 86 %: what is older stops at 85, what the day needs at 90
        self.sync.request(stock('2330'), *long_ago, 2)
        self.until(8, 5)
        self.assertEqual(self.asked, [])
        MarketTerminalService.download_background(self.market, (long_ago,))
        self.until(8, 10)
        self.assertEqual([key for key, *_ in self.asked], [SERIES.instrument_id])

    def test_the_allowance_limits_it_like_everything_else(self):
        for name, used, queries in (('traffic', 455, 0), ('queries of the session', 100, 260)):
            with self.subTest(name):
                self.open(used)
                self.now = DAY + timedelta(hours=10)
                for _ in range(queries):
                    self.sync.budget.count_kbars_query()
                MarketTerminalService.download_background(self.market, ((DAY - timedelta(days=2), DAY - timedelta(days=1)),))
                self.until(11, 0)
                self.assertEqual(self.asked, [])
        self.open(100)
        self.sync.request(stock('2330'), self.now - timedelta(days=1), self.now, SCREENER_PRIORITY)
        self.used = 300 * MB
        self.sync.run_next()
        self.assertTrue(self.sync.state().optional_held)  # what is optional is still held


if __name__ == '__main__':
    unittest.main()
