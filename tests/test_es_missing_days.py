"""ES10/ES18 decide only on a history without a missing day, and the missing days are asked for again."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import test_research_model_strategies as models
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import automatic
from quantlab.trading.application.daily_execution import dispatch_daily
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.research_model_execution import observe_models
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.application.views import snapshot as build_snapshot
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.research_strategies import SETTLEMENT_MINUTES, TAIPEI, build_sessions, run_model
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import watch_future
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.runtime.research_strategies import attach_research_strategies

D = Decimal
KEY = 'TAIFEX:TMFR1'
PRICE = D('25000')


def at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), TAIPEI).astimezone(timezone.utc)


class Store(models._FakeKlineStore):
    """The usual fake, with a record of what was downloaded: day sessions only, as if no night had ever been fetched."""

    def __init__(self, bars, covered=()):
        super().__init__(bars)
        self.covered = [(at(day, 8, 45), at(day, 13, 45)) for day in covered]

    def missing_ranges(self, instrument_id, start, end):
        missing = []
        for left, right in sorted(self.covered):
            if right > start and left < end:
                if left > start:
                    missing.append((start, left))
                start = max(start, right)
        return (*missing, *(((start, end),) if start < end else ()))


class HistoryWholeTests(unittest.TestCase):
    """The board alone, with the calendar and the settlement days the program uses."""

    def setUp(self):
        self.asked, self.can_ask = [], True

    def board(self, today, store, clock=None):
        self.now = clock or at(today, 13, 56)

        def download(ranges):
            if self.can_ask:
                self.asked.append(ranges)
            return self.can_ask

        terminal = SimpleNamespace(keep_synced=lambda items: None, download_background=download)
        bundle = SimpleNamespace(kline_store=store, market_terminal=terminal)
        return attach_research_strategies(bundle, now=lambda: self.now)

    def series(self, today, count=100, *, without=(), minutes=None):
        """A bar a minute on every trading day of the calendar up to ``today``."""
        is_trading_day = self.board(today, Store([])).is_trading_day
        days, day = [], today
        while len(days) < count:
            if day.weekday() < 5 and is_trading_day(day):
                days.insert(0, day)
            day -= timedelta(days=1)
        bars = [
            bar
            for index, day in enumerate(days)
            if day not in without
            for bar in models._make_day_bars(day, 25000 + index, 25080 + index, 24960 + index, 25040 + index)[: (minutes or {}).get(day, 300)]
        ]
        return days, bars

    def whole(self, board, today):
        return board.history_whole(board.load_sessions(now=self.now), today)

    def test_a_missing_day_anywhere_between_the_first_one_and_today_is_seen_and_asked_for(self):
        today = date(2026, 12, 24)
        days, _ = self.series(today)
        for name, missing in {
            'yesterday': days[-2:-1],
            'the two days before today': days[-3:-1],
            'in the middle': days[50:51],
            'right after the first one': days[1:2],
            'thirty-five days': days[-40:-5],
        }.items():
            with self.subTest(name):
                self.asked.clear()
                board = self.board(today, Store(self.series(today, without=missing)[1]))
                self.assertFalse(self.whole(board, today))
                before = days[days.index(missing[0]) - 1]
                self.assertEqual(self.asked, [((at(before, 13, 45), at(missing[-1], 13, 45)),)])

    def test_two_separate_holes_are_two_downloads(self):
        today = date(2026, 12, 24)
        days, _ = self.series(today)
        board = self.board(today, Store(self.series(today, without=(days[20], days[-2]))[1]))
        self.assertFalse(self.whole(board, today))
        self.assertEqual([len(ranges) for ranges in self.asked], [2])

    def test_many_separate_holes_have_their_turn_twenty_at_a_time(self):
        today = date(2026, 12, 24)
        days, _ = self.series(today)
        board = self.board(today, Store(self.series(today, without=days[1:51:2])[1]))  # twenty-five of them
        self.assertFalse(self.whole(board, today))
        self.assertEqual([len(ranges) for ranges in self.asked], [20])
        self.assertEqual(self.asked[0][0], (at(days[0], 13, 45), at(days[1], 13, 45)))  # the oldest first

    def test_nights_and_weekends_and_holidays_that_were_never_fetched_do_not_count(self):
        today = date(2026, 12, 24)
        days, bars = self.series(today)
        self.assertNotIn(date(2026, 10, 26), days)  # a Monday the calendar has as a holiday
        self.assertTrue(self.whole(self.board(today, Store(bars)), today))
        self.assertTrue(self.whole(self.board(today, Store(bars, covered=days)), today))
        self.assertEqual(self.asked, [])

    def test_a_trading_day_closed_by_a_typhoon_holds_the_decision_only_until_it_was_downloaded(self):
        today, closed = date(2026, 12, 24), date(2026, 10, 23)
        days, bars = self.series(today, without=(closed,))
        self.assertIn(closed, days)
        self.assertFalse(self.whole(self.board(today, Store(bars)), today))
        self.assertTrue(self.whole(self.board(today, Store(bars, covered=(closed,))), today))

    def test_days_outside_the_calendar_count_by_their_weekday_until_they_were_downloaded(self):
        for today, closed in ((date(2026, 2, 26), date(2025, 12, 25)), (date(2028, 3, 1), date(2028, 2, 28))):
            with self.subTest(closed):
                _, bars = self.series(today, without=(closed,))
                self.assertFalse(self.whole(self.board(today, Store(bars)), today))
                self.assertTrue(self.whole(self.board(today, Store(bars, covered=(closed,))), today))

    def test_a_settlement_day_ends_at_1330(self):
        today, settlement = date(2026, 12, 24), date(2026, 12, 16)
        self.assertIn(settlement, self.board(today, Store([])).settlement_days())
        _, bars = self.series(today, minutes={settlement: SETTLEMENT_MINUTES})
        self.assertTrue(self.whole(self.board(today, Store(bars)), today))
        bars.remove(next(bar for bar in bars if bar.trade_date == settlement))
        for end, whole in ((at(settlement, 13, 30), True), (at(settlement, 13, 29), False)):
            with self.subTest(end):
                store = Store(bars)
                store.covered = [(at(settlement, 8, 45), end)]
                self.assertIs(self.whole(self.board(today, store), today), whole)

    def test_a_day_with_few_minutes_is_missing_until_it_was_downloaded(self):
        today, thin = date(2026, 12, 24), date(2026, 11, 24)
        for minutes in (100, 271):  # the model skips the first one
            with self.subTest(minutes):
                _, bars = self.series(today, minutes={thin: minutes})
                self.assertFalse(self.whole(self.board(today, Store(bars)), today))
                self.assertTrue(self.whole(self.board(today, Store(bars, covered=(thin,))), today))

    def test_nothing_before_the_first_session_of_the_model_is_asked_for(self):
        today = date(2026, 12, 24)
        days, bars = self.series(today, 90)
        self.assertGreater(days[0], date(2026, 1, 2))
        self.assertTrue(self.whole(self.board(today, Store(bars)), today))
        self.assertEqual(self.asked, [])
        self.assertFalse(self.whole(self.board(today, Store([])), today))  # nothing at all vouches for nothing

    def test_a_day_downloaded_after_the_sessions_were_read_is_read_before_the_decision(self):
        today, missing = date(2026, 12, 24), date(2026, 12, 22)
        _, bars = self.series(today, without=(missing,))
        store = Store(bars)
        board = self.board(today, store)
        self.assertFalse(self.whole(board, today))
        for minutes in (290, 100):  # few minutes, as the official history has them; 100 are skipped by the model
            with self.subTest(minutes):
                board.forget_sessions()
                store._bars, store.covered = bars, []
                self.assertFalse(self.whole(board, today))
                store._bars, store.covered = self.series(today, minutes={missing: minutes})[1], Store([], covered=(missing,)).covered
                self.assertFalse(self.whole(board, today), 'the last bar is the same: these are the sessions without the day')
                self.assertTrue(self.whole(board, today))
                sessions = board.load_sessions(now=self.now).sessions
                self.assertIn(missing, [row.trade_date for row in sessions.sessions] if minutes == 290 else sessions.skipped)

    def test_the_same_day_is_not_asked_for_on_every_round(self):
        today = date(2026, 12, 24)
        board = self.board(today, Store(self.series(today, without=(date(2026, 12, 22),))[1]))
        self.can_ask = False
        self.assertFalse(self.whole(board, today))
        self.can_ask = True  # connected now
        for _ in range(29):
            self.assertFalse(self.whole(board, today))
            self.now += timedelta(minutes=1)
        self.assertEqual(len(self.asked), 1)
        self.now += timedelta(minutes=1)
        self.assertFalse(self.whole(board, today))
        self.assertEqual(len(self.asked), 2)

    def test_today_is_asked_for_too_once_its_download_had_its_time(self):
        today = date(2026, 12, 24)
        store = Store(self.series(today, minutes={today: 200})[1])
        board = self.board(today, store, at(today, 13, 50))
        self.assertTrue(self.whole(board, today))
        self.assertEqual(self.asked, [])
        self.now = at(today, 13, 56)
        self.assertTrue(self.whole(board, today))  # whether today itself is whole is another question
        self.assertEqual(self.asked, [((at(date(2026, 12, 23), 13, 45), at(today, 13, 45)),)])

    def test_a_store_that_fails_vouches_for_nothing(self):
        today = date(2026, 12, 24)
        for error in (DomainError('kline_store_checking'), OSError('locked')):
            with self.subTest(type(error).__name__):
                store = Store(self.series(today, without=(date(2026, 12, 22),))[1])
                board = self.board(today, store)

                def failing(*_args, error=error):
                    raise error

                store.missing_ranges = failing
                self.assertFalse(self.whole(board, today))
                self.assertEqual(self.asked, [])


class Broker:
    """The history side of a broker session: ``failing`` queries time out first, then the bars there are by now."""

    connected = True

    def __init__(self, bars, now):
        self.bars, self.now, self.failing, self.queries = bars, now, 0, []

    def usage(self):
        return HistoryUsage(0, 500_000_000)

    def history(self, _instrument, start, end):
        self.queries.append((start, end))
        if self.failing:
            self.failing -= 1
            raise DomainError('history_query_failed')
        return tuple(bar for bar in self.bars if start <= bar.start and bar.end <= min(end, self.now()))


class EngineFixture(unittest.TestCase):
    """The real K-line store and the real download worker behind the engine."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = KlineStore(Path(folder.name) / 'klines.sqlite3')
        self.addCleanup(self.store.close)
        self.fx = models._ModelFixture(self.addCleanup)
        self.engine, self.day, now = self.fx.engine, self.fx.engine.state.trading_day, self.fx.clock.now
        calendar = calendar_for_instrument(self.engine.calendar, self.fx.front_spec)
        self.session = calendar.day_session(self.day)
        self.next = next(row for row in calendar.sessions if row.kind == 'DAY' and row.trade_date > self.day)
        self.days, self.bars = models._synthetic_entry_bars(self.day, total_days=135)
        self.broker = Broker(self.bars, now)
        self.history = HistorySync(self.store, self.broker, now=now, clock=lambda: now().timestamp(), wait=lambda seconds: None, autostart=False)
        self.addCleanup(self.history.close)
        self.history.budget = TrafficBudget(now, lambda: 1998)
        terminal = SimpleNamespace(background=(watch_future('TMFR1'),), session=self.broker, history=self.history)
        self.board = ResearchStrategyBoard(self.store, frozenset, now)
        self.board.download = lambda ranges: MarketTerminalService.download_background(terminal, ranges)

    def deploy(self, missing):
        self.store.upsert(tuple(bar for bar in self.bars if bar.trade_date not in missing), source='LIVE_TICKS')
        self.fx.set_time(self.session.opens_at + timedelta(minutes=10), price=PRICE)
        self.fx.install_board(self.bars)  # the evidence of the strategy is not what is tested here
        self.record = self.fx.deploy_model(model='ES10', allocation=D('2000000'), contracts=2)
        self.engine.research_model_source = self.board
        automatic.resume_automatic(self.engine)

    def decide(self, moment):
        self.fx.set_time(moment, price=PRICE, adopt=False)
        observe_models(self.engine)
        return [row for row in self.engine.state.automatic.daily.intents if row.phase == 'READY']

    def download(self):
        while self.history.run_next():
            pass

    def view(self):
        rows = build_snapshot(self.engine).strategies
        return next(row for row in rows if (row.strategy_id, row.version) == (self.record.strategy_id, self.record.version))

    def assert_undecided(self):
        state = self.engine.state.automatic
        self.assertEqual((self.view().model_notice_code, state.evaluations, state.daily.intents), ('research_model_data_missing', (), ()))
        self.assertFalse(state.auto_paused)

    def assert_decided_like_the_model(self, intents):
        model = run_model(build_sessions(self.bars, frozenset()), 'ES10', capital=D('2000000'), risk_fraction=D('0.03')).action
        self.assertEqual([(row.action, row.side, row.stop_points) for row in intents], [('ENTRY', 'BUY' if model.side > 0 else 'SELL', model.stop_points)])
        self.assertEqual((len(self.engine.state.automatic.evaluations), self.view().recent_signal), (1, f'ENTER:{intents[0].side}'))


class EngineTests(EngineFixture):
    def test_two_days_whose_download_was_given_up_are_fetched_again_and_then_decided_on(self):
        missing = self.days[-3:-1]
        self.deploy(missing)
        self.broker.failing = 6  # a query and its five retries, as on the morning of 2026-11-20
        self.history.request(watch_future('TMFR1'), at(missing[0], 8, 45), at(missing[1], 13, 45), 50)
        for _ in range(20):
            self.fx.set_time(self.fx.clock.now() + timedelta(minutes=1), price=PRICE)
            self.download()
        self.assertFalse(self.history.is_backfilling(KEY))
        self.assertEqual((self.broker.failing, len(self.broker.queries)), (0, 6))
        self.assertEqual(self.decide(at(self.day, 13, 56)), [])
        self.assert_undecided()
        for second in range(5):
            self.assertEqual(self.decide(at(self.day, 13, 57) + timedelta(seconds=second)), [])
        self.assertEqual(len(self.history._queue), 1)
        self.download()
        self.assertEqual(len(self.broker.queries), 7)
        self.decide(at(self.day, 13, 58))  # what was read before the download
        self.assert_decided_like_the_model(self.decide(at(self.day, 13, 59)))

    def test_a_download_that_goes_on_failing_is_asked_for_again_and_decided_on_the_next_morning(self):
        self.deploy(self.days[-2:-1])
        self.broker.failing = 10**6
        moment = at(self.day, 13, 56)
        while moment < at(self.day, 16):
            self.assertEqual(self.decide(moment), [])
            self.download()
            moment += timedelta(minutes=1)
        self.assert_undecided()
        self.assertTrue(12 <= len(self.broker.queries) <= 30, len(self.broker.queries))
        self.broker.failing = 0
        morning = self.next.opens_at - timedelta(minutes=5)
        self.decide(morning)
        self.download()
        self.decide(morning + timedelta(seconds=30))
        self.assert_decided_like_the_model(self.decide(morning + timedelta(seconds=40)))

    def test_once_the_next_session_is_open_nothing_is_decided_for_the_day_before(self):
        self.deploy(self.days[-2:-1])
        self.assertEqual(self.decide(at(self.day, 13, 56)), [])
        self.download()
        self.assertEqual(self.decide(self.next.opens_at), [])
        self.assertEqual(self.decide(self.next.opens_at + timedelta(minutes=1)), [])
        self.assertEqual(self.engine.state.automatic.evaluations, ())

    def test_thirty_five_days_and_the_first_ones_hold_the_decision_as_well(self):
        for name, missing in {'thirty-five': self.days[-36:-1], 'second': self.days[1:2], 'middle': self.days[60:61]}.items():
            with self.subTest(name):
                self.setUp()
                self.deploy(missing)
                self.assertEqual(self.decide(at(self.day, 13, 56)), [])
                self.assert_undecided()
                self.download()
                self.decide(at(self.day, 13, 57))
                self.assert_decided_like_the_model(self.decide(at(self.day, 13, 58)))


class HeldPositionTests(EngineFixture):
    """A position lives on while a day is missing: only the exit the rules would decide waits, and it says so."""

    def setUp(self):
        super().setUp()
        self.deploy(())
        scripted = models.ModelResult('ES10', self.day, (), None, models.NextAction('ENTER', 1, 'leg1', D('300'), D('3100')), D('2000000'))
        self.engine.research_model_source = models._ScriptedModelSource(scripted)
        self.assertEqual(len(self.decide(at(self.day, 13, 56))), 1)
        self.advance(self.next)
        dispatch_daily(self.engine)
        order = self.engine.state.orders[-1]
        self.fx.case.native.fill(self.fx.case.native.trades[-1], order.plan.quantity, order.plan.limit_price)
        self.fx.set_time(self.next.opens_at + timedelta(minutes=2), price=PRICE)
        (self.lot,) = (row for row in self.engine.state.positions if row.quantity)
        self.stop = order.plan.stop_price
        # The K-lines of the program: the day of the decision is missing, the next one is whole.
        today = models._make_day_bars(self.next.trade_date, 25000, 25010, 24990, 25000)
        self.broker.bars = [*self.bars, *today]
        store = Store([bar for bar in self.broker.bars if bar.trade_date != self.day])
        self.asked = []
        self.engine.research_model_source = self.fx.install_board([])
        self.engine.research_model_source.store = self.held_store = store
        self.engine.research_model_source.download = lambda ranges: not self.asked.append(ranges)

    def advance(self, session):
        models.ResearchModelDecisionDispatchTests._advance_to_next_open(self, self.fx, session, price=PRICE)

    def exits(self):
        return [row for row in self.engine.state.orders if row.plan.reduce_only]

    def test_the_stop_goes_out_although_the_rules_wait(self):
        self.assertEqual(self.decide(self.next.closes_at + timedelta(minutes=11)), [])
        self.assertEqual(self.view().model_notice_code, 'research_model_data_missing')
        self.assertEqual(len(self.asked), 1)
        after = next(row for row in self.engine.calendar.sessions if row.kind == 'DAY' and row.trade_date > self.next.trade_date)
        self.advance(after)
        automatic.pump_automatic(self.engine)
        self.assertEqual(self.exits(), [])
        self.fx.set_time(after.opens_at + timedelta(minutes=3), price=self.stop - 1)
        automatic.pump_automatic(self.engine)
        (order,) = self.exits()
        self.assertEqual(order.plan.exit_lot_id, self.lot.lot_id)

    def test_the_last_trading_day_closes_it_although_the_rules_wait(self):
        self.decide(self.next.closes_at + timedelta(minutes=11))
        after = next(row for row in self.engine.calendar.sessions if row.kind == 'DAY' and row.trade_date > self.next.trade_date)
        self.advance(after)
        rows = self.engine.catalog.instruments
        self.engine.catalog = models.Catalog(
            tuple(
                replace(row, expiry=after.trade_date, delivery_month=f"{after.trade_date:%Y%m}") if row.instrument_id == self.lot.instrument_id else row
                for row in rows
            )
        )
        automatic.pump_automatic(self.engine)
        self.assertEqual([row.plan.exit_lot_id for row in self.exits()], [self.lot.lot_id])

    def test_the_exit_of_the_rules_comes_once_the_day_is_there(self):
        """The model of the K-lines is flat: the position is to be closed, but not decided on without the day."""
        closed = self.next.closes_at
        self.assertEqual(self.decide(closed + timedelta(minutes=11)), [])
        self.assertEqual(self.view().model_notice_code, 'research_model_data_missing')
        with self.engine.lock:
            self.engine.disable_strategy(f'{self.record.strategy_id}:{self.record.version}')
        self.decide(closed + timedelta(minutes=12))
        self.assertEqual((self.view().state, self.view().model_notice_code), ('DISABLED', 'research_model_data_missing'))
        self.held_store._bars = self.broker.bars
        self.engine.research_model_source.forget_sessions()
        model = run_model(build_sessions(self.broker.bars, frozenset()), 'ES10', capital=D('2000000'), risk_fraction=D('0.03'))
        intents = self.decide(closed + timedelta(minutes=13))
        if model.position is None or model.position.side < 0 or model.action.kind == 'EXIT':
            self.assertEqual([(row.action, row.lot_id) for row in intents], [('EXIT', self.lot.lot_id)])
        self.assertEqual(self.view().model_notice_code, '')


if __name__ == '__main__':
    unittest.main()
