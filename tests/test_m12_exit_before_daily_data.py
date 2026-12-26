"""The daily data of ES10/ES18 is prepared beside the trading loop: exits and stops do not wait for it, decisions stay the same."""

from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import random
import tempfile
from threading import Event, RLock, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import test_m2_automatic_runtime as held
import test_research_model_strategies as models
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application import automatic, daily_execution
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.research_strategies import SETTLEMENT_MINUTES, TAIPEI
from quantlab.trading.runtime import daily_source_cache
from quantlab.trading.runtime.automatic import AutomaticRuntime

D = Decimal
KEY = 'TAIFEX:TMFR1'
STORED = 88
HELD = 6.0
LIMIT = 1.0


def at(day, hour, minute=0, second=0):
    return datetime.combine(day, time(hour, minute, second), TAIPEI).astimezone(timezone.utc)


class Week:
    """A deployed model on the real AutomaticRuntime.pump(), the real board and a real K-line store.

    ``direct`` reads and computes within the round, as it was done before; the others prepare beside it."""

    def __init__(self, cleanup, *, seed=0, sessions=125, direct=False, settlement=(), without=()):
        self.random = random.Random(seed)
        self.fx = fx = models._ModelFixture(cleanup)
        self.engine, self.bundle = fx.engine, fx.bundle
        self.bundle.lock = RLock()
        self.engine.daily_signal_cached_only = not direct
        self.calendar = calendar_for_instrument(self.engine.calendar, fx.front_spec)
        self.first = self.engine.state.trading_day
        self.days = [row.trade_date for row in self.calendar.sessions if row.kind == 'DAY' and row.trade_date >= self.first][:5]
        self.past = models._weekdays_ending(self.first, sessions)[:-1]
        self.settlement = frozenset(self.days[index] for index in settlement)
        self.bars, price = {}, 25000
        for day in (*self.past, *self.days):
            start = price + self.random.randint(-150, 150)
            price = start + self.random.choice((-1, 1, 1)) * self.random.randint(20, 220)
            high, low = max(start, price) + self.random.randint(5, 90), min(start, price) - self.random.randint(5, 90)
            count = SETTLEMENT_MINUTES if day in self.settlement else 300
            self.bars[day] = models._make_day_bars(day, start, high, low, price, volume=self.random.randint(5, 40), count=count)
        folder = tempfile.TemporaryDirectory()
        cleanup(folder.cleanup)
        self.store = KlineStore(Path(folder.name) / 'klines.sqlite3')
        cleanup(self.store.close)
        self.missing = [self.past[index] for index in without]
        # The evidence needs 120 sessions, the models 80; each stored one costs time.
        self.live(bar for day in self.past[-STORED:] if day not in self.missing for bar in self.bars[day])
        self.price, self.asked, self.waited, self.rows = D(25000), [], 0, []
        fx.set_time(at(self.first, 8, 55), price=self.price)
        fx.install_board([bar for day in self.past for bar in self.bars[day]])
        self.record = fx.deploy_model()
        self.start_again()
        automatic.resume_automatic(self.engine)

    def start_again(self):
        """What a new process has: no cache, no preparation. (The ledger is the subject of the restart tests.)"""
        self.board = ResearchStrategyBoard(
            self.store, lambda: self.settlement, self.fx.clock.now, download=lambda ranges: not self.asked.append((self.fx.clock.now(), ranges))
        )
        self.engine.research_model_source = self.board
        self.runtime = AutomaticRuntime(self.bundle)
        self.engine.automatic_owner_stamp = self.runtime.owner_stamp

    def live(self, bars):
        self.store.upsert(tuple(bars), source='LIVE_TICKS')

    def downloaded(self, day, bars=None):
        self.store.upsert(tuple(self.bars[day] if bars is None else bars), source='SHIOAJI_KBARS')
        self.store.mark_coverage(KEY, at(day, 8, 45), at(day, 13, 45))

    def state(self):
        state = self.engine.state
        return (
            self.engine.strategy(f'{self.record.strategy_id}:{self.record.version}').recent_signal,
            (state.automatic.auto_paused, state.automatic.reasons, state.stopped, state.issues),
            state.automatic.evaluations,
            tuple(replace(row, order_id=str(bool(row.order_id)), lot_id=str(bool(row.lot_id))) for row in state.automatic.daily.intents),
            tuple((row.plan.side, row.plan.quantity, row.plan.limit_price, row.plan.stop_price, row.plan.reduce_only, row.status) for row in state.orders),
            tuple((row.quantity, row.entry_price) for row in state.positions),
            len(self.asked),
        )

    def time(self, moment):
        self.fx.set_time(moment, price=self.price)

    def moment(self, *moment):
        """One round at this time; with late preparations as many as it takes, and those before the last one change nothing."""
        self.time(at(*moment))
        before = self.state()
        self.runtime.pump()
        end = monotonic() + 60
        while self.runtime.sources._waiting_since is not None:
            assert monotonic() < end, 'never prepared'
            asked = len(self.asked)  # by the thread that prepares
            assert self.state()[:-1] == before[:-1], 'a round that is not ready decided something'
            self.waited += 1
            sleep(0.02)
            self.runtime.pump()
            assert len(self.asked) >= asked
        self.rows.append((moment, self.state(), self.engine.transient_automatic_reason))

    def next_open(self, day):
        """The morning after: the saved signals become orders, and these are filled."""
        following = self.days[self.days.index(day) + 1]
        models.ResearchModelDecisionDispatchTests._advance_to_next_open(None, self.fx, self.calendar.day_session(following), price=self.price)
        count = len(self.engine.state.orders)
        daily_execution.dispatch_daily(self.engine)
        self.rows.append((following, self.state()))
        for order in self.engine.state.orders[count:]:
            self.fx.case.native.fill(self.fx.case.native.trades[-1], order.plan.quantity, order.plan.limit_price)

    def run(self):
        for index, day in enumerate(self.days[:4]):
            bars, following = self.bars[day], self.days[index + 1]
            self.price = D(int(bars[-1].close))
            if index == 0:
                self.moment(day, 10)
                self.moment(day, 13, 31)
            if index == 1:
                self.live(bars[120:])  # joined late, downloaded in the evening
            elif index == 2:
                self.downloaded(day, [*bars[:150], *bars[153:]])  # nobody traded for three minutes
            else:
                self.live(bars)
            for clock in ((13, 46), (13, 54, 59), (13, 55), (13, 56)):
                self.moment(day, *clock)
            if index == 1:
                self.downloaded(day)
                self.moment(day, 13, 58)
                self.moment(day, 13, 59)
            if self.missing:
                self.downloaded(self.missing.pop())
                self.moment(day, 14, 1)
                self.moment(day, 14, 2)
            if index in (0, 2):
                self.start_again()
                self.moment(day, 14, 5)
            night = at(day, 15)
            self.live((LiveBar(KEY, night, night + timedelta(minutes=1), following, 'NIGHT', *[self.price] * 4, 1, final=True),))
            for moment in ((day, 15, 2), (day, 22), (following, 8, 40)):
                self.moment(*moment)
            self.next_open(day)
        return self.rows


class SameDecisionsTests(unittest.TestCase):
    def compare(self, waits, decided, **options):
        direct = Week(self.addCleanup, direct=True, **options).run()
        self.assertLessEqual(decided, {row[1][0].partition(':')[0] for row in direct}, 'the week must have something to decide')
        for wait in waits:
            with self.subTest(wait=wait), patch.object(daily_source_cache, '_WAIT_SECONDS', wait):
                week = Week(self.addCleanup, **options)
                self.assertEqual(week.run(), direct)
                self.assertGreater(week.waited, 20) if wait == 0 else self.assertEqual(week.waited, 0)

    def test_a_week_with_a_missing_day_is_the_same_whether_prepared_in_the_round_at_once_or_late(self):
        self.compare((60, 0), {'ENTER', 'EXIT', 'HOLD', 'research_model_data_missing'}, seed=0, without=(60,))

    def test_a_week_with_a_settlement_day_is_the_same_when_prepared_late(self):
        self.compare((0,), {'ENTER', 'HOLD', 'research_model_data_missing'}, seed=2, settlement=(1,))


class BesideTheLoopTests(unittest.TestCase):
    def setUp(self):
        self.week = Week(self.addCleanup)
        self.engine, self.runtime, self.day = self.week.engine, self.week.runtime, self.week.first
        self.enterContext(patch.object(daily_source_cache, '_WAIT_SECONDS', 0.1))

    def close_the_day(self):
        self.week.live(self.week.bars[self.day])
        self.week.time(at(self.day, 13, 56))

    def hold(self):
        """The store is busy until the event is set."""
        busy, release = Event(), Event()

        def work():
            with self.week.store._lock:
                busy.set()
                release.wait(60)

        thread = Thread(target=work, daemon=True)
        thread.start()
        busy.wait(10)
        self.addCleanup(thread.join, 10)
        self.addCleanup(release.set)
        return release

    def until_ready(self):
        end = monotonic() + 60
        self.runtime.pump()
        while self.runtime.sources._waiting_since is not None:
            self.assertLess(monotonic(), end)
            sleep(0.01)
            self.runtime.pump()

    def intents(self):
        return self.engine.state.automatic.daily.intents

    def test_a_round_beside_a_busy_store_is_short_decides_nothing_keeps_its_bars_and_looks_after_the_exits(self):
        self.close_the_day()
        release, before = self.hold(), self.week.state()
        stamp = self.week.bundle.manual_runtime.stamp
        batches = [(self.engine, self.week.bundle.sinopac_connection, stamp, (bar,)) for bar in self.week.bars[self.day][:3]]
        self.runtime.queue.extend(batches)
        for _ in range(3):
            with patch.object(automatic, 'pump_automatic', wraps=automatic.pump_automatic) as exits:
                began = monotonic()
                self.runtime.pump()
                self.assertLess(monotonic() - began, LIMIT)
            exits.assert_called_once()
            self.assertEqual(self.week.state(), before)
            self.assertEqual(list(self.runtime.queue), batches)
        self.assertTrue(self.engine.state.automatic.daily.waiting_session, 'the close is no reason to pause')
        release.set()
        self.until_ready()
        self.assertEqual(list(self.runtime.queue), [])
        self.assertTrue(self.engine.state.automatic.evaluations)

    def test_the_store_is_never_asked_with_a_lock_of_the_round_in_hand(self):
        self.week.live([*self.week.bars[self.day][:150], *self.week.bars[self.day][151:]])
        self.week.downloaded(self.day, ())
        self.week.time(at(self.day, 13, 56))
        store, inside = self.week.store, []
        for name in ('last_bar', 'read', 'missing_ranges'):
            real = getattr(store, name)

            def asked(*args, name=name, real=real):
                free = []
                peer = Thread(target=lambda: free.append(self.week.bundle.lock.acquire(timeout=0.05) and not self.week.bundle.lock.release()))
                if name != 'read' or len(inside) < 5:
                    peer.start()
                    peer.join()
                    inside.append((name, free[0]))
                return real(*args)

            self.enterContext(patch.object(store, name, asked))
        self.until_ready()
        self.assertTrue(self.engine.state.automatic.evaluations, 'a minute without trades was looked up in the store')
        self.assertIn(('missing_ranges', True), inside)
        self.assertNotIn(False, [free for _, free in inside])

    def test_while_the_market_is_open_the_models_are_not_asked(self):
        with patch.object(self.week.board, 'evaluate_model', side_effect=AssertionError('nothing would use the answer')):
            self.week.time(at(self.day, 10))
            self.runtime.pump()
        self.assertIsNone(self.runtime.sources.beside)

    def test_a_long_wait_is_shown_and_ends_with_the_decision(self):
        self.close_the_day()
        release, clock = self.hold(), [monotonic()]
        with patch.object(daily_source_cache, 'monotonic', lambda: clock[0]), self.assertLogs(daily_source_cache.logger, 'WARNING') as logs:
            for seconds, shown in ((0, ''), (9, ''), (2, daily_source_cache.PREPARING), (30, daily_source_cache.PREPARING)):
                clock[0] += seconds
                self.runtime.pump()
                self.assertEqual(self.engine.transient_automatic_reason, shown)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(daily_source_cache.PREPARING, ERROR_TABLE)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        release.set()
        self.until_ready()
        self.assertEqual(self.engine.transient_automatic_reason, '')
        self.assertTrue(self.engine.state.automatic.evaluations)

    def test_what_was_prepared_too_long_ago_or_for_another_time_or_engine_is_not_decided_on(self):
        for name in ('old', 'before the last minutes had their time', 'another engine'):
            with self.subTest(name):
                self.setUp()
                self.close_the_day()
                sources = self.runtime.sources
                if name.startswith('before'):
                    self.week.fx.clock.value = at(self.day, 13, 54, 59)
                made = daily_source_cache.prepare_daily_sources(self.week.bundle, self.engine)
                self.assertIsNotNone(made.models)
                self.week.fx.clock.value = at(self.day, 13, 56)
                sources._made = (object() if name == 'another engine' else self.engine, monotonic() - (61 if name == 'old' else 0), made)
                self.hold()
                self.runtime.pump()
                self.assertEqual(self.engine.state.automatic.evaluations, ())

    def test_a_read_that_fails_after_the_decision_does_not_pause(self):
        self.close_the_day()
        self.until_ready()
        before = self.week.state()
        with patch.object(self.week.store, 'last_bar', side_effect=OSError('busy')):
            self.until_ready()
        self.assertEqual(self.week.state(), before)
        self.assertFalse(self.engine.state.automatic.auto_paused)

    def test_a_fault_of_the_preparation_reaches_the_loop_although_it_came_late(self):
        self.close_the_day()
        with patch.object(self.week.board, 'evaluate_model', side_effect=lambda *_a, **_k: (sleep(0.3), 1 / 0)):
            self.runtime.pump()
            sleep(0.6)
            with self.assertRaises(ZeroDivisionError):
                self.runtime.pump()

    def test_closing_or_another_engine_ends_the_preparation_and_drops_its_answer(self):
        for ending in ('close', 'engine'):
            with self.subTest(ending):
                self.setUp()
                self.close_the_day()
                release = self.hold()
                self.runtime.pump()
                self.assertTrue(self.runtime.sources.beside._turn.locked())
                if ending == 'close':
                    self.week.bundle.closing = True
                else:
                    self.week.bundle.engine = object()
                release.set()
                if ending == 'close':
                    self.week.store.close()
                turn = self.runtime.sources.beside._turn
                self.assertTrue(turn.acquire(timeout=30), 'the thread goes on')
                turn.release()
                self.assertIsNone(self.runtime.sources._made)


class RealLoopTests(unittest.TestCase):
    """The orders of a real broker-simulation bundle, with the models asked in every round and the store held for seconds."""

    def setUp(self):
        self.host = held.HeldSettingsFileTests()
        self.addCleanup(self.host.doCleanups)
        self.host.open_position()
        self.bundle, self.engine = self.host.bundle, self.host.engine
        board = self.bundle.research_strategies
        board.now = self.host.clock.now
        now, items = self.host.clock.now, ('ES10', D('300000'), D('.02'))
        self.enterContext(patch.object(daily_source_cache, '_model_requests', lambda engine: (board, ((*items, now()),))))
        self.enterContext(patch.object(daily_execution, 'records', lambda engine: engine.state.strategies[-1:]))
        busy = Event()

        def hold():
            with self.bundle.kline_store._lock:
                busy.set()
                self.release.wait(HELD)

        self.release, self.thread, self.busy = Event(), Thread(target=hold, daemon=True), busy

    def begin(self):
        self.thread.start()
        self.busy.wait(10)

    def end(self):
        self.assertTrue(self.thread.is_alive(), 'the store was free again')
        self.release.set()
        self.thread.join(10)

    def test_the_stop_loss_is_sent_while_the_store_is_held(self):
        self.host.fall_through_the_stop()
        before = self.host.placed()
        self.begin()
        began = monotonic()
        self.host.trade()
        self.assertEqual(self.host.placed(), before + 1)
        self.assertLess(monotonic() - began, LIMIT)
        self.end()

    def test_a_stop_pressed_beside_a_round_is_answered_while_the_store_is_held(self):
        self.begin()
        stopped = Event()
        loop = Thread(target=lambda: [self.bundle.pump() for _ in iter(stopped.is_set, True)], daemon=True)
        loop.start()
        self.addCleanup(stopped.set)
        sleep(0.2)
        began = monotonic()
        version = self.engine.state.version + self.bundle.version_offset
        receipt = self.bundle.execute(UiCommand(UiAction.STOP_NEW, version, environment=Environment.BROKER_SIMULATION, account_ref=self.host.case.alias))
        self.assertTrue(receipt.accepted, receipt.code)
        self.assertLess(monotonic() - began, LIMIT)
        stopped.set()
        loop.join(10)
        self.end()


class DailyHistoryRevisionTests(unittest.TestCase):
    """Corrected K-line history invalidates stale late preparations and cached failed-read fallbacks."""

    def setUp(self):
        self.enterContext(patch.object(daily_source_cache, '_WAIT_SECONDS', 0.1))

    def _es10_case(self):
        fx = models._ModelFixture(self.addCleanup)
        engine = fx.engine
        fx.bundle.lock = RLock()
        engine.daily_signal_cached_only = True
        today = engine.state.trading_day
        session = calendar_for_instrument(engine.calendar, fx.front_spec).day_session(today)
        _, initial = models._synthetic_entry_bars(today)
        _, corrected = models._synthetic_entry_bars(today, short_signal=True)
        self.assertEqual(len(initial), len(corrected))
        self.assertNotEqual(initial[-1].close, corrected[-1].close)
        fx.set_time(session.opens_at + timedelta(minutes=10))
        fx.install_board(initial)
        record = fx.deploy_model(model='ES10')
        automatic.resume_automatic(engine)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = KlineStore(Path(folder.name) / 'klines.sqlite3')
        self.addCleanup(store.close)
        store.upsert(tuple(initial))
        board = ResearchStrategyBoard(store, frozenset, fx.clock.now)
        engine.research_model_source = board
        runtime = AutomaticRuntime(fx.bundle)
        self.addCleanup(self._wait_turn, runtime)
        engine.automatic_owner_stamp = runtime.owner_stamp
        fx.set_time(session.closes_at + timedelta(minutes=11))
        return engine, record, store, board, runtime, corrected

    def _wait_turn(self, runtime):
        beside = runtime.sources.beside
        if beside is not None:
            self.assertTrue(beside._turn.acquire(timeout=30), 'background preparation did not finish')
            beside._turn.release()

    def _until_ready(self, runtime):
        end = monotonic() + 60
        runtime.pump()
        while runtime.sources._waiting_since is not None:
            self.assertLess(monotonic(), end)
            sleep(0.01)
            runtime.pump()

    @staticmethod
    def _intents(engine):
        return tuple((intent.action, intent.side) for intent in engine.state.automatic.daily.intents)

    def test_corrected_history_invalidates_completed_late_preparation_and_re_evaluates_to_sell(self):
        engine, _, store, board, runtime, corrected = self._es10_case()
        gates = ((Event(), Event()), (Event(), Event()))
        for _, allow in gates:
            self.addCleanup(allow.set)
        seen, first_done = [], Event()
        real_evaluate = board.evaluate_model

        def spy_evaluate(*args, **kwargs):
            index = len(seen)
            if index < len(gates):
                started, allow = gates[index]
                started.set()
                allow.wait(30)
            outcome = real_evaluate(*args, **kwargs)
            seen.append((outcome[0].action.kind, outcome[0].action.side))
            first_done.set()
            return outcome

        with patch.object(board, 'evaluate_model', side_effect=spy_evaluate):
            runtime.pump()
            self.assertTrue(gates[0][0].wait(30))
            self.assertIsNotNone(runtime.sources._waiting_since)
            self.assertEqual(self._intents(engine), ())
            self.assertEqual(engine.state.automatic.evaluations, ())
            gates[0][1].set()

            self.assertTrue(first_done.wait(30))
            self._wait_turn(runtime)
            self.assertIsNotNone(runtime.sources._made)
            self.assertEqual(seen, [('ENTER', 1)])
            self.assertEqual(self._intents(engine), ())

            old_revision = store.revision
            store.upsert(tuple(corrected))
            self.assertGreater(store.revision, old_revision)

            runtime.pump()
            self.assertIsNotNone(runtime.sources._waiting_since)
            self.assertEqual(self._intents(engine), ())
            self.assertEqual(engine.state.automatic.evaluations, ())
            self.assertTrue(gates[1][0].wait(30))

            gates[1][1].set()
            self._until_ready(runtime)

        self.assertEqual(seen, [('ENTER', 1), ('ENTER', -1)])
        self.assertEqual(self._intents(engine), (('ENTRY', 'SELL'),))

    def test_cached_buy_is_not_reused_when_last_bar_fails_after_history_change(self):
        engine, record, store, board, runtime, corrected = self._es10_case()
        cached, _ = board.evaluate_model('ES10', record.form.allocation, risk_fraction=record.form.risk_fraction)
        self.assertEqual((cached.action.kind, cached.action.side), ('ENTER', 1))

        old_revision = store.revision
        store.upsert(tuple(corrected))
        self.assertGreater(store.revision, old_revision)

        with patch.object(store, 'last_bar', side_effect=OSError('simulated failed K-line read')):
            self._until_ready(runtime)

        self.assertIsNone(runtime.sources._waiting_since)
        self.assertEqual(self._intents(engine), ())


class ModelRevisionScopeAndIdempotencyTests(unittest.TestCase):
    """Per-instrument revision prevents cross-symbol starvation while staying fail-closed on real changes."""

    def setUp(self):
        self.enterContext(patch.object(daily_source_cache, '_WAIT_SECONDS', 0.1))

    _es10_case = DailyHistoryRevisionTests._es10_case
    _wait_turn = DailyHistoryRevisionTests._wait_turn
    _until_ready = DailyHistoryRevisionTests._until_ready
    _intents = staticmethod(DailyHistoryRevisionTests._intents)

    @staticmethod
    def _other_bar(day, minute_offset, price='100'):
        start = at(day, 9, 0) + timedelta(minutes=minute_offset)
        value = D(price)
        return LiveBar('TWSE:2330', start, start + timedelta(minutes=1), day, 'DAY', value, value, value, value, 10, final=True)

    def test_other_instrument_writes_do_not_starve_or_invalidate_model_preparation(self):
        engine, record, store, board, runtime, _ = self._es10_case()
        today = engine.state.trading_day
        other_bar_0 = self._other_bar(today, 0, '100')
        store.upsert((other_bar_0,), source='SHIOAJI_KBARS')

        # Subcase A: continuous writes to another instrument while evaluate_model is running must not cause starvation.
        write_count = [0]
        real_read = board._read_sessions

        def write_other_during_read(*args, **kwargs):
            write_count[0] += 1
            store.upsert((self._other_bar(today, write_count[0], str(100 + write_count[0])),), source='LIVE_TICKS')
            # Also exercise LIVE_TICKS colliding with SHIOAJI_KBARS (WHERE clause false, 0 rows changed) and mark_coverage.
            store.upsert((other_bar_0,), source='LIVE_TICKS')
            store.mark_coverage('TWSE:2330', at(today, 9, 0), at(today, 9, 5))
            return real_read(*args, **kwargs)

        with patch.object(board, '_read_sessions', side_effect=write_other_during_read):
            self._until_ready(runtime)

        self.assertGreaterEqual(write_count[0], 1)
        self.assertEqual(store.daily._outside_revision, 0)
        self.assertEqual(self._intents(engine), (('ENTRY', 'BUY'),))
        self.assertFalse(engine.state.automatic.auto_paused)

        # Subcase B: a completed preparation awaiting consumption stays usable after another instrument writes.
        engine2, _, store2, board2, runtime2, _ = self._es10_case()
        today2 = engine2.state.trading_day
        started, allow, done = Event(), Event(), Event()
        self.addCleanup(allow.set)
        calls = [0]
        real_eval = board2.evaluate_model

        def spy_eval(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                started.set()
                allow.wait(30)
            outcome = real_eval(*args, **kwargs)
            done.set()
            return outcome

        with patch.object(board2, 'evaluate_model', side_effect=spy_eval):
            runtime2.pump()
            self.assertTrue(started.wait(30))
            self.assertIsNotNone(runtime2.sources._waiting_since)
            allow.set()
            self.assertTrue(done.wait(30))
            self._wait_turn(runtime2)
            self.assertIsNotNone(runtime2.sources._made)

            # Another instrument writes between background completion and consumption.
            store2.upsert((self._other_bar(today2, 10, '120'),), source='LIVE_TICKS')
            store2.mark_coverage('TWSE:2330', at(today2, 9, 0), at(today2, 9, 20))

            runtime2.pump()
            self.assertIsNone(runtime2.sources._waiting_since)

        self.assertEqual(calls[0], 1, 'completed preparation should be reused without re-evaluating for another instrument')
        self.assertEqual(self._intents(engine2), (('ENTRY', 'BUY'),))

        # Subcase C: same-instrument cache fallback still succeeds after other-instrument writes when last_bar fails.
        store.upsert((self._other_bar(today, 30, '130'),), source='LIVE_TICKS')
        with patch.object(store, 'last_bar', side_effect=OSError('transient read error')):
            self._until_ready(runtime)
        self.assertFalse(engine.state.automatic.auto_paused)
        self.assertEqual(self._intents(engine), (('ENTRY', 'BUY'),))

        # Subcase D: when the store lock is held by another instrument's write, usable() fails closed without blocking.
        engine3, _, store3, _, runtime3, _ = self._es10_case()
        made = daily_source_cache.prepare_daily_sources(runtime3.bundle, engine3)
        self.assertIsNotNone(made)
        self.assertIsNotNone(made.models)
        locked, release = Event(), Event()
        self.addCleanup(release.set)

        def hold_lock():
            with store3._lock:
                locked.set()
                release.wait(30)

        holder = Thread(target=hold_lock, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 10)
        self.assertTrue(locked.wait(10))
        began = monotonic()
        usable = made.models.usable(made.needs.models, made.needs.today, made.needs.now, made.needs.model_source)
        self.assertFalse(usable)
        self.assertLess(monotonic() - began, LIMIT)
        release.set()
        holder.join(10)
        self.assertTrue(made.models.usable(made.needs.models, made.needs.today, made.needs.now, made.needs.model_source))

    def test_same_instrument_coverage_and_external_connection_edits_invalidate_model_revision(self):
        engine, _, store, board, runtime, corrected = self._es10_case()
        today = engine.state.trading_day

        # Subcase A: coverage-only update on TAIFEX:TMFR1 must advance model_revision and invalidate prior evaluation.
        before_rev = board.model_revision(wait=True)
        made = daily_source_cache.prepare_daily_sources(runtime.bundle, engine)
        self.assertIsNotNone(made)
        self.assertIsNotNone(made.models)
        self.assertTrue(made.models.usable(made.needs.models, made.needs.today, made.needs.now, made.needs.model_source))
        store.mark_coverage(KEY, at(today, 8, 45), at(today, 13, 45))
        after_rev = board.model_revision(wait=True)
        self.assertNotEqual(after_rev, before_rev)
        self.assertFalse(made.models.usable(made.needs.models, made.needs.today, made.needs.now, made.needs.model_source))

        # Subcase B: an external SQLite connection revising TAIFEX:TMFR1 with the same last.end invalidates late BUY.
        started, allow, done = Event(), Event(), Event()
        self.addCleanup(allow.set)
        seen = []
        real_eval = board.evaluate_model

        def spy_eval(*args, **kwargs):
            if not seen:
                started.set()
                allow.wait(30)
            outcome = real_eval(*args, **kwargs)
            seen.append((outcome[0].action.kind, outcome[0].action.side))
            done.set()
            return outcome

        with patch.object(board, 'evaluate_model', side_effect=spy_eval):
            runtime.pump()
            self.assertTrue(started.wait(30))
            allow.set()
            self.assertTrue(done.wait(30))
            self._wait_turn(runtime)
            self.assertEqual(seen, [('ENTER', 1)])

            external = KlineStore(store.path)
            try:
                external.upsert(tuple(corrected))
            finally:
                external.close()

            self._until_ready(runtime)

        self.assertEqual(seen, [('ENTER', 1), ('ENTER', -1)])
        self.assertEqual(self._intents(engine), (('ENTRY', 'SELL'),))

    def test_load_sessions_does_not_cache_mixed_snapshot_on_concurrent_same_instrument_write(self):
        engine, record, store, board, runtime, corrected = self._es10_case()
        intervened = [False]
        real_read = board._read_sessions

        def revise_mid_read(*args, **kwargs):
            sessions = real_read(*args, **kwargs)
            if not intervened[0]:
                intervened[0] = True
                store.upsert(tuple(corrected))
            return sessions

        with patch.object(board, '_read_sessions', side_effect=revise_mid_read):
            snap = board.load_sessions()
            self.assertTrue(intervened[0])
            self.assertIsNone(board._session_cache, 'snapshot read across a revision change must not be cached')
            self.assertIsNotNone(snap)

        self._until_ready(runtime)
        self.assertEqual(self._intents(engine), (('ENTRY', 'SELL'),))
        self.assertFalse(engine.state.automatic.auto_paused)

    def test_cached_evaluation_fails_closed_when_model_revision_raises_oserror(self):
        engine, record, store, board, runtime, _ = self._es10_case()
        warm, _ = board.evaluate_model('ES10', record.form.allocation, risk_fraction=record.form.risk_fraction)
        self.assertEqual((warm.action.kind, warm.action.side), ('ENTER', 1))

        with patch.object(store, 'model_revision', side_effect=OSError('disk unreadable')):
            self.assertIsNone(board.cached_evaluation('ES10', record.form.allocation, risk_fraction=record.form.risk_fraction))
            self._until_ready(runtime)

        self.assertEqual(self._intents(engine), ())
        self.assertTrue(engine.state.automatic.auto_paused)
        self.assertFalse(engine.storage_failed)

    def test_missing_day_persisted_intent_idempotency_no_chase_and_restart(self):
        # Verify current revision (after warm cache) yields only SELL, persisted intent is immutable/idempotent across restarts,
        # missing day creates no intent without pausing, and flat account with HOLD never chases.
        engine, record, store, board, runtime, corrected = self._es10_case()
        warm, _ = board.evaluate_model('ES10', record.form.allocation, risk_fraction=record.form.risk_fraction)
        self.assertEqual((warm.action.kind, warm.action.side), ('ENTER', 1))

        # Current revision with same last.end must invalidate warm BUY cache and produce only SELL.
        store.upsert(tuple(corrected))
        self._until_ready(runtime)
        self.assertEqual(self._intents(engine), (('ENTRY', 'SELL'),))
        saved_intents = engine.state.automatic.daily.intents
        self.assertEqual(len(saved_intents), 1)
        saved_created_at = saved_intents[0].created_at

        # Repeated pumps and simulated restart (new board + runtime) must preserve intent identity/created_at and never duplicate.
        for _ in range(3):
            self._until_ready(runtime)
        self.assertEqual(engine.state.automatic.daily.intents, saved_intents)

        restarted_board = ResearchStrategyBoard(store, frozenset, engine.clock.now)
        engine.research_model_source = restarted_board
        restarted_runtime = AutomaticRuntime(runtime.bundle)
        self.addCleanup(self._wait_turn, restarted_runtime)
        engine.automatic_owner_stamp = restarted_runtime.owner_stamp
        self._until_ready(restarted_runtime)
        self.assertEqual(engine.state.automatic.daily.intents, saved_intents)
        self.assertEqual(engine.state.automatic.daily.intents[0].created_at, saved_created_at)
        self.assertFalse(engine.state.automatic.auto_paused)

        # Missing day creates no intent and does not pause; flat account with HOLD never chases.
        week = Week(self.addCleanup, seed=6, without=(60,))
        week.live(week.bars[week.first])
        week.moment(week.first, 13, 56)
        self.assertEqual(week.engine.state.automatic.daily.intents, ())
        self.assertFalse(week.engine.state.automatic.auto_paused)
        self.assertEqual(week.engine.strategy(f'{week.record.strategy_id}:{week.record.version}').recent_signal, 'research_model_data_missing')

    def test_settlement_day_late_download_recovers_without_restart(self):
        # Regression for the settlement-day skipped-session cache bug (seed 2 10/26):
        # 165/285 minutes are skipped by build_sessions; once full 285 minutes are downloaded with the same last.end,
        # the board must immediately recover without waiting for a restart or night bar.
        week = Week(self.addCleanup, seed=2, settlement=(1,))
        day0, day1 = week.days[0], week.days[1]
        week.live(week.bars[day0])
        week.moment(day0, 13, 56)
        week.next_open(day0)
        evals_before = len(week.engine.state.automatic.evaluations)

        bars = week.bars[day1]
        self.assertEqual(len(bars), SETTLEMENT_MINUTES)
        week.live(bars[120:])  # 165 bars (57.9% < 60% MIN_COVERAGE, skipped by build_sessions)
        week.moment(day1, 13, 56)
        sig = lambda: week.engine.strategy(f'{week.record.strategy_id}:{week.record.version}').recent_signal
        self.assertEqual(sig(), 'research_model_data_missing')

        week.downloaded(day1, bars)
        week.moment(day1, 13, 58)
        self.assertNotEqual(sig(), 'research_model_data_missing')
        self.assertEqual(len(week.engine.state.automatic.evaluations), evals_before)
        self.assertEqual(week.engine.state.automatic.evaluations[-1].cursor.bar_end, at(day1, 13, 30))

    def test_normal_retained_today_and_historical_gap_reject_once_in_now_and_late_modes(self):
        # Normal retained partial today (180/300 = 60% >= MIN_COVERAGE) and historical gaps (< today) reject once
        # with verified store disagreement before deciding on the next independent round, in both now and late modes.
        for wait in (60, 0):
            with self.subTest(case='retained_today', wait=wait), patch.object(daily_source_cache, '_WAIT_SECONDS', wait):
                week = Week(self.addCleanup, seed=0)
                day = week.first
                week.live(week.bars[day][120:])  # 180/300 = 60% retained by build_sessions
                week.moment(day, 13, 56)
                sig = lambda w=week: w.engine.strategy(f'{w.record.strategy_id}:{w.record.version}').recent_signal
                self.assertEqual(sig(), 'research_model_data_missing')
                self.assertEqual(week.engine.state.automatic.evaluations, ())

                week.downloaded(day)
                week.moment(day, 13, 58)
                self.assertEqual(sig(), 'research_model_data_missing')
                self.assertEqual(week.engine.state.automatic.evaluations, ())
                self.assertEqual(week.engine.state.automatic.daily.intents, ())

                week.moment(day, 13, 59)
                self.assertNotEqual(sig(), 'research_model_data_missing')
                self.assertEqual(len(week.engine.state.automatic.evaluations), 1)
                if week.engine.state.automatic.daily.intents:
                    self.assertEqual(week.engine.state.automatic.daily.intents[-1].created_at, at(day, 13, 59))

            with self.subTest(case='historical_gap', wait=wait), patch.object(daily_source_cache, '_WAIT_SECONDS', wait):
                week = Week(self.addCleanup, seed=6, without=(60,))
                day = week.first
                week.live(week.bars[day])
                week.moment(day, 13, 56)
                sig = lambda w=week: w.engine.strategy(f'{w.record.strategy_id}:{w.record.version}').recent_signal
                self.assertEqual(sig(), 'research_model_data_missing')
                self.assertEqual(week.engine.state.automatic.evaluations, ())

                week.downloaded(week.missing.pop())
                week.moment(day, 14, 3)
                self.assertEqual(sig(), 'research_model_data_missing')
                self.assertEqual(week.engine.state.automatic.evaluations, ())
                self.assertEqual(week.engine.state.automatic.daily.intents, ())

                week.moment(day, 14, 4)
                self.assertNotEqual(sig(), 'research_model_data_missing')
                self.assertEqual(len(week.engine.state.automatic.evaluations), 1)
                if week.engine.state.automatic.daily.intents:
                    self.assertEqual(week.engine.state.automatic.daily.intents[-1].created_at, at(day, 14, 4))

    def test_retained_partial_day_coverage_mark_with_price_revision_never_uses_stale_model(self):
        # If a retained partial day's bars are revised from BUY to SELL with coverage marked and the exact same bar
        # count (no bar-count disagreement), the old snapshot is never reused and SELL is produced immediately.
        engine, _, store, _, runtime, corrected = self._es10_case()
        today = engine.state.trading_day
        _, initial = models._synthetic_entry_bars(today)
        past = [bar for bar in initial if bar.trade_date < today]
        today_initial = [bar for bar in initial if bar.trade_date == today]
        today_corrected = [bar for bar in corrected if bar.trade_date == today]
        # Replace store with 298/300 retained partial today bars (missing 2 middle minutes, uncovered).
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        partial_store = KlineStore(Path(folder.name) / 'partial.sqlite3')
        self.addCleanup(partial_store.close)
        partial_initial = [*today_initial[:150], *today_initial[152:]]
        partial_corrected = [*today_corrected[:150], *today_corrected[152:]]
        partial_store.upsert(tuple(past), source='SHIOAJI_KBARS')
        partial_store.upsert(tuple(partial_initial), source='LIVE_TICKS')
        partial_board = ResearchStrategyBoard(partial_store, frozenset, engine.clock.now)
        engine.research_model_source = partial_board

        self._until_ready(runtime)
        self.assertEqual(self._intents(engine), ())
        self.assertEqual(
            engine.strategy(f'{engine.state.strategies[-1].strategy_id}:{engine.state.strategies[-1].version}').recent_signal, 'research_model_data_missing'
        )

        # Revise prices to SELL with the exact same 298 bar count and mark official coverage.
        partial_store.upsert(tuple(partial_corrected), source='SHIOAJI_KBARS')
        partial_store.mark_coverage(KEY, at(today, 8, 45), at(today, 13, 45))
        self._until_ready(runtime)
        self.assertEqual(self._intents(engine), (('ENTRY', 'SELL'),))


if __name__ == '__main__':
    unittest.main()
