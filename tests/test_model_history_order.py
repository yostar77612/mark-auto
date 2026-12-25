"""The daily models may be read while their K-lines are still being fetched: what they saw then must not stay."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import research_strategy_board
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.research_strategy_board import DEFAULT_INSTRUMENT, ResearchStrategyBoard
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery
from quantlab.trading.domain import research_strategies
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import watch_future
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.runtime import daily_source_cache

TAIPEI = timezone(timedelta(hours=8))
CAPITAL = Decimal(300000)
MODELS = ('ES10', 'ES18')
RISK = Decimal('0.01')


class ModelHistoryOrderTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 12, 24, 14, 0, tzinfo=TAIPEI)
        self.end = self.now.astimezone(timezone.utc)
        self.item = watch_future('TMFR1')
        self.assertEqual(self.item.instrument_id, DEFAULT_INSTRUMENT)
        self.asked, self.fail_once = [], set()
        # Thirteen bars a day instead of three hundred keep a year of downloads fast; a day still counts as one.
        thin = partial(research_strategies.build_sessions, min_coverage=Decimal('0.01'))
        self.enterContext(patch.object(research_strategy_board, 'build_sessions', thin))
        random, day, price = Random(3), date(2025, 11, 1), 20000
        self.prices = {}
        while day <= date(2026, 12, 25):
            price += random.randint(-400, 400)
            self.prices[day] = price, random.randint(-120, 120)
            day += timedelta(days=1)

    def bars(self, start, end):
        found, day = [], start.astimezone(TAIPEI).date()
        while day <= end.astimezone(TAIPEI).date():
            if day.weekday() < 5:
                base, slope = self.prices[day]
                for index in range(0, 300, 23):
                    begin = datetime.combine(day, time(8, 45), TAIPEI) + timedelta(minutes=index)
                    if start <= begin and begin + timedelta(minutes=1) <= min(end, self.now):
                        price = Decimal(base + (index * 7) % 41 - index * slope // 60)
                        utc = begin.astimezone(timezone.utc)
                        found.append(
                            LiveBar(self.item.instrument_id, utc, utc + timedelta(minutes=1), day, 'DAY', price, price + 3, price - 3, price, 5, final=True)
                        )
            day += timedelta(days=1)
        return tuple(found)

    def open(self, gap):
        """A store that ends `gap` days ago, and a board like the runtime's."""
        self.store = KlineStore(Path(self.temp.name) / f'{gap}-{self.read.__name__}.sqlite3')
        self.addCleanup(self.store.close)
        if gap < 365:
            first, last = self.end - timedelta(days=365), self.end - timedelta(days=gap)
            self.store.upsert(self.bars(first, last), source='SHIOAJI_KBARS')
            self.store.mark_coverage(self.item.instrument_id, first, last)
        self.board = ResearchStrategyBoard(self.store, frozenset, lambda: self.now)
        self.sync = HistorySync(self.store, self, now=lambda: self.now, clock=lambda: self.now.timestamp(), wait=lambda seconds: None, autostart=False)
        self.addCleanup(self.sync.close)
        self.sync.budget = TrafficBudget(lambda: self.now, lambda: 1998)

    def usage(self):
        return HistoryUsage(0, 500_000_000)

    def history(self, instrument, start, end):
        self.now += timedelta(seconds=3)
        if len(self.asked) in (0, 1, 2, 6):  # somebody looks at the models in between
            self.read()
        self.asked.append((start, end))
        if len(self.asked) in self.fail_once:
            raise DomainError('history_query_failed')
        return self.bars(start, end)

    def read_view(self):
        self.board.view(ResearchStrategyQuery())
        self.board.evaluate_model(MODELS[0], CAPITAL)

    def read_prepared(self):
        """The automatic strategies' way in: the prepared source of the engine."""
        engine = SimpleNamespace(
            daily_signal_cached_only=True,
            lock=self._lock(),
            daily_signal_source=None,
            state=SimpleNamespace(automatic=SimpleNamespace(auto_paused=False), trading_day=self.now.date()),
        )
        bundle = SimpleNamespace(
            launch=SimpleNamespace(environment=Environment.BROKER_SIMULATION),
            lock=self._lock(),
            engine=engine,
            closing=False,
            resources_closed=False,
            control_failed=False,
        )
        items = tuple((model, CAPITAL, RISK, self.now) for model in MODELS[:1])
        with patch.object(daily_source_cache, '_model_requests', return_value=(self.board, items)):
            daily_source_cache.prepare_daily_sources(bundle, engine)

    @staticmethod
    def _lock():
        from threading import RLock

        return RLock()

    def finish(self):
        for _ in range(60):
            while self.sync.run_next():
                pass
            if not self.sync.is_backfilling(self.item.instrument_id):
                return
            self.now += timedelta(seconds=61)
        self.fail('download never finished')

    def assert_same_as_new(self):
        self.now += timedelta(minutes=1)
        self.read()
        fresh = ResearchStrategyBoard(self.store, frozenset, lambda: self.now)
        self.assertEqual(self.board.view(ResearchStrategyQuery()), fresh.view(ResearchStrategyQuery()))
        for model in MODELS:
            asked = {'risk_fraction': RISK} if self.read == self.read_prepared else {}
            self.assertEqual(self.board.evaluate_model(model, CAPITAL, **asked)[0], fresh.evaluate_model(model, CAPITAL, **asked)[0])
        self.assertGreater(len(self.board.load_sessions().sessions.sessions), 250)

    def test_models_read_during_a_download_end_up_with_every_day(self):
        for way in ('read_view', 'read_prepared'):
            for gap, priority in ((35, 5), (50, 50), (365, 0)):  # watchlist, background, an open year chart
                with self.subTest(way=way, gap=gap, priority=priority):
                    self.now, self.read, self.asked = self.end.astimezone(TAIPEI), getattr(self, way), []
                    self.open(gap)
                    self.sync.request(self.item, self.end - timedelta(days=365), self.end, priority)
                    self.finish()
                    self.assert_same_as_new()

    def test_the_refresh_after_the_close_waits_for_an_earlier_part_that_has_to_be_asked_for_again(self):
        self.read = self.read_view
        self.open(50)
        self.fail_once = {1}
        self.sync.request(self.item, self.end - timedelta(days=365), self.end, 50)
        close = datetime(2026, 12, 24, 8, 45, tzinfo=TAIPEI)
        self.sync.request(self.item, close, close + timedelta(hours=5), 50, force=True)
        self.finish()
        starts = [start for start, _ in self.asked]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(starts[-1], close)  # still asked for, once the older days are there
        self.assert_same_as_new()


if __name__ == '__main__':
    unittest.main()
