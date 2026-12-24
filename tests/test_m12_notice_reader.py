"""M12-B: what the notices read of the program, and that nothing they hold leads back into it or to an order."""

import ast
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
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
from quantlab.trading.adapters.storage.shadow_store import ShadowStore
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.application.shadow_contracts import SHADOW_STRATEGIES
from quantlab.trading.application.workflows import fill_local_pending, mark_risk, step
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.shadow_events import strategy_version
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import FIXED_INDICES
from quantlab.trading.runtime import server
from quantlab.trading.runtime.notice_reader import NoticeReader
from quantlab.trading.runtime.notices import LoopFaults, attach_notices
from tools.owned_trading_engine import OwnedEngineProcesses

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

    def test_a_program_opened_with_a_position_in_its_book_and_never_connected(self):
        """The ledger opens with the connection, so only the last run knows of the position."""
        self.bundle.sinopac_connection = owner('DISCONNECTED', False, 'not_connected')
        self.look(600)
        self.assertEqual(self.shown(), {})
        self.notices.center._memory.position = 'YES'
        self.start()
        self.notices.center._loaded = True
        self.notices.center._memory.position = 'YES'
        self.look(290)
        self.assertEqual(self.shown(), {})  # still starting
        self.look(30)
        row = self.shown()['BROKER_DISCONNECTED']
        self.assertEqual((row.position, row.detail_code), ('UNKNOWN', 'not_connected'))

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

    def test_position_and_orders(self):
        engine, reader = self.lab.engine, self.reader
        self.assertEqual((reader._position(None), reader._position(engine.state)), ('UNKNOWN', 'NO'))
        self.lab.submit(self.lab.deploy())
        order = engine.state.orders[-1]
        doubt = replace(engine.state, orders=(replace(order, status=OrderStatus.UNKNOWN),))
        self.assertEqual((reader._position(doubt), reader._unknown_orders(doubt)), ('UNKNOWN', (order.plan.instrument_id,)))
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
            return [code for _instrument, code in reader._exits(engine, state)]

        self.assertEqual(found('READY', 1), [])  # tomorrow's
        self.assertEqual(found('DISPATCHED', -1), [])
        for phase in ('READY', 'EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER'):
            self.assertEqual(found(phase, -1), ['EXIT_UNSENT'], phase)
        for phase in ('UNKNOWN', 'CLAIMED'):
            self.assertEqual(found(phase, -1), ['EXIT_UNKNOWN'], phase)


class RealEngineTests(unittest.TestCase):
    def test_a_screen_asks_a_real_engine_process(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        with OwnedEngineProcesses():
            facade = trading_runtime.ensure_engine(Path(folder.name).resolve() / 'isolated')
            self.assertIn(facade.notices(NoticeQuery()).state, ('WAITING', 'RECORDING'))
            deadline = monotonic() + 20
            while (board := facade.notices(NoticeQuery())).state != 'RECORDING' and monotonic() < deadline:
                sleep(0.2)
            self.assertEqual((board.state, board.code, board.notices), ('RECORDING', '', ()))
            for kind in ('HISTORY', 'SUMMARY', 'CLOSES'):
                self.assertEqual(facade.notices(NoticeQuery(kind)).state, 'RECORDING')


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
        for own in ('notices', 'closing', 'control_failed', 'engine', 'sinopac_connection', 'manual_runtime', 'shadow'):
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
        tree = ast.parse((ROOT / 'quantlab/trading/runtime/notice_reader.py').read_text(encoding='utf-8'))
        called = {node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        assigned = {
            ast.unparse(target)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, (ast.Attribute, ast.Subscript))
        }
        self.assertTrue(all(target.startswith(('self._', 'points[')) or target == 'self.bundle' for target in assigned), assigned)
        words = {part for name in called for part in name.lower().split('_')}
        forbidden = {'submit', 'cancel', 'execute', 'resume', 'reconcile', 'pump', 'poll', 'persist', 'fence', 'refresh', 'snapshot', 'quote', 'exit', 'lock'}
        self.assertEqual(words & forbidden, {'snapshot', 'lock'} & words)
        own = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        self.assertTrue({name for name in called if {'snapshot', 'lock'} & set(name.lower().split('_'))} <= own)


if __name__ == '__main__':
    unittest.main()
