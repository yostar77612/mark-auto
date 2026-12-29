"""M12-B: what the notices read of the program, and that nothing they hold leads back into it or to an order."""

import ast
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_trading_application as lab_fixtures
from test_market_terminal_service import Session as MarketSession
from test_shadow_runtime import import_graph, reachable
import trading_runtime
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.adapters.storage.notice_store import NoticeStore
from quantlab.trading.adapters.storage.shadow_store import ShadowStore
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.application.notice_contracts import DailySummaryView, NoticeQuery
from quantlab.trading.application.shadow_contracts import SHADOW_STRATEGIES
from quantlab.trading.application.workflows import fill_local_pending, mark_risk, step
from quantlab.trading.domain import shadow_events
from quantlab.trading.domain.auto_cycle import EvaluationCursor, held_bars_over
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, OrderStatus, Side
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.shadow_events import strategy_version
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import FIXED_INDICES
from quantlab.trading.runtime import notice_exits, server
from quantlab.trading.runtime.notice_exits import ExitWatch
from quantlab.trading.runtime.notice_reader import NoticeReader
from quantlab.trading.runtime.notices import LoopFaults, attach_notices
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from tests.offline_notice_engine import OfflineDailyNoticeEngine, RECEIPT

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
MORNING = datetime(2026, 12, 24, 2, tzinfo=timezone.utc)  # 10:00 in Taipei
RUNNING = SimpleNamespace(is_alive=lambda: True)


def owner(phase='CONNECTED', connected=True, code=''):
    return SimpleNamespace(_view=SimpleNamespace(phase=phase, error_code=code), session=SimpleNamespace(connected=connected), shared=None)


class Program(unittest.TestCase):
    """A program of plain values around the notices."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.now = Path(folder.name), MORNING
        self.freshness = 'LIVE'
        self.bundle = SimpleNamespace(
            launch=SimpleNamespace(root=self.root),
            closing=False,
            control_failed=False,
            engine=None,
            facade=SimpleNamespace(),
            sinopac_connection=None,
            manual_runtime=None,
            shadow=None,
            kline_store=None,
            market_terminal=SimpleNamespace(now=lambda: self.now, session=SimpleNamespace(connected=True), index_freshness=lambda: self.freshness),
            research_strategies=SimpleNamespace(settlement_days=lambda: frozenset()),
        )
        self.start()

    def start(self):
        self.notices = attach_notices(self.bundle)
        self.addCleanup(self.notices.close)
        self.reader = NoticeReader(self.bundle)

    def look(self, seconds=0, every=10):
        for _ in range(max(1, seconds // every)):
            self.notices.turn(self.reader)
            self.now += timedelta(seconds=every)

    def shown(self):
        return {row.code: row for row in reversed(self.notices.view(NoticeQuery()).notices)}  # the newest of each


class ReaderTests(Program):
    def test_a_program_without_a_broker_and_without_an_engine_has_nothing_to_tell(self):
        self.look(600)
        self.assertEqual(self.shown(), {})
        self.assertEqual(self.notices.view(NoticeQuery()).state, 'RECORDING')

    def test_connecting_for_the_first_time_is_no_interruption_and_losing_it_is(self):
        self.bundle.market_terminal.session.connected = False
        self.look(600)
        self.assertEqual(self.shown(), {})
        self.bundle.market_terminal.session.connected = True
        self.look()
        self.bundle.market_terminal.session.connected = False
        self.look()
        self.assertEqual(self.shown()['MARKET_INTERRUPTED'].position, 'UNKNOWN')

    def remembered(self, position):
        """A program started again after a run that left its book like this."""
        self.notices.close()
        with closing(NoticeStore(self.root / 'market' / 'notices.sqlite3')) as store:
            store.add([('remembered', ('position', position))])
        self.start()

    def test_a_program_that_never_connects_tells_so_when_its_book_may_hold_a_position(self):
        """S6. The ledger opens with the connection, so only the last run knows of the position."""
        self.bundle.sinopac_connection = owner('DISCONNECTED', False, 'not_connected')
        self.look(600)
        self.assertEqual(self.shown(), {})  # there never was a ledger
        self.remembered('NO')
        self.look(600)
        self.assertEqual(self.shown(), {})
        for position in ('YES', 'UNKNOWN'):
            with self.subTest(position):
                self.setUp()
                self.bundle.sinopac_connection = owner('DISCONNECTED', False, 'not_connected')
                self.remembered(position)
                self.look(290)
                self.assertEqual(self.shown(), {})  # still starting
                self.look(30)
                row = self.shown()['BROKER_DISCONNECTED']
                self.assertEqual((row.level, row.position, row.detail_code), ('URGENT', 'UNKNOWN', 'not_connected'))

    def test_a_connection_lost_before_there_ever_was_a_ledger_is_not_urgent(self):
        self.bundle.sinopac_connection = owner()
        self.look()
        self.bundle.sinopac_connection = owner('DISCONNECTED', False, 'session_lost')
        self.look(600)
        self.assertEqual(self.shown(), {})
        self.bundle.control_failed = True
        self.look(30)
        self.assertEqual(self.shown()['LEDGER_FAILED'].level, 'WARNING')

    def test_a_connection_whose_callbacks_fail_is_no_connection(self):
        self.remembered('YES')
        self.bundle.sinopac_connection = owner()
        self.look()
        self.bundle.sinopac_connection.shared = SimpleNamespace(callback_errors=1)
        self.look(30)
        self.assertEqual(self.shown()['BROKER_DISCONNECTED'].level, 'URGENT')

    def test_a_market_that_closed_while_it_was_interrupted(self):
        """S7: it ends with the session, unresolved, and the next day is judged anew."""
        self.now = datetime(2026, 12, 24, 13, 20, tzinfo=TAIPEI)
        self.freshness = 'LIVE'
        self.look(20)
        self.freshness = 'STOPPED'
        self.look(580)
        self.freshness = 'CLOSED'  # the indices closed at 13:30, and nobody will know whether they came back
        self.look(1200)
        row = self.shown()['MARKET_INTERRUPTED']
        self.assertEqual((row.ended_at, row.unresolved, row.superseded), (datetime(2026, 12, 24, 13, 45, tzinfo=TAIPEI), True, True))
        self.now, self.freshness = datetime(2026, 12, 28, 9, 2, tzinfo=TAIPEI), 'LIVE'
        self.look(120)
        self.assertNotIn('MARKET_INTERRUPTED', self.shown())
        self.assertIn(row, self.notices.view(NoticeQuery('HISTORY')).notices)
        for day, expected in ((MORNING.date(), [('MARKET_INTERRUPTED', 1480, True)]), (self.now.date(), [])):
            summary = self.notices.center._with_faults(DailySummaryView(day, True, self.now), self.notices.center.store.notices())
            self.assertEqual([(fault.code, fault.seconds, fault.unresolved) for fault in summary.faults], expected)

    def test_a_connection_that_is_back_after_the_indices_closed_has_recovered(self):
        self.now = datetime(2026, 12, 24, 13, 28, tzinfo=TAIPEI)
        self.look(20)
        self.bundle.market_terminal.session.connected = False
        self.look(220)
        self.bundle.market_terminal.session.connected, self.freshness = True, 'CLOSED'
        back = self.now
        self.look(1200)
        row = self.shown()['MARKET_INTERRUPTED']
        self.assertEqual((row.ended_at, row.unresolved), (back, False))

    def test_the_answer_of_a_former_connection_does_not_count_for_the_next(self):
        self.bundle.manual_runtime, self.bundle.sinopac_connection = object(), owner()
        rows = {'a': SimpleNamespace(as_of=MORNING)}
        engine = SimpleNamespace(clock=SimpleNamespace(now=lambda: self.now), manual_observations=rows, gateways={'a': None})
        state = SimpleNamespace(environment=Environment.BROKER_SIMULATION, positions=())
        reader = self.reader

        def asked(seconds, connected=True):
            self.now = reader._now = MORNING + timedelta(seconds=seconds)
            reader._started = MORNING
            self.bundle.sinopac_connection.session.connected = connected
            return reader._reconciliation(engine, state, reader._broker(state, 'YES')[0])

        self.assertEqual([asked(0), asked(30), asked(31)], ['UP', 'UP', 'DOWN'])
        self.assertEqual([asked(60, False), asked(100), asked(399), asked(400)], ['', '', '', 'DOWN'])
        rows['a'] = SimpleNamespace(as_of=MORNING + timedelta(seconds=401))
        self.assertEqual(asked(402), 'UP')

    def _mismatch_fixture(self):
        self.bundle.sinopac_connection = owner()
        self.bundle.manual_runtime = SimpleNamespace(observed=())
        engine = SimpleNamespace(clock=SimpleNamespace(now=lambda: self.now), gateways={'a': None})
        state = SimpleNamespace(environment=Environment.BROKER_SIMULATION, positions=(), orders=())
        return engine, state

    def test_a_position_mismatch_ignores_observations_from_a_former_connection(self):
        engine, state = self._mismatch_fixture()
        reader = self.reader
        reader._started = MORNING

        def connect(seconds, connected=True):
            self.now = reader._now = MORNING + timedelta(seconds=seconds)
            self.bundle.sinopac_connection.session.connected = connected
            reader._broker(state, 'YES')

        connect(0, True)
        connect(50, False)
        connect(60, True)
        self.now = MORNING + timedelta(seconds=65)
        position = (SimpleNamespace(instrument_id='TMF', quantity=4),)
        for seconds in (55, 59):  # fresh within 30 s, yet from before the reconnect at +60 s
            self.bundle.manual_runtime.observed = (SimpleNamespace(account_ref='a', as_of=MORNING + timedelta(seconds=seconds), positions=position),)
            self.assertIsNone(reader._mismatched(engine, state), seconds)
        self.bundle.manual_runtime.observed = (SimpleNamespace(account_ref='a', as_of=MORNING + timedelta(seconds=60), positions=position),)
        self.assertEqual(reader._mismatched(engine, state), (('TMF', True),))

    def test_a_position_mismatch_ignores_observations_older_than_thirty_seconds(self):
        engine, state = self._mismatch_fixture()
        reader = self.reader
        self.now = reader._now = reader._started = MORNING
        reader._broker(state, 'YES')
        observed_at = MORNING + timedelta(seconds=10)
        position = (SimpleNamespace(instrument_id='TMF', quantity=4),)
        self.bundle.manual_runtime.observed = (SimpleNamespace(account_ref='a', as_of=observed_at, positions=position),)
        self.now = observed_at + timedelta(seconds=30)
        self.assertEqual(reader._mismatched(engine, state), (('TMF', True),))
        for offset in (31, -1):  # past the 30 s freshness limit, or ahead of the engine clock
            self.now = observed_at + timedelta(seconds=offset)
            self.assertIsNone(reader._mismatched(engine, state), offset)

    def test_a_position_mismatch_allows_for_orders_whose_result_is_in_doubt(self):
        def order(side, status, quantity=4, filled=0):
            return SimpleNamespace(
                status=status,
                filled=filled,
                plan=SimpleNamespace(account_ref='a', instrument_id='TMF', quantity=quantity, side=side),
            )

        for status in (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING):
            with self.subTest(status=status):
                self.setUp()
                engine, base = self._mismatch_fixture()
                reader = self.reader
                self.now = reader._now = reader._started = MORNING
                reader._broker(base, 'YES')

                def ask(broker_qty, *, held=(), orders=()):
                    self.bundle.manual_runtime.observed = (
                        SimpleNamespace(account_ref='a', as_of=self.now, positions=(SimpleNamespace(instrument_id='TMF', quantity=broker_qty),)),
                    )
                    current = SimpleNamespace(environment=Environment.BROKER_SIMULATION, positions=held, orders=orders)
                    return reader._mismatched(engine, current)

                buy = (order(Side.BUY, status),)
                self.assertEqual(ask(4, orders=buy), ())
                self.assertEqual(ask(5, orders=buy), (('TMF', True),))
                self.assertEqual(ask(-1, orders=buy), (('TMF', True),))
                sell = (order(Side.SELL, status),)
                self.assertEqual(ask(-4, orders=sell), ())
                self.assertEqual(ask(-5, orders=sell), (('TMF', True),))
                self.assertEqual(ask(1, orders=sell), (('TMF', True),))
                lot = (SimpleNamespace(account_ref='a', instrument_id='TMF', quantity=1, direction=Side.BUY),)
                partial = (order(Side.BUY, status, quantity=4, filled=1),)
                self.assertEqual(ask(4, held=lot, orders=partial), ())
                self.assertEqual(ask(5, held=lot, orders=partial), (('TMF', True),))

    def test_the_loops_tell_an_exception_once_met_and_a_backup_until_a_whole_copy(self):
        faults = self.bundle.loop_faults
        self.look()
        faults.failed('alert scan', KeyError('x'))
        faults.passed('alert scan')  # half a second later, before anybody looked
        faults.failed('market poll', DomainError('kline_store_unavailable'))  # a typed answer is no fault of the loop
        faults.failed('daily backup', OSError('full'))
        self.look()
        self.assertEqual({(row.code, row.subject) for row in self.shown().values()}, {('BACKGROUND_FAULT', 'ALERTS'), ('BACKUP_FAILED', '')})
        self.look(120)
        self.assertIsNotNone(self.shown()['BACKGROUND_FAULT'].ended_at)
        self.assertIsNone(self.shown()['BACKUP_FAILED'].ended_at)
        faults.passed('daily backup')
        self.look(120)
        self.assertIsNotNone(self.shown()['BACKUP_FAILED'].ended_at)

    def test_a_dead_loop_is_told_and_without_the_trading_loop_the_engine_is_down(self):
        self.remembered('UNKNOWN')  # there is a ledger
        gone = SimpleNamespace(is_alive=lambda: False)
        self.bundle.loop_faults.threads = (('BROKER_QUERY', gone), ('TRADING', RUNNING))
        self.look(20)
        self.assertEqual({row.subject for row in self.shown().values()}, {'BROKER_QUERY'})
        self.bundle.loop_faults.threads = (('TRADING', gone),)
        self.look(20)
        self.assertEqual(self.shown()['ENGINE_FAULT'].level, 'URGENT')

    def test_the_shadow_record_stopped_or_its_thread_is_gone(self):
        store = SimpleNamespace(decisions=lambda *a: ())
        status = ['UNOBSERVED', 'shadow_late_start']
        shadow = SimpleNamespace(alive=True, recorder=SimpleNamespace(status=lambda strategy_id: tuple(status), store=store))
        self.bundle.shadow = shadow
        self.look()
        self.assertEqual(self.shown(), {})  # a day not observed is in the record, and nothing stopped
        status[:] = 'STOPPED', 'journal_failed'
        self.look()
        self.assertEqual((self.shown()['SHADOW_STOPPED'].detail_code, self.shown()['SHADOW_STOPPED'].position), ('journal_failed', 'NO'))
        status[:] = 'RECORDING', ''
        self.look(80)
        self.assertIsNotNone(self.shown()['SHADOW_STOPPED'].ended_at)
        shadow.alive = False
        self.look()
        self.assertIsNone(self.shown()['SHADOW_STOPPED'].ended_at)

    def test_the_summary_waits_for_the_judgement_of_the_shadow_record(self):
        day, store = MORNING.date(), ShadowStore(self.root / 'market' / 'shadow_record.sqlite3')
        self.addCleanup(store.close)
        self.bundle.shadow = SimpleNamespace(alive=True, recorder=SimpleNamespace(status=lambda strategy_id: ('RECORDING', ''), store=store))
        self.look()
        self.now = datetime.combine(day, time(13, 55), TAIPEI)
        self.look()
        self.assertEqual(self.notices.view(NoticeQuery('SUMMARY')).summary_dates, ())
        self.now = datetime.combine(day, time(14, 30), TAIPEI)
        self.look()
        summary = self.notices.view(NoticeQuery('SUMMARY')).summary
        self.assertEqual((summary.complete, {row.shadow_net_pnl for row in summary.strategies}), (False, {None}))
        for strategy_id in SHADOW_STRATEGIES:
            status = ('UNOBSERVED', 'shadow_late_start') if strategy_id == 'ES10' else ('OBSERVED', '')
            store.finalize(day, strategy_id, strategy_version(strategy_id), *status, (), {0: (D(1),) * 4})
        self.look(60)
        summary = self.notices.view(NoticeQuery('SUMMARY')).summary
        found = {row.strategy_id: (row.model_net_pnl, row.shadow_net_pnl) for row in summary.strategies}
        self.assertEqual((summary.complete, found), (True, {'DS18': (0, 0), 'ES10': (0, None), 'ES18': (0, 0)}))
        self.assertEqual(summary.differences, (('ES10', 'UNOBSERVED'),))
        closes = self.notices.view(NoticeQuery('CLOSES')).closes
        self.assertEqual([(row.strategy_id, row.source, row.trade_date) for row in closes], [('DS18', 'SHADOW', day), ('ES18', 'SHADOW', day)])

    def test_nobody_watching_is_seen(self):
        self.assertEqual(self.notices.view(NoticeQuery()).state, 'WAITING')
        self.look()
        with patch('quantlab.trading.runtime.notices.monotonic', lambda: self.notices._since + 31):
            board = self.notices.view(NoticeQuery())
        self.assertEqual((board.state, board.code), ('STOPPED', 'notice_thread_stopped'))

    def test_a_closing_program_tells_nothing(self):
        self.bundle.closing = True
        self.bundle.loop_faults.threads = (('TRADING', SimpleNamespace(is_alive=lambda: False)),)
        self.look(60)
        self.assertEqual(self.shown(), {})

    def test_the_backup_loop_reports_to_the_notices(self):
        faults, stopped = LoopFaults(), Event()
        outcomes = [OSError('full'), None, Path('copy')]
        seen = []

        def copy(root, day):
            seen.append(faults.failing.get('BACKUP'))
            outcome = outcomes.pop(0)
            if not outcomes:
                stopped.set()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(server, 'copy_day', copy), patch.object(server, '_BACKUP_CHECK_SECONDS', 0.001), self.assertLogs(level='ERROR'):
            worker = Thread(target=server._backup_daily, args=(Path('engine'), stopped, faults), daemon=True)
            worker.start()
            worker.join(5)
        self.assertEqual((seen, faults.failing['BACKUP']), ([None, True, True], False))  # "there is one of today" cures nothing


class ShadowCloseTests(Program):
    """S1, with the real store and the real comparison of M12-A."""

    FIRST, SECOND = date(2026, 12, 21), date(2026, 12, 22)

    def record(self):
        store = ShadowStore(self.root / 'market' / 'shadow_record.sqlite3')
        self.addCleanup(store.close)
        self.bundle.shadow = SimpleNamespace(alive=True, recorder=SimpleNamespace(status=lambda strategy_id: ('RECORDING', ''), store=store))
        self.entry = shadow_events.ShadowEvent('ENTER', self.FIRST, self.FIRST, 'es10', 1, 0, D(20001))
        self.leave = shadow_events.ShadowEvent('EXIT', self.FIRST, self.SECOND, 'es10', 1, 0, D(20199), 'rule_exit', 1, D(1))
        self.decide(store, self.entry, 20000)
        self.now = datetime.combine(self.FIRST, time(9), TAIPEI)
        self.look()
        return store

    def decide(self, store, event, price):
        moment = datetime.combine(event.trade_date, time(9), TAIPEI)
        event = replace(event, net_pnl=None)
        store.add_decision(shadow_events.ShadowDecision('ES10', strategy_version('ES10'), 'p', 'c', -1, event, D(price), moment, moment, D(0)))

    def judge(self, store, day, *events, status='OBSERVED'):
        prices = {0: (D(20000),) * 4, 299: (D(20000), D(20000), D(20000), D(20100))}
        for strategy_id in SHADOW_STRATEGIES:
            store.finalize(day, strategy_id, strategy_version(strategy_id), status, '', events if strategy_id == 'ES10' else (), prices)

    def points(self):
        rows = self.notices.view(NoticeQuery('CLOSES')).closes
        return {row.trade_date: (row.unrealized, row.equity) for row in rows if row.strategy_id == 'ES10'}

    def at(self, day, hour, minute, seconds=60):
        self.now = datetime.combine(day, time(hour, minute), TAIPEI)
        self.look(seconds)

    def expected(self):
        value = shadow_events.round_trip_net('ES10', 1, D(20001), D(20099), 1)
        self.assertEqual(value, 910)
        return value, value

    def test_judged_on_the_same_day(self):
        store = self.record()
        self.judge(store, self.FIRST, self.entry)
        self.at(self.FIRST, 13, 56)
        self.assertEqual(self.points(), {self.FIRST: self.expected()})

    def test_judged_when_the_next_day_already_left_the_trade(self):
        store = self.record()
        self.at(self.FIRST, 14, 31)
        self.decide(store, self.leave, 20200)
        self.at(self.SECOND, 13, 51)
        self.judge(store, self.FIRST, self.entry)
        self.look(60)
        self.assertEqual(self.points(), {})  # the trade is not decided yet: no point, and above all no zero
        self.assertFalse(self.notices.view(NoticeQuery('SUMMARY', self.FIRST)).summary.complete)
        self.judge(store, self.SECOND, self.leave)
        self.at(self.SECOND, 14, 5)
        self.assertEqual(self.points()[self.FIRST], self.expected())
        self.assertEqual(self.points()[self.SECOND][0], 0)
        summary = self.notices.view(NoticeQuery('SUMMARY', self.FIRST)).summary
        self.assertEqual((summary.complete, {row.strategy_id: row.shadow_net_pnl for row in summary.strategies}['ES10']), (True, 0))

    def test_a_next_day_that_nobody_saw_leaves_it_unknown(self):
        store = self.record()
        self.decide(store, self.leave, 20200)
        self.judge(store, self.FIRST, self.entry)
        self.judge(store, self.SECOND, self.leave, status='UNOBSERVED')
        self.at(self.SECOND, 14, 5)
        self.assertEqual(self.points(), {})


class DecidedExitTests(unittest.TestCase):
    """B2: what the strategy decides at a close, asked with the rules of the engine while the engine itself is not asking."""

    def setUp(self):
        self.now = datetime(2026, 12, 24, 10, tzinfo=TAIPEI)
        self.engine = SimpleNamespace(clock=SimpleNamespace(now=lambda: self.now), history={}, calendar=built_in_calendar(), automatic_minute_bars={})
        self.watch = ExitWatch(None, frozenset)
        self.lot = SimpleNamespace(
            lot_id='lot', instrument_id='X', holding_origin=date(2026, 12, 22), direction=Side.BUY, policy=SimpleNamespace(min_days=0), quantity=1
        )
        self.record = SimpleNamespace(
            strategy_id='s',
            version=1,
            parameters=SimpleNamespace(bar_interval='1d', research_model='ES10'),
            form=SimpleNamespace(allocation=D(1), risk_fraction=D(1)),
        )
        self.state = self.states()

    def states(self, paused=True, evaluations=()):
        automatic = SimpleNamespace(auto_paused=paused, evaluations=evaluations)
        return SimpleNamespace(trading_day=self.now.date(), automatic=automatic, orders=())

    def decided(self, state=None):
        return self.watch._decided(self.engine, state or self.state, self.lot, self.record, self.engine.calendar, self.now)

    def model(self, position, kind='HOLD', last=date(2026, 12, 23)):
        action = SimpleNamespace(kind=kind, reason='rule_exit')
        result = SimpleNamespace(last_date=last, position=position and SimpleNamespace(side=position), action=action), SimpleNamespace()
        return patch.object(notice_exits.ResearchStrategyBoard, 'evaluate_model', return_value=result), patch.object(
            notice_exits, '_today_session_complete', return_value=True
        )

    def test_the_daily_model_left_while_nobody_asked_it(self):
        for position, kind, expected in ((1, 'HOLD', False), (1, 'EXIT', True), (None, 'HOLD', True), (-1, 'HOLD', True)):
            with self.subTest(position=position, kind=kind):
                self.setUp()
                board, whole = self.model(position, kind)
                with board as asked, whole:
                    self.assertEqual([self.decided(), self.decided()], [expected] * 2)
                self.assertEqual(asked.call_count, 1)  # a second of work, once a day

    def test_a_model_without_its_history_is_asked_again_and_says_nothing_meanwhile(self):
        board, whole = self.model(None, last=date(2026, 12, 22))
        with board as asked, whole:
            self.assertFalse(self.decided())
            self.assertFalse(self.decided())
            self.now += timedelta(minutes=5)
            self.assertFalse(self.decided())
            self.assertEqual(asked.call_count, 2)
        board, whole = self.model(None)
        self.now += timedelta(minutes=5)
        with board, patch.object(notice_exits, '_today_session_complete', return_value=False):
            self.assertFalse(self.decided())  # minutes of that day are missing
        self.now += timedelta(minutes=5)
        with board, whole:
            self.assertTrue(self.decided())

    def test_the_decision_the_engine_made_itself_stands(self):
        cursor = EvaluationCursor('s', 1, 'X', '1d', datetime(2026, 12, 23, 13, 45, tzinfo=TAIPEI))
        done = self.states(evaluations=(SimpleNamespace(phase='COMPLETED', cursor=cursor),))
        with patch.object(notice_exits.ResearchStrategyBoard, 'evaluate_model', side_effect=AssertionError('asked')):
            self.assertFalse(self.decided(done))
            self.lot.lot_id, self.lot.holding_origin = 'new', self.now.date()  # entered this morning
            self.assertFalse(self.decided())

    def test_a_minute_strategy_wanted_out_while_it_was_paused(self):
        self.record.parameters = SimpleNamespace(bar_interval='1m', research_model='')
        opens = self.engine.calendar.day_session(self.now.date()).opens_at
        bars = tuple(
            LiveBar('X', opens + timedelta(minutes=n), opens + timedelta(minutes=n + 1), self.now.date(), 'DAY', D(1), D(1), D(1), D(1), 1, final=True)
            for n in range(3)
        )
        self.engine.automatic_minute_bars = {'X': bars[:2]}
        asked = []
        with patch.object(notice_exits, 'exit_signal', lambda record, history, end: asked.append(end) or end == bars[1].end):
            self.assertTrue(self.decided())
            self.engine.automatic_minute_bars = {'X': bars}
            self.assertTrue(self.decided())  # it is still due although the signal has gone
            self.assertEqual(asked, [bars[1].end, bars[2].end])
            self.assertFalse(self.decided(self.states(paused=False)))  # running, the engine decides on each bar
            self.assertFalse(self.decided())  # and what was missed before is its business

    def test_an_official_daily_strategy_wanted_out_while_nobody_asked_it(self):
        """Which history it is asked for, and that no bar from after the close of the day before counts."""
        self.now, self.engine.calendar = datetime(2026, 12, 24, 10, tzinfo=TAIPEI), built_in_calendar()
        previous = self.engine.calendar.day_session(date(2026, 12, 23))
        basis, early = SimpleNamespace(start=date(2026, 9, 1)), SimpleNamespace(available_at=previous.closes_at + timedelta(seconds=1))
        bars = SimpleNamespace(available_at=previous.closes_at), early
        research = object.__new__(notice_exits.ResearchResult)
        object.__setattr__(research, 'daily_basis', basis)
        self.record.research_blob, asked = 'blob', []

        class Source:
            def __init__(self, store, clock):
                pass

            def history(self, instrument_id, calendar, *, through, start):
                asked.append((instrument_id, through, start))
                return 'history'

        for wants in (True, False):
            self.watch = ExitWatch(None, frozenset)
            with (
                patch.object(notice_exits, 'is_research_model_record', return_value=False),
                patch.object(notice_exits, 'uses_official_daily', return_value=True),
                patch.object(notice_exits, 'loads', return_value=research),
                patch.object(notice_exits, 'OfficialDailyStockSource', Source),
                patch.object(notice_exits, 'prepare_daily_projection', return_value=SimpleNamespace(signals=bars)),
                patch.object(notice_exits, 'exit_signal', return_value=wants) as signal,
            ):
                self.assertEqual([self.decided(), self.decided()], [wants] * 2)
            signal.assert_called_once_with(self.record, bars[:1], previous.closes_at)  # nothing from after that close
        self.assertEqual(asked, [('X', date(2026, 12, 23), basis.start)] * 2)

    def test_the_clock_counts_for_the_bars_only_when_the_first_ones_are_missing(self):
        ends = [self.now + timedelta(minutes=n) for n in (1, 2, 4)]
        for from_open, held, over in ((True, 4, False), (False, 4, True), (True, 3, True), (False, 5, False)):
            self.assertEqual(held_bars_over(held, self.now, ends, ends[-1], from_open=from_open), over, (from_open, held))


class LocalBookTests(Program):
    """The real engine of the local simulation behind the reader."""

    def setUp(self):
        super().setUp()
        self.lab = lab_fixtures.ApplicationLifecycleTests(methodName='runTest')
        self.lab.setUp()
        self.addCleanup(self.lab.tearDown)
        self.bundle.engine = self.lab.engine

    def closes(self):
        return self.notices.view(NoticeQuery('CLOSES')).closes

    def test_a_local_day_has_its_point_once_the_owner_advanced_it(self):
        engine = self.lab.engine
        reference = self.lab.deploy()
        self.lab.submit(reference)
        fill_local_pending(engine)
        mark_risk(engine)
        day = engine.state.trading_day
        self.look()
        self.assertEqual(self.closes(), ())
        equity = engine.state.performance_tracks[0].equity
        step(engine, engine.history)
        self.look()
        (point,) = self.closes()
        self.assertEqual((point.trade_date, point.source, point.equity), (day, 'LOCAL', equity))
        self.assertEqual(point.realized + point.unrealized, point.equity)
        self.assertNotEqual(point.unrealized, 0)
        step(engine, engine.history)
        step(engine, engine.history)  # nobody looked in between: neither day is made up
        self.look()
        self.assertEqual(len(self.closes()), 1)

    def test_the_book_that_was_not_seen_as_it_closed_has_no_point(self):
        engine = self.lab.engine
        self.lab.deploy()
        self.look()
        step(engine, engine.history)
        tracks = tuple(replace(row, daily_baseline=D(5)) for row in engine.state.performance_tracks)
        engine.state = replace(engine.state, performance_tracks=tracks)
        self.look()
        self.assertEqual(self.closes(), ())

    def test_a_position_of_the_local_simulation_has_no_broker_to_lose(self):
        """S5"""
        self.lab.submit(self.lab.deploy())
        fill_local_pending(self.lab.engine)
        self.bundle.sinopac_connection = owner()
        self.look(30)
        self.bundle.sinopac_connection = owner('DISCONNECTED', False, 'not_connected')
        self.look(600)
        self.assertEqual({row.level for row in self.shown().values()} - {'INFO'}, set())

    def test_position_and_orders(self):
        engine, reader = self.lab.engine, self.reader
        self.assertEqual(reader._position(engine.state), 'NO')
        self.lab.submit(self.lab.deploy())
        order = engine.state.orders[-1]
        doubt = replace(engine.state, orders=(replace(order, status=OrderStatus.UNKNOWN),))
        self.assertEqual((reader._position(doubt), reader._entries(doubt)), ('UNKNOWN', ((order.plan.instrument_id,), ())))
        fill_local_pending(engine)
        self.assertEqual(reader._position(engine.state), 'YES')

    def test_a_daily_exit_that_was_due_and_is_not_out(self):
        engine, reader = self.lab.engine, self.reader
        self.lab.submit(self.lab.deploy())
        fill_local_pending(engine)
        lot, now = engine.state.positions[0], engine.clock.now()

        @dataclass(frozen=True)
        class Intent:
            phase: str
            not_before: datetime
            action: str = 'EXIT'
            lot_id: str = lot.lot_id
            instrument_id: str = lot.instrument_id

        def found(phase, before):
            intents = SimpleNamespace(intents=(Intent(phase, now + timedelta(hours=before)),))
            state = SimpleNamespace(**{**vars(engine.state), 'automatic': SimpleNamespace(forced_attempts=(), daily=intents)})
            exits, sending, known = reader._exits(engine, state)
            self.assertTrue(known)
            return [code for _instrument, code in exits], [code for _instrument, code in sending]

        self.assertEqual(found('READY', 1), ([], []))  # tomorrow's
        self.assertEqual(found('DISPATCHED', -1), ([], []))
        for phase in ('READY', 'EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER'):
            self.assertEqual(found(phase, -1), (['EXIT_UNSENT'], []), phase)
        self.assertEqual(found('UNKNOWN', -1), (['EXIT_UNKNOWN'], []))
        self.assertEqual(found('CLAIMED', -1), ([], ['EXIT_UNKNOWN']))  # on its way; the rules wait before they doubt it


class RealEngineTests(unittest.TestCase):
    def test_a_screen_asks_a_real_engine_process(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        with OfflineDailyNoticeEngine():
            facade = trading_runtime.ensure_engine(Path(folder.name).resolve() / 'isolated')
            self.assertIn(facade.notices(NoticeQuery()).state, ('WAITING', 'RECORDING'))
            deadline = monotonic() + 20
            while (board := facade.notices(NoticeQuery())).state != 'RECORDING' and monotonic() < deadline:
                sleep(0.2)
            self.assertEqual((board.state, board.code, board.notices), ('RECORDING', '', ()))
            for kind in ('HISTORY', 'SUMMARY', 'CLOSES'):
                self.assertEqual(facade.notices(NoticeQuery(kind)).state, 'RECORDING')
        receipt = Path(folder.name) / 'isolated' / RECEIPT
        self.assertEqual(receipt.read_text(encoding='ascii'), 'OFFLINE_DAILY_REFUSED')


class IndexFreshnessTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store, session = KlineStore(Path(folder.name) / 'klines.sqlite3'), MarketSession()
        self.addCleanup(store.close)
        history = HistorySync(store, session, now=lambda: self.now, autostart=False)
        self.addCleanup(history.close)
        self.now = self.at(9, 30)
        self.session = session
        self.service = MarketTerminalService(store, history, session, lambda: FIXED_INDICES, now=lambda: self.now)
        session.connected = True
        self.service.connected()

    @staticmethod
    def at(hour, minute=0, second=0, day=24):
        return datetime.combine(MORNING.date().replace(day=day), time(hour, minute, second), TAIPEI)

    def tick(self, moment):
        self.now = moment
        self.session.pending = [Tick(FIXED_INDICES[0].instrument_id, D(20000), 1, moment, moment, moment.date(), source='SHIOAJI')]
        self.service.poll()

    def test_it_is_the_judgement_of_the_quote_table_except_before_the_first_minute_is_over(self):
        self.assertEqual(self.service.index_freshness(), 'UNKNOWN')
        self.tick(self.at(9, 30))
        for moment, expected in (
            (self.at(9, 30, 5), 'LIVE'),
            (self.at(9, 30, 30), 'DELAYED'),
            (self.at(9, 31, 1), 'STOPPED'),
            (self.at(13, 31), 'CLOSED'),
            (self.at(9, 0, 30, day=28), 'UNKNOWN'),  # the last trade is of the day before
            (self.at(9, 1, 30, day=28), 'STOPPED'),
        ):
            self.now = moment
            self.assertEqual(self.service.index_freshness(), expected, moment)
            view = next(row for row in self.service.views() if row.instrument_id == FIXED_INDICES[0].instrument_id)
            self.assertIn(view.health.freshness, (expected, 'STOPPED'))


class NoWayBackTests(Program):
    """From what the notices hold there is no way to the program, and nothing they load can create, submit or cancel an order."""

    MODULES = (
        'quantlab.trading.domain.notices',
        'quantlab.trading.application.notice_contracts',
        'quantlab.trading.application.notice_center',
        'quantlab.trading.adapters.storage.notice_store',
        'quantlab.trading.runtime.notices',
    )

    def test_nothing_the_notices_hold_leads_to_the_program(self):
        engine = self.bundle.engine = SimpleNamespace(storage_failed=False, state=None)
        self.bundle.engine = None
        self.look(60)
        self.bundle.loop_faults.failed('market poll', KeyError('x'))
        self.look(60)
        found = reachable(self.notices)
        self.assertTrue(any(value is self.notices.center.store for value in found))  # the walk really goes in
        forbidden = {'engine': engine, 'reader': self.reader, **vars(self.bundle), 'bundle': self.bundle}
        for own in ('notices', 'closing', 'control_failed', 'kline_store', 'engine', 'sinopac_connection', 'manual_runtime', 'shadow'):
            forbidden.pop(own)
        self.assertEqual([name for name, value in forbidden.items() if any(other is value for other in found)], [])

    def test_the_walk_would_find_a_way_back(self):
        self.notices.center.settlement = lambda day: self.bundle
        self.assertTrue(any(value is self.bundle for value in reachable(self.notices)))

    def test_what_they_load_has_no_order_path(self):
        graph = import_graph(*self.MODULES)
        self.assertIn('quantlab.trading.application.shadow_contracts', graph)
        trading = {name for name in graph if name.startswith('quantlab.trading.')}
        allowed = {
            *self.MODULES,
            'quantlab.trading.adapters',
            'quantlab.trading.adapters.storage',
            'quantlab.trading.application',
            'quantlab.trading.application.codec',
            'quantlab.trading.application.errors',
            'quantlab.trading.application.shadow_contracts',
            'quantlab.trading.domain',
            'quantlab.trading.domain.calendar',
            'quantlab.trading.domain.intraday_models',
            'quantlab.trading.domain.live_bars',
            'quantlab.trading.domain.research_strategies',
            'quantlab.trading.domain.shadow_events',
            'quantlab.trading.domain.ticks',
            'quantlab.trading.domain.validation',
            'quantlab.trading.runtime',
            'quantlab.trading.runtime.sinopac_calendar',
        }
        self.assertEqual(trading - allowed, set())

    def test_the_reader_calls_nothing_that_changes_the_program(self):
        """It is handed the program, so what it may call is written down here; the rehearsal proves that a look changes nothing."""
        sources = [(ROOT / 'quantlab/trading/runtime' / name).read_text(encoding='utf-8') for name in ('notice_reader.py', 'notice_exits.py')]
        tree = ast.parse('\n'.join(sources))
        called = {node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        assigned = {
            ast.unparse(target)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, (ast.Attribute, ast.Subscript))
        }
        self.assertTrue(
            all(target.startswith(('self._', 'points[', 'found[')) or target in ('self.bundle', 'self.store', 'self.settlement_days') for target in assigned),
            assigned,
        )
        words = {part for name in called for part in name.lower().split('_')}
        forbidden = {'submit', 'cancel', 'execute', 'resume', 'reconcile', 'pump', 'poll', 'persist', 'fence', 'refresh', 'snapshot', 'quote', 'exit', 'lock'}
        self.assertEqual(words & forbidden, {'snapshot', 'lock', 'exit'} & words)
        own = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        self.assertTrue({name for name in called if {'snapshot', 'lock', 'exit'} & set(name.lower().split('_'))} <= own)


class NoticePublicationGuardTests(unittest.TestCase):
    """Post-lock 8s deadline, online owner/selection changes, and out-of-order failures never leak stale notice facts."""

    def _ready_case(self):
        import test_manual_runtime_integration as integration

        case = integration.ManualRuntimeIntegrationTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.ready()
        case.bundle.market_terminal.now = case.clock.now
        reader = NoticeReader(case.bundle)
        case.bundle.notices.turn(reader)
        return case, reader

    @staticmethod
    def _deliver_one_sided_book(case):
        # A real current-lease tick/book with an absent bid. The reader itself is untouched.
        from quantlab.trading.adapters.shioaji.market_data import OneSidedQuote

        case.market.pair(bid=0)
        case.assertIsInstance(case.bundle.manual_runtime.adapter.stream_quotes((case.spec.instrument_id,))[case.spec.instrument_id], OneSidedQuote)

    def test_post_lock_deadline_expiry_rejects_observed_refusals_and_unrecognized(self):
        from quantlab.trading.runtime import manual_trading as manual_module

        case, reader = self._ready_case()
        bundle, manual, clock, native = case.bundle, case.bundle.manual_runtime, case.clock, case.native
        original_lock = bundle.lock
        before_facts = manual.notice_facts
        self.assertEqual((before_facts.stamp, before_facts.quote_refusals, before_facts.unrecognized), (manual.stamp, {}, False))

        # 1. Successful account read + mismatch + OneSidedQuote, but lock wait crosses the 8s deadline.
        clock.value += timedelta(seconds=16)
        native.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='TMFL6', direction='Buy', quantity=1, price=25000)]
        self._deliver_one_sided_book(case)
        stamp = {'now': 100.0, 'delayed': False}

        class ExpireOnBundleLock:
            def __enter__(self):
                original_lock.__enter__()
                if not stamp['delayed']:
                    stamp['now'] = 109.0
                    stamp['delayed'] = True
                return self

            def __exit__(self, *exc):
                return original_lock.__exit__(*exc)

        bundle.lock = ExpireOnBundleLock()
        try:
            with patch.object(manual_module, 'monotonic', lambda: stamp['now']):
                manual.refresh()
        finally:
            bundle.lock = original_lock

        self.assertTrue(stamp['delayed'])
        self.assertEqual(manual.notice_facts, before_facts)
        self.assertEqual(manual.quote_refusals, {})
        self.assertEqual(manual.observed, before_facts.observed)
        self.assertEqual(reader._mismatched(bundle.engine, bundle.engine.state), ())

        # 2. Failed account read with UNRESOLVED_POSITION + OneSidedQuote, lock wait crosses 8s after _failed().
        clock.value += timedelta(seconds=16)
        native.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='UNKNOWN99', direction='Buy', quantity=1, price=25000)]
        self._deliver_one_sided_book(case)
        stamp2 = {'now': 100.0, 'after_failed': False, 'delayed': False}
        original_failed = manual._failed

        def track_failed(*args, **kwargs):
            result = original_failed(*args, **kwargs)
            stamp2['after_failed'] = True
            return result

        class ExpireAfterFailClosed:
            def __enter__(self):
                original_lock.__enter__()
                if stamp2['after_failed'] and not stamp2['delayed']:
                    stamp2['now'] = 109.0
                    stamp2['delayed'] = True
                return self

            def __exit__(self, *exc):
                return original_lock.__exit__(*exc)

        bundle.lock = ExpireAfterFailClosed()
        manual._failed = track_failed
        try:
            with patch.object(manual_module, 'monotonic', lambda: stamp2['now']):
                manual.refresh()
        finally:
            bundle.lock = original_lock
            manual._failed = original_failed

        self.assertTrue(stamp2['delayed'])
        self.assertEqual(manual.notice_facts, before_facts)
        self.assertFalse(manual.unrecognized)
        self.assertEqual(manual.quote_refusals, {})
        self.assertIs(reader._unrecognized(), False)

        # 3. Positive control: within 8s deadline on the verified current owner, genuine mismatch still alerts.
        native.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='TMFL6', direction='Buy', quantity=1, price=25000)]
        clock.value += timedelta(seconds=16)
        case.market.pair()
        with patch.object(manual_module, 'monotonic', lambda: 100.0):
            manual.refresh()
        self.assertEqual(manual.error, 'reconciliation_required')
        self.assertEqual(manual.notice_facts.stamp, manual.stamp)
        self.assertEqual(reader._mismatched(bundle.engine, bundle.engine.state), ((case.spec.instrument_id, True),))
        bundle.notices.turn(reader)
        clock.value += timedelta(seconds=11)
        bundle.notices.turn(reader)
        active = {row.code: row for row in bundle.notices.view(NoticeQuery()).notices if row.ended_at is None}
        self.assertIn('POSITION_MISMATCH', active)
        self.assertEqual((active['POSITION_MISMATCH'].level, active['POSITION_MISMATCH'].action_code), ('URGENT', 'CLOSE_AT_BROKER'))

    def test_online_owner_or_selection_switch_without_disconnect_blocks_stale_notice_facts(self):
        for mode in ('selection_change', 'owner_replacement'):
            with self.subTest(mode=mode):
                case, reader = self._ready_case()
                bundle, owner, manual, clock, native = case.bundle, case.bundle.sinopac_connection, case.bundle.manual_runtime, case.clock, case.native
                # Produce verified mismatch + OneSidedQuote on the first owner/selection.
                clock.value += timedelta(seconds=16)
                native.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='TMFL6', direction='Buy', quantity=1, price=25000)]
                self._deliver_one_sided_book(case)
                manual.refresh()
                self.assertEqual(reader._mismatched(bundle.engine, bundle.engine.state), ((case.spec.instrument_id, True),))
                self.assertEqual(manual.quote_refusals.get(case.spec.instrument_id), 'limit_locked')

                # Switch selection or connection owner while staying CONNECTED (NoticeReader never observes DOWN).
                if mode == 'selection_change':
                    owner.selected = ('sinopac-other-account',)
                    owner._view = replace(owner._view, revision=owner._view.revision + 1)
                else:
                    owner.shared = SimpleNamespace(callback_errors=0)
                    owner.publish(generation='fake-login-b', phase='CONNECTED')

                self.assertEqual(reader._broker(bundle.engine.state, 'YES'), ('UP', ''))
                self.assertIsNone(reader._mismatched(bundle.engine, bundle.engine.state))
                self.assertEqual(reader._quotes(bundle.engine, bundle.engine.state), {})
                self.assertIsNone(reader._unrecognized())
                self.assertEqual(reader._reconciliation(bundle.engine, bundle.engine.state, 'UP'), '')

                bundle.notices.turn(reader)
                clock.value += timedelta(seconds=12)
                bundle.notices.turn(reader)
                codes = {row.code for row in bundle.notices.view(NoticeQuery()).notices if row.level != 'INFO'}
                self.assertFalse({'POSITION_MISMATCH', 'QUOTE_LIMIT_LOCKED', 'POSITION_UNRECOGNIZED'} & codes, codes)
                case.doCleanups()

    def test_out_of_order_owner_change_during_failed_round_does_not_leak_unrecognized_or_refusals(self):
        case, reader = self._ready_case()
        bundle, owner, manual, clock, native = case.bundle, case.bundle.sinopac_connection, case.bundle.manual_runtime, case.clock, case.native
        before_facts = manual.notice_facts
        clock.value += timedelta(seconds=16)
        native.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='UNKNOWN99', direction='Buy', quantity=1, price=25000)]
        self._deliver_one_sided_book(case)
        original_lock = bundle.lock
        original_failed = manual._failed
        state = {'after_failed': False, 'switched': False}

        def track_failed(*args, **kwargs):
            result = original_failed(*args, **kwargs)
            state['after_failed'] = True
            return result

        class SwitchOwnerOnLock:
            def __enter__(self):
                original_lock.__enter__()
                if state['after_failed'] and not state['switched']:
                    state['switched'] = True
                    owner.publish(generation='fake-login-c', phase='CONNECTED')
                return self

            def __exit__(self, *exc):
                return original_lock.__exit__(*exc)

        bundle.lock = SwitchOwnerOnLock()
        manual._failed = track_failed
        try:
            manual.refresh()
        finally:
            bundle.lock = original_lock
            manual._failed = original_failed

        self.assertTrue(state['switched'])
        self.assertEqual(manual.notice_facts, before_facts)
        self.assertFalse(manual.unrecognized)
        self.assertEqual(manual.quote_refusals, {})
        self.assertEqual(reader._broker(bundle.engine.state, 'YES'), ('UP', ''))
        self.assertIsNone(reader._unrecognized())
        self.assertEqual(reader._quotes(bundle.engine, bundle.engine.state), {})

    def test_intervening_complete_publication_for_another_owner_cannot_leak_refusal_to_old_reader(self):
        """Deterministic no-sleep regression: a complete publication for Owner B landing after Owner A's
        notice_facts snapshot is read must never leak Owner B's refusals (or clear Owner A's refusals) into Owner A."""
        from quantlab.trading.domain.models import HoldingKind, HoldingPolicy, PositionLot

        case, reader = self._ready_case()
        bundle, manual, clock = case.bundle, case.bundle.manual_runtime, case.clock
        engine = bundle.engine
        spec_id = case.spec.instrument_id
        stamp_a = manual.stamp
        stamp_b = ('fake-login-b', stamp_a[1] + 1, ('sinopac-other-account',), SimpleNamespace(callback_errors=0))
        self.assertEqual(reader._broker_stamp, stamp_a)

        # The known fixture price must come from actual post-ACK events. Let it age
        # naturally before the held projection; no synthetic fresh price or receipt.
        clock.value += timedelta(seconds=5)
        case.market.pair()
        bundle.poll_ports()
        # Construct a held position and stale quote so _quotes() evaluates refusals deterministically.
        day = engine.state.trading_day
        opens = engine.calendar.day_session(day).opens_at
        clock.value = opens + timedelta(minutes=15)
        policy = HoldingPolicy(HoldingKind.INTRADAY, 0, 0)
        lot = PositionLot('lot-1', case.alias, spec_id, 'strat-1', 1, policy, 1, D('25000'), day, 0, holding_origin_trade_date=day)
        held_state = replace(engine.state, positions=(lot,))
        stale_quote = engine.quotes[spec_id]
        self.assertGreaterEqual(clock.now() - stale_quote.source_at, timedelta(minutes=2))
        self.assertGreaterEqual(clock.now() - stale_quote.received_at, timedelta(minutes=2))

        class InterveningPublicationProxy:
            """Publishes Owner B's complete facts immediately when Owner A reads notice_facts (no sleeps)."""

            def __init__(self, target, publish_next):
                self._target = target
                self._publish_next = publish_next
                self.triggered = False

            def __getattr__(self, name):
                if name == 'notice_facts' and not self.triggered:
                    self.triggered = True
                    snapshot = self._target.notice_facts
                    self._publish_next()
                    return snapshot
                return getattr(self._target, name)

        # 1. Forward case: Owner A has no refusal ({}); Owner B completes a full publication with LIMIT_LOCKED.
        obs_a = (SimpleNamespace(account_ref=case.alias, as_of=clock.value, positions=()),)
        obs_b = (SimpleNamespace(account_ref=case.alias, as_of=clock.value, positions=(SimpleNamespace(instrument_id=spec_id, quantity=9),)),)
        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={}, unrecognized=False)
        proxy_forward = InterveningPublicationProxy(
            manual,
            lambda: manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={spec_id: 'limit_locked'}, unrecognized=True),
        )
        got_refusals = reader._refusals(proxy_forward)
        self.assertTrue(proxy_forward.triggered)
        self.assertEqual(manual.notice_facts.stamp, stamp_b)
        self.assertEqual(got_refusals, {}, f'Owner B refusal leaked into Owner A ({stamp_a!r} vs {stamp_b!r}): {got_refusals!r}')

        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={}, unrecognized=False)
        proxy_quotes_forward = InterveningPublicationProxy(
            manual,
            lambda: manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={spec_id: 'limit_locked'}, unrecognized=True),
        )
        with patch.object(bundle, 'manual_runtime', proxy_quotes_forward):
            quote_result = reader._quotes(engine, held_state)
        self.assertTrue(proxy_quotes_forward.triggered)
        self.assertEqual(quote_result['locked'], (), f'Owner B LIMIT_LOCKED leaked into Owner A _quotes: {quote_result!r}')

        # 2. Reverse case: Owner A has LIMIT_LOCKED; Owner B completes a full publication clearing refusals to {}.
        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={spec_id: 'limit_locked'}, unrecognized=False)
        proxy_reverse = InterveningPublicationProxy(
            manual,
            lambda: manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={}, unrecognized=False),
        )
        got_reverse = reader._refusals(proxy_reverse)
        self.assertTrue(proxy_reverse.triggered)
        self.assertEqual(got_reverse, {spec_id: 'limit_locked'})

        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={spec_id: 'limit_locked'}, unrecognized=False)
        proxy_quotes_reverse = InterveningPublicationProxy(
            manual,
            lambda: manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={}, unrecognized=False),
        )
        with patch.object(bundle, 'manual_runtime', proxy_quotes_reverse):
            quote_reverse = reader._quotes(engine, held_state)
        self.assertTrue(proxy_quotes_reverse.triggered)
        self.assertEqual(quote_reverse['locked'], ((spec_id, True),))

        # 3. Adjacent _observed_rows and _unrecognized audit under the same deterministic intervening publication.
        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={}, unrecognized=False)
        proxy_obs = InterveningPublicationProxy(
            manual,
            lambda: manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={spec_id: 'limit_locked'}, unrecognized=True),
        )
        self.assertEqual(reader._observed_rows(proxy_obs), obs_a)
        self.assertTrue(proxy_obs.triggered)

        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={}, unrecognized=False)
        proxy_unrec = InterveningPublicationProxy(
            manual,
            lambda: manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={spec_id: 'limit_locked'}, unrecognized=True),
        )
        with patch.object(bundle, 'manual_runtime', proxy_unrec):
            self.assertIs(reader._unrecognized(), False)
        self.assertTrue(proxy_unrec.triggered)

        # 4. Positive control: Owner A without intervening switch sees its own verified refusal.
        manual._publish_notice_facts(stamp_a, observed=obs_a, quote_refusals={spec_id: 'limit_locked'}, unrecognized=False)
        self.assertEqual(reader._refusals(manual), {spec_id: 'limit_locked'})
        self.assertEqual(reader._quotes(engine, held_state)['locked'], ((spec_id, True),))

        # 5. Stale-owner control: once Owner B is published while reader is still on stamp_a, all facts are rejected.
        manual._publish_notice_facts(stamp_b, observed=obs_b, quote_refusals={spec_id: 'limit_locked'}, unrecognized=True)
        self.assertIsNone(reader._refusals(manual))
        self.assertIsNone(reader._observed_rows(manual))
        self.assertIsNone(reader._unrecognized())
        self.assertEqual(reader._quotes(engine, held_state), {})

        # 6. Legacy no-notice_facts synthetic runtime control remains supported.
        legacy = SimpleNamespace(quote_refusals={spec_id: 'limit_locked'}, observed=obs_a, unrecognized=False, error='')
        self.assertEqual(reader._refusals(legacy), {spec_id: 'limit_locked'})
        self.assertEqual(reader._observed_rows(legacy), obs_a)
        with patch.object(bundle, 'manual_runtime', legacy):
            self.assertIs(reader._unrecognized(), False)
            self.assertEqual(reader._quotes(engine, held_state)['locked'], ((spec_id, True),))

    def test_reconciliation_intervening_owner_b_adoption_cannot_refresh_stale_owner_a(self):
        """Race 1: _reconciliation must never read mutable engine.manual_observations populated by another owner B
        after validating Owner A's notice_facts, nor treat raw/unadopted observations as adopted evidence."""
        case, reader = self._ready_case()
        bundle, owner, manual, clock = case.bundle, case.bundle.sinopac_connection, case.bundle.manual_runtime, case.clock
        engine = bundle.engine
        stamp_a = manual.stamp
        t0 = engine.manual_observations[case.alias].as_of
        self.assertEqual(reader._reconciliation(engine, engine.state, 'UP'), 'UP')
        self.assertEqual(reader._observed[case.alias], t0)

        # Advance 45s so Owner A's own adoption is stale (> 30s) and must read DOWN.
        clock.value = t0 + timedelta(seconds=45)

        class InterveningOwnerBAdoptProxy:
            def __init__(self, target):
                self._target = target
                self.triggered = False

            def __getattr__(self, name):
                if name == 'notice_facts' and not self.triggered:
                    self.triggered = True
                    snapshot = self._target.notice_facts
                    # Concurrently switch to Owner B and run a real successful ManualRuntime.refresh() + service.adopt().
                    owner.publish(generation='fake-login-b', phase='CONNECTED')
                    self._target.refresh()
                    return snapshot
                return getattr(self._target, name)

        proxy = InterveningOwnerBAdoptProxy(manual)
        with patch.object(bundle, 'manual_runtime', proxy):
            result = reader._reconciliation(engine, engine.state, 'UP')
        self.assertTrue(proxy.triggered)
        self.assertNotEqual(manual.stamp, stamp_a)
        self.assertEqual(engine.manual_observations[case.alias].as_of, clock.value)
        self.assertEqual(result, 'DOWN', f'Owner B fresh adoption leaked into stale Owner A reconciliation: {result!r}')
        self.assertEqual(reader._observed[case.alias], t0, 'Owner B timestamp must not overwrite Owner A self._observed')

        # Raw/unadopted mismatch observation must NOT masquerade as adopted evidence, while genuine mismatch still alerts.
        case2, reader2 = self._ready_case()
        bundle2, manual2, clock2, native2 = case2.bundle, case2.bundle.manual_runtime, case2.clock, case2.native
        engine2 = bundle2.engine
        t0_2 = engine2.manual_observations[case2.alias].as_of
        self.assertEqual(reader2._reconciliation(engine2, engine2.state, 'UP'), 'UP')
        clock2.value = t0_2 + timedelta(seconds=45)
        native2.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='TMFL6', direction='Buy', quantity=1, price=25000)]
        manual2.refresh()
        self.assertEqual(manual2.error, 'reconciliation_required')
        self.assertEqual(reader2._reconciliation(engine2, engine2.state, 'UP'), 'DOWN')
        self.assertEqual(reader2._mismatched(engine2, engine2.state), ((case2.spec.instrument_id, True),))

        # Positive control: once same Owner A genuinely adopts again, reconciliation returns UP.
        native2.list_positions = lambda *args, **kwargs: []
        clock2.value += timedelta(seconds=16)
        manual2.refresh()
        self.assertEqual(manual2.error, '')
        self.assertEqual(reader2._reconciliation(engine2, engine2.state, 'UP'), 'UP')

    def test_broker_mid_read_switch_to_disconnected_owner_b_never_labels_up_with_b_identity(self):
        """Race 2: _broker must capture one coherent owner+view+selection+session+shared snapshot and never label
        Owner A UP with a disconnected Owner B's stamp."""
        case, reader = self._ready_case()
        bundle, owner_a = case.bundle, case.bundle.sinopac_connection
        engine = bundle.engine
        stamp_a = case.bundle.manual_runtime.stamp
        self.assertEqual(reader._broker(engine.state, 'YES'), ('UP', ''))
        self.assertEqual(reader._broker_stamp, stamp_a)

        disconnected_view = replace(
            owner_a._view,
            generation='fake-login-b',
            revision=owner_a._view.revision + 1,
            phase='DISCONNECTED',
            error_code='session_lost',
        )
        owner_b = SimpleNamespace(_view=disconnected_view, selected=owner_a.selected, session=SimpleNamespace(connected=False), shared=None)

        class SwitchBundleOwnerMidRead:
            def __init__(self, target):
                self._target = target
                self.switched = False

            def __getattr__(self, name):
                if name == 'shared' and not self.switched:
                    self.switched = True
                    value = self._target.shared
                    bundle.sinopac_connection = owner_b
                    return value
                return getattr(self._target, name)

        proxy_owner = SwitchBundleOwnerMidRead(owner_a)
        bundle.sinopac_connection = proxy_owner
        try:
            status, code = reader._broker(engine.state, 'YES')
        finally:
            bundle.sinopac_connection = owner_a
        self.assertTrue(proxy_owner.switched)
        self.assertEqual((status, code), ('DOWN', 'session_lost'))
        self.assertIsNone(reader._broker_stamp)

        # In-place mutation of the same owner object from CONNECTED A to DISCONNECTED B mid-read also fails closed.
        self.assertEqual(reader._broker(engine.state, 'YES'), ('UP', ''))
        self.assertEqual(reader._broker_stamp, stamp_a)

        class MutateOwnerInPlaceMidRead:
            def __init__(self, target):
                self._target = target
                self._view = target._view
                self.selected = target.selected
                self.session = target.session
                self._shared = target.shared
                self.mutated = False

            @property
            def shared(self):
                if not self.mutated:
                    self.mutated = True
                    val = self._shared
                    self._view = disconnected_view
                    self.session = SimpleNamespace(connected=False)
                    self._shared = None
                    return val
                return self._shared

        mutating_owner = MutateOwnerInPlaceMidRead(owner_a)
        bundle.sinopac_connection = mutating_owner
        try:
            status2, code2 = reader._broker(engine.state, 'YES')
        finally:
            bundle.sinopac_connection = owner_a
        self.assertTrue(mutating_owner.mutated)
        self.assertEqual((status2, code2), ('DOWN', 'session_lost'))
        self.assertIsNone(reader._broker_stamp)

        # Positive control: coherent connected Owner A returns UP with exact stamp_a; callback error returns DOWN.
        self.assertEqual(reader._broker(engine.state, 'YES'), ('UP', ''))
        self.assertEqual(reader._broker_stamp, stamp_a)
        original_shared = owner_a.shared
        owner_a.shared = SimpleNamespace(callback_errors=1)
        try:
            self.assertEqual(reader._broker(engine.state, 'YES')[0], 'DOWN')
            self.assertIsNone(reader._broker_stamp)
        finally:
            owner_a.shared = original_shared

    def test_unrecognized_intervening_owner_b_refresh_cannot_clear_owner_a_operation_failed(self):
        """Race 3: _unrecognized must read error from the same immutable publication as facts.stamp; a concurrent
        Owner B successful refresh clearing runtime.error must not turn Owner A's operation_failed (None) into False."""
        case, reader = self._ready_case()
        bundle, owner, manual, clock = case.bundle, case.bundle.sinopac_connection, case.bundle.manual_runtime, case.clock
        stamp_a = manual.stamp
        self.assertEqual(reader._broker_stamp, stamp_a)

        # Transient failure on Owner A via real production query_failed().
        manual.query_failed()
        self.assertEqual(manual.error, 'operation_failed')
        self.assertIsNone(reader._unrecognized())

        class InterveningOwnerBRefreshProxy:
            def __init__(self, target, target_owner, target_clock):
                self._target = target
                self._owner = target_owner
                self._clock = target_clock
                self.triggered = False

            def __getattr__(self, name):
                if name == 'notice_facts' and not self.triggered:
                    self.triggered = True
                    snapshot = self._target.notice_facts
                    # Owner B completes a real successful ManualRuntime.refresh(), clearing runtime.error to ''.
                    self._owner.publish(generation='fake-login-b', phase='CONNECTED')
                    self._clock.value += timedelta(seconds=16)
                    self._target.refresh()
                    return snapshot
                return getattr(self._target, name)

        proxy = InterveningOwnerBRefreshProxy(manual, owner, clock)
        with patch.object(bundle, 'manual_runtime', proxy):
            got = reader._unrecognized()
        self.assertTrue(proxy.triggered)
        self.assertEqual(manual.error, '')
        self.assertNotEqual(manual.stamp, stamp_a)
        self.assertIsNone(got, f'Owner B refresh cleared Owner A operation_failed and returned {got!r} instead of None')

        # Positive & negative controls on a fresh same-owner case:
        case2, reader2 = self._ready_case()
        bundle2, owner2, manual2, clock2, native2 = (
            case2.bundle,
            case2.bundle.sinopac_connection,
            case2.bundle.manual_runtime,
            case2.clock,
            case2.native,
        )
        stamp_a2 = manual2.stamp
        # 1. Real UNRESOLVED_POSITION -> True (not hidden even if Owner B refreshes afterwards).
        clock2.value += timedelta(seconds=16)
        native2.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='UNKNOWN99', direction='Buy', quantity=1, price=25000)]
        manual2.refresh()
        self.assertIs(reader2._unrecognized(), True)
        native2.list_positions = lambda *args, **kwargs: []
        proxy_true = InterveningOwnerBRefreshProxy(manual2, owner2, clock2)
        with patch.object(bundle2, 'manual_runtime', proxy_true):
            self.assertIs(reader2._unrecognized(), True)
        self.assertTrue(proxy_true.triggered)
        self.assertNotEqual(manual2.stamp, stamp_a2)
        self.assertEqual(manual2.error, '')

        # 2. Same-owner reconciliation_required (mismatch, not unrecognized) -> False.
        case3, reader3 = self._ready_case()
        manual3, clock3, native3 = case3.bundle.manual_runtime, case3.clock, case3.native
        clock3.value += timedelta(seconds=16)
        native3.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='TMFL6', direction='Buy', quantity=1, price=25000)]
        manual3.refresh()
        self.assertEqual(manual3.error, 'reconciliation_required')
        self.assertIs(reader3._unrecognized(), False)

        # 3. Pre-validation transient failure (query_ready=False) and query_failed() both yield None until same Owner A succeeds.
        case3.bundle.sinopac_connection.query_ready = False
        clock3.value += timedelta(seconds=16)
        manual3.refresh()
        self.assertEqual(manual3.error, 'manual_account_observation_required')
        self.assertIsNone(reader3._unrecognized())
        case3.bundle.sinopac_connection.query_ready = True
        native3.list_positions = lambda *args, **kwargs: []
        clock3.value += timedelta(seconds=16)
        manual3.refresh()
        self.assertEqual(manual3.error, '')
        self.assertIs(reader3._unrecognized(), False)

        manual3.query_failed()
        self.assertIsNone(reader3._unrecognized())
        clock3.value += timedelta(seconds=16)
        manual3.refresh()
        self.assertEqual(manual3.error, '')
        self.assertIs(reader3._unrecognized(), False)

        # 4. Legacy no-notice_facts synthetic runtime fallback control.
        for unrecognized, error, expected in ((False, 'operation_failed', None), (True, 'operation_failed', True), (False, 'reconciliation_required', False)):
            legacy = SimpleNamespace(unrecognized=unrecognized, error=error)
            with patch.object(case3.bundle, 'manual_runtime', legacy):
                self.assertIs(reader3._unrecognized(), expected, (unrecognized, error))

    def test_record_notice_error_avoids_owner_io_and_locks_and_preserves_owner_and_fresh_adoption_identity(self):
        """Error recording must not call maintenance/snapshot I/O or acquire bundle/owner locks, must preserve same-owner
        transient error visibility, and must never overwrite a newer same-owner adoption or a new owner generation."""
        # 1. No maintenance/snapshot/preferences I/O and no bundle.lock/owner.lock in _record_notice_error.
        case, reader = self._ready_case()
        bundle, owner, manual, clock = case.bundle, case.bundle.sinopac_connection, case.bundle.manual_runtime, case.clock
        stamp_a = manual.stamp
        counts = {'snapshot': 0, 'pre_open': 0, 'advance_revision': 0, 'bundle_lock': 0, 'owner_lock': 0}
        original_bundle_lock = bundle.lock
        original_owner_lock = owner.lock
        original_snapshot = owner.snapshot
        original_pre_open = owner.maintenance.pre_open
        original_advance = owner.preferences.advance_revision

        class CountingLock:
            def __init__(self, inner, key):
                self._inner = inner
                self._key = key

            def __enter__(self):
                counts[self._key] += 1
                return self._inner.__enter__()

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        bundle.lock = CountingLock(original_bundle_lock, 'bundle_lock')
        owner.lock = CountingLock(original_owner_lock, 'owner_lock')
        try:
            with (
                patch.object(
                    owner, 'snapshot', side_effect=lambda *a, **kw: counts.__setitem__('snapshot', counts['snapshot'] + 1) or original_snapshot(*a, **kw)
                ),
                patch.object(
                    owner.maintenance,
                    'pre_open',
                    side_effect=lambda *a, **kw: counts.__setitem__('pre_open', counts['pre_open'] + 1) or original_pre_open(*a, **kw),
                ),
                patch.object(
                    owner.preferences,
                    'advance_revision',
                    side_effect=lambda *a, **kw: counts.__setitem__('advance_revision', counts['advance_revision'] + 1) or original_advance(*a, **kw),
                ),
            ):
                manual._record_notice_error('operation_failed', expected_stamp=stamp_a)
        finally:
            bundle.lock = original_bundle_lock
            owner.lock = original_owner_lock

        self.assertEqual(counts, {'snapshot': 0, 'pre_open': 0, 'advance_revision': 0, 'bundle_lock': 0, 'owner_lock': 0})
        self.assertEqual(manual.notice_facts.stamp, stamp_a)
        self.assertEqual(manual.notice_facts.error, 'operation_failed')
        self.assertEqual(dict(manual.notice_facts.adopted_as_of), {})
        self.assertIsNone(reader._unrecognized())

        # Same-owner recovery restores fresh adopted facts and clears error.
        clock.value += timedelta(seconds=16)
        manual.refresh()
        self.assertEqual(manual.error, '')
        self.assertEqual(manual.notice_facts.error, '')
        self.assertEqual(manual.notice_facts.adopted_as_of[case.alias], clock.value)
        self.assertIs(reader._unrecognized(), False)
        self.assertEqual(reader._reconciliation(bundle.engine, bundle.engine.state, 'UP'), 'UP')

        # Public query_failed() path also invokes zero owner snapshot/maintenance/preferences/owner_lock operations.
        qf_counts = {'snapshot': 0, 'pre_open': 0, 'advance_revision': 0, 'owner_lock': 0}
        owner.lock = CountingLock(original_owner_lock, 'owner_lock')
        try:
            with (
                patch.object(
                    owner, 'snapshot', side_effect=lambda *a, **kw: qf_counts.__setitem__('snapshot', qf_counts['snapshot'] + 1) or original_snapshot(*a, **kw)
                ),
                patch.object(
                    owner.maintenance,
                    'pre_open',
                    side_effect=lambda *a, **kw: qf_counts.__setitem__('pre_open', qf_counts['pre_open'] + 1) or original_pre_open(*a, **kw),
                ),
                patch.object(
                    owner.preferences,
                    'advance_revision',
                    side_effect=lambda *a, **kw: qf_counts.__setitem__('advance_revision', qf_counts['advance_revision'] + 1) or original_advance(*a, **kw),
                ),
            ):
                manual.query_failed()
        finally:
            owner.lock = original_owner_lock
        self.assertEqual(qf_counts, {'snapshot': 0, 'pre_open': 0, 'advance_revision': 0, 'owner_lock': 0})
        self.assertEqual(manual.notice_facts.error, 'operation_failed')
        self.assertIsNone(reader._unrecognized())

        # 2. Stale query_failed() must NOT clear truly fresh adopted facts published by a newer same-owner refresh.
        case2, reader2 = self._ready_case()
        bundle2, manual2, clock2 = case2.bundle, case2.bundle.manual_runtime, case2.clock
        original_failed2 = manual2._failed
        fresh_holder = []

        def refresh_after_failed(*args, **kwargs):
            result = original_failed2(*args, **kwargs)
            clock2.value += timedelta(seconds=16)
            manual2.refresh()
            fresh_holder.append(manual2.notice_facts)
            return result

        with patch.object(manual2, '_failed', side_effect=refresh_after_failed):
            manual2.query_failed()

        self.assertEqual(len(fresh_holder), 1)
        self.assertIs(manual2.notice_facts, fresh_holder[0])
        self.assertEqual(manual2.notice_facts.error, '')
        self.assertEqual(manual2.notice_facts.adopted_as_of[case2.alias], clock2.value)
        self.assertIs(reader2._unrecognized(), False)
        self.assertEqual(reader2._reconciliation(bundle2.engine, bundle2.engine.state, 'UP'), 'UP')

        # 3. Stale query_failed() from Owner A must NOT override Owner B's brand-new generation after refresh.
        case3, reader3 = self._ready_case()
        bundle3, owner3, manual3, clock3 = case3.bundle, case3.bundle.sinopac_connection, case3.bundle.manual_runtime, case3.clock
        stamp_a3 = manual3.stamp
        original_failed3 = manual3._failed

        def switch_to_b_and_refresh(*args, **kwargs):
            result = original_failed3(*args, **kwargs)
            owner3.publish(generation='fake-login-b', phase='CONNECTED')
            clock3.value += timedelta(seconds=16)
            manual3.refresh()
            return result

        with patch.object(manual3, '_failed', side_effect=switch_to_b_and_refresh):
            manual3.query_failed()

        self.assertNotEqual(manual3.stamp, stamp_a3)
        self.assertEqual(manual3.notice_facts.stamp, manual3.stamp)
        self.assertEqual(manual3.notice_facts.error, '')
        self.assertEqual(manual3.notice_facts.adopted_as_of[case3.alias], clock3.value)
        self.assertEqual(reader3._broker(bundle3.engine.state, 'YES'), ('UP', ''))
        self.assertIs(reader3._unrecognized(), False)
        self.assertEqual(reader3._reconciliation(bundle3.engine, bundle3.engine.state, 'UP'), 'UP')

        # 4. Stale owner/disconnect/replacement between sampling and publishing (without refresh) refuses to write.
        for reason in ('new_generation', 'selection_change', 'session_disconnected', 'callback_errors', 'owner_replaced', 'closing'):
            with self.subTest(reason=reason):
                case4, _reader4 = self._ready_case()
                bundle4, owner4, manual4 = case4.bundle, case4.bundle.sinopac_connection, case4.bundle.manual_runtime
                before4 = manual4.notice_facts
                original_failed4 = manual4._failed

                def mutate_after_failed(*args, **kwargs):
                    result = original_failed4(*args, **kwargs)
                    if reason == 'new_generation':
                        owner4.publish(generation='fake-login-c', phase='CONNECTED')
                    elif reason == 'selection_change':
                        owner4.selected = ('sinopac-other-account',)
                        owner4._view = replace(owner4._view, revision=owner4._view.revision + 1)
                    elif reason == 'session_disconnected':
                        owner4.session.connected = False
                    elif reason == 'callback_errors':
                        owner4.shared = SimpleNamespace(callback_errors=1)
                    elif reason == 'owner_replaced':
                        bundle4.sinopac_connection = SimpleNamespace(_view=owner4._view, selected=owner4.selected, session=owner4.session, shared=owner4.shared)
                    elif reason == 'closing':
                        bundle4.closing = True
                    return result

                with patch.object(manual4, '_failed', side_effect=mutate_after_failed):
                    manual4.query_failed()
                self.assertEqual(manual4.notice_facts, before4)
                bundle4.closing = False
                bundle4.sinopac_connection = owner4
                case4.doCleanups()

        # 5. Mid-validation switch between initial stamp check and pre-publish revalidation aborts the write.
        case5, _reader5 = self._ready_case()
        bundle5, owner5, manual5 = case5.bundle, case5.bundle.sinopac_connection, case5.bundle.manual_runtime
        before5 = manual5.notice_facts
        stamp_a5 = manual5.stamp

        class SwitchBeforeRevalidateProxy:
            def __init__(self, target):
                self._target = target
                self.view_reads = 0
                self.switched = False

            @property
            def _view(self):
                self.view_reads += 1
                value = self._target._view
                if self.view_reads == 2 and not self.switched:
                    self.switched = True
                    self._target.publish(generation='fake-login-d', phase='CONNECTED')
                return value

            def __getattr__(self, name):
                return getattr(self._target, name)

        proxy5 = SwitchBeforeRevalidateProxy(owner5)
        bundle5.sinopac_connection = proxy5
        manual5.owner = proxy5
        try:
            manual5._record_notice_error('operation_failed', expected_stamp=stamp_a5)
        finally:
            bundle5.sinopac_connection = owner5
            manual5.owner = owner5
        self.assertTrue(proxy5.switched)
        self.assertEqual(manual5.notice_facts, before5)


if __name__ == '__main__':
    unittest.main()
