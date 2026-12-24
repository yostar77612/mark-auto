"""ES10/ES18 decide only on a whole day (M12-D). The store is a real K-line store in a temporary folder, or the usual fake."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import test_research_model_strategies as models
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import automatic
from quantlab.trading.application.research_model_execution import _today_session_complete, observe_models
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.research_strategies import SETTLEMENT_MINUTES, TAIPEI, build_sessions
from quantlab.trading.domain.validation import DomainError

KEY = 'TAIFEX:TMFR1'


class ModelDayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = KlineStore(Path(folder.name) / 'klines.sqlite3')
        self.addCleanup(self.store.close)
        self.fx = models._ModelFixture(self.addCleanup)
        self.day = self.fx.engine.state.trading_day
        _days, bars = models._synthetic_entry_bars(self.day, total_days=135)
        self.former = [bar for bar in bars if bar.trade_date < self.day]
        self.today = [bar for bar in bars if bar.trade_date == self.day]
        self.settlement = frozenset()
        self.store.upsert(tuple(self.former), source='SHIOAJI_KBARS')
        self.board = ResearchStrategyBoard(self.store, lambda: self.settlement, self.fx.clock.now)
        self.fx.engine.research_model_source = self.board
        session = calendar_for_instrument(self.fx.engine.calendar, self.fx.front_spec).day_session(self.day)
        self.fx.set_time(session.opens_at + timedelta(minutes=10), price=Decimal('25000'))
        self.record = self.fx.deploy_model(model='ES10', allocation=Decimal('2000000'), contracts=2)
        automatic.resume_automatic(self.fx.engine)

    def at(self, hour, minute):
        return datetime(self.day.year, self.day.month, self.day.day, hour, minute, tzinfo=TAIPEI)

    def decide(self, hour=13, minute=56):
        self.fx.set_time(self.at(hour, minute), price=Decimal('25000'), adopt=False)
        observe_models(self.fx.engine)
        return [row for row in self.fx.engine.state.automatic.daily.intents if row.action == 'ENTRY']

    def signal(self):
        return self.fx.engine.strategy(f'{self.record.strategy_id}:{self.record.version}').recent_signal

    def live(self, bars):
        self.store.upsert(tuple(bars), source='LIVE_TICKS')

    def downloaded(self, bars, end=None):
        self.store.upsert(tuple(bars), source='SHIOAJI_KBARS')
        self.store.mark_coverage(KEY, self.at(8, 45).astimezone(timezone.utc), (end or self.at(13, 46)).astimezone(timezone.utc))

    def test_a_day_joined_in_the_middle_decides_nothing_although_its_last_minute_is_there(self):
        for name, rows in {'morning missing': self.today[100:], 'one minute missing': [*self.today[:150], *self.today[151:]]}.items():
            with self.subTest(name):
                self.setUp()
                self.live(rows)
                self.assertEqual(self.decide(), [])
                self.assertEqual((self.signal(), self.fx.engine.state.automatic.evaluations), ('research_model_data_missing', ()))
                self.assertFalse(self.fx.engine.state.automatic.auto_paused)

    def test_the_download_of_the_same_evening_completes_the_day(self):
        self.live(self.today[100:])
        self.assertEqual(self.decide(), [])
        self.downloaded(self.today)
        self.assertEqual(self.decide(13, 57), [], 'the sessions read before the download are not decided on')
        self.assertEqual(len(self.decide(13, 58)), 1)

    def test_a_whole_day_from_live_trades_is_enough(self):
        self.live(self.today)
        self.assertEqual(len(self.decide()), 1)

    def test_a_minute_without_trades_in_the_official_history_is_no_hole(self):
        self.downloaded([*self.today[:150], *self.today[153:]])
        self.assertEqual(len(self.decide()), 1)

    def test_history_that_ends_in_the_middle_of_the_day_does_not_vouch_for_the_rest(self):
        self.downloaded(self.today[:60], end=self.at(9, 45))
        self.live(self.today[120:])
        self.assertEqual(self.decide(), [])
        self.assertEqual(self.signal(), 'research_model_data_missing')

    def test_the_last_minute_is_still_required_of_the_official_history(self):
        self.downloaded(self.today[:-1])
        self.assertEqual(self.decide(), [])

    def test_a_store_that_cannot_answer_vouches_for_nothing(self):
        self.live(self.today[100:])
        self.board.store = models._FakeKlineStore([*self.former, *self.today[100:]])
        self.assertEqual(self.decide(), [])

        def checking(*_args):
            raise DomainError('kline_store_checking')

        self.board.store.missing_ranges = checking
        self.assertEqual(self.decide(13, 57), [])
        self.assertFalse(self.fx.engine.state.automatic.auto_paused)


class SettlementDayTests(unittest.TestCase):
    def test_a_settlement_day_is_whole_with_its_285_minutes(self):
        day = date(2026, 11, 18)
        bars = models._make_day_bars(day, 25000, 25010, 24990, 25000, count=SETTLEMENT_MINUTES)
        former = tuple(replace(build_sessions(bars, frozenset()).sessions[0], trade_date=date(2026, 1, 1)) for _ in range(90))
        for settlement, rows, whole in ((frozenset((day,)), bars, True), (frozenset((day,)), bars[1:], False), (frozenset(), bars, False)):
            with self.subTest(settlement=bool(settlement), minutes=len(rows)):
                (session,) = build_sessions(rows, settlement).sessions
                snapshot = SimpleNamespace(sessions=SimpleNamespace(sessions=(*former, session)), cache_key=(KEY,))
                self.assertIs(_today_session_complete(None, snapshot, day), whole)

    def test_the_official_history_of_a_settlement_day_ends_at_1330(self):
        """A minute without trades is no hole when the day was downloaded up to its own close, and is one when it was not."""
        day = date(2026, 11, 18)
        bars = models._make_day_bars(day, 25000, 25010, 24990, 25000, count=SETTLEMENT_MINUTES)
        bars = [*bars[:100], *bars[101:]]
        former = tuple(replace(build_sessions(bars, frozenset()).sessions[0], trade_date=date(2026, 1, 1)) for _ in range(90))
        (session,) = build_sessions(bars, frozenset((day,))).sessions
        snapshot = SimpleNamespace(sessions=SimpleNamespace(sessions=(*former, session)), cache_key=(KEY,))
        for hour, minute, whole in ((13, 30, True), (13, 29, False)):
            with self.subTest(downloaded_to=(hour, minute)), tempfile.TemporaryDirectory() as folder:
                store = KlineStore(Path(folder) / 'klines.sqlite3')
                try:
                    store.upsert(tuple(bars), source='SHIOAJI_KBARS')
                    opens, end = (datetime(2026, 11, 18, *at, tzinfo=TAIPEI).astimezone(timezone.utc) for at in ((8, 45), (hour, minute)))
                    store.mark_coverage(KEY, opens, end)
                    self.assertIs(_today_session_complete(SimpleNamespace(store=store, forget_sessions=lambda: None), snapshot, day), whole)
                finally:
                    store.close()


if __name__ == '__main__':
    unittest.main()
