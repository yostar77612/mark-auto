"""Guarded full-day E2E rehearsal combining notices, shadow record and next-morning recovery.

Uses the real RuntimeBundle, AutomaticRuntime, ManualRuntime, TradingEngine, SQLite Ledger,
KlineStore, MarketTerminalService, HistorySync, NoticeRuntime/NoticeReader and ShadowRuntime/ShadowStore
with synthetic market ticks, synthetic official history download and a fake broker/clock.
No shared rehearsal helper or production file is modified; all observations go through real runtime bridges.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import Event, Thread, local
from time import monotonic
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.manual_contracts import ManualBookForm
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.application.shadow_contracts import ShadowQuery
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.market_quota import QUERIES_PER_TEN_SECONDS
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.shadow_events import INSTRUMENT_ID, minute_index, session_end, session_open, strategy_version
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import watch_future
from quantlab.trading.ports.history import StoreUnavailable
from quantlab.trading.runtime import market_terminal as market_terminal_runtime
from quantlab.trading.runtime.protocol import Operation, Request
from quantlab.trading.runtime.shadow import attach_shadow

D = Decimal
DAY = rehearsal.TODAY  # 2026-10-23 (Friday)
NEXT_DAY = date(2026, 10, 27)  # 2026-10-26 is a holiday
FOLLOWING_DAY = date(2026, 10, 28)
OPEN_OUTCOME = (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING)
FUTURE_WATCH = watch_future('TMFR1')
OFFICIAL_READY_TIMEOUT_SECONDS = 10.0
OFFICIAL_READY_MAX_STEPS = 32
POST_CLOSE_TURNS: tuple[tuple[int, int, str], ...] = (
    (32, 0, 'shadow'),
    (32, 6, 'shadow'),
    (32, 12, 'shadow'),
    (32, 18, 'shadow'),
    (32, 48, 'notice'),
)


def _bar_facts(bars: tuple[LiveBar, ...]) -> tuple:
    return tuple(
        (
            bar.instrument_id,
            bar.start.astimezone(rehearsal.UTC),
            bar.end.astimezone(rehearsal.UTC),
            bar.trade_date,
            bar.session,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.final,
            bar.incomplete,
        )
        for bar in bars
    )


def _synthetic_day_bars(trade_day: date, path: tuple[tuple[int, int, int, int], ...]) -> tuple[LiveBar, ...]:
    """Synthetic official 1-minute bars returned by the fake DisplayFeed history session (never seeded directly)."""
    rows = []
    for index, (open_px, high_px, low_px, close_px) in enumerate(path):
        start = rehearsal.minute_start(trade_day, index)
        rows.append(
            LiveBar(
                INSTRUMENT_ID,
                start,
                start + timedelta(minutes=1),
                trade_day,
                'DAY',
                D(open_px),
                D(high_px),
                D(low_px),
                D(close_px),
                4,
                final=True,
            )
        )
    return tuple(rows)


class _CombinedDisplayFeed(rehearsal.DisplayFeed):
    """Fake DisplayFeed that also serves synthetic official history through the real HistorySync path."""

    def __init__(self, official_by_day: dict[date, tuple[LiveBar, ...]]):
        super().__init__()
        self._official_by_day = official_by_day

    def history(self, instrument, start, end):
        if instrument.instrument_id != INSTRUMENT_ID:
            return ()
        selected = []
        for rows in self._official_by_day.values():
            for bar in rows:
                if start <= bar.start < end:
                    selected.append(bar)
        return tuple(selected)


class _RehearsalHistorySync(HistorySync):
    """Drive only the real limiter's rate window on deterministic synthetic elapsed time.

    The full-day simulation advances market time in explicit turns, independently of host
    speed. Waiting for the 28-query rate bucket in wall time can consume its entire
    official-history barrier on a slow host. Both actual reservation paths still run the
    original lock/deque/limit; only the clock and wait inside that locked rate window are
    virtual. Retry, quota, deferred-work and readiness deadlines retain real monotonic time.
    """

    def __init__(self, store, session, *, autostart: bool = True):
        self._rate_elapsed = 0.0
        self._rate_scope = local()
        super().__init__(store, session, clock=self._history_clock, wait=self._advance_rate_clock, autostart=autostart)

    def _history_clock(self) -> float:
        return self._rate_elapsed if getattr(self._rate_scope, 'active', False) else monotonic()

    def _advance_rate_clock(self, seconds: float) -> None:
        if not getattr(self._rate_scope, 'active', False):
            raise AssertionError('only the actual history rate limiter may advance the virtual rate clock')
        self._rate_elapsed += seconds

    def _rate_limit(self) -> None:
        # HistorySync.reserve_rate() holds the shared rate lock for this whole method,
        # including the clock and wait calls, so the logical clock is shared safely.
        previous = getattr(self._rate_scope, 'active', False)
        self._rate_scope.active = True
        try:
            super()._rate_limit()
        finally:
            self._rate_scope.active = previous


class _CombinedRehearsal(rehearsal.Rehearsal):
    """Scenario-local Rehearsal subclass wiring synthetic clock/ticks to real shadow + notice runtimes."""

    def __init__(self, case, *, root, now: datetime, shadow_enabled: bool, official_by_day: dict[date, tuple[LiveBar, ...]]):
        super().__init__(case, root=root, now=now, notices=True)
        self._shadow_enabled = shadow_enabled
        self._official_by_day = official_by_day

    def start(self):
        # Install the test-only clock at construction, before the real history worker starts.
        with patch.object(market_terminal_runtime, 'HistorySync', _RehearsalHistorySync):
            super().start()
        owner = self.bundle.sinopac_connection
        feed = _CombinedDisplayFeed(self._official_by_day)
        feed.trading = True
        self.feed = owner.session = feed
        # Close the wall-clock shadow runtime started during build_runtime before Rehearsal.start()
        # updated bundle.market_terminal.now to the synthetic clock, then re-attach cleanly with
        # the exact production attach_shadow() helper (or leave absent for the no-shadow control).
        previous_shadow = getattr(self.bundle, 'shadow', None)
        if previous_shadow is not None:
            previous_shadow.close()
            self.bundle.shadow = None
        self.bundle.market_connection.on_disconnected = self.bundle.market_terminal.disconnected
        self.bundle.market_terminal.observed = None
        self.bundle.market_terminal._observed_live = False
        self.bundle.market_terminal.on_observed_tick = lambda *_: None
        self.bundle.market_terminal.on_observed_bars = lambda *_: None
        self.bundle.market_terminal.on_observed_late = lambda *_: None
        self.bundle.market_terminal.on_observed_round = lambda: None
        self.bundle.market_terminal.on_observed_loss = lambda *_: None
        if self._shadow_enabled:
            attach_shadow(self.bundle, autostart=False)
            self.bundle.market_terminal.connected()
            self.drain_shadow()
        else:
            self.bundle.market_terminal.connected()

    def drain_shadow(self):
        shadow = getattr(self.bundle, 'shadow', None)
        if shadow is None:
            return
        while shadow.recorder.step(0.0):
            pass
        shadow.recorder.periodic()

    def official_history_ready(self, trade_day: date, expected_bars: tuple[LiveBar, ...] | None = None) -> tuple[bool, str]:
        """Read-only official readiness predicate for a settled DAY session in KlineStore."""
        expected = self._official_by_day.get(trade_day) if expected_bars is None else expected_bars
        start, end = session_open(trade_day), session_end(trade_day, False)
        if not expected or len(expected) != rehearsal.MINUTES:
            return False, f'{trade_day.isoformat()}: expected {rehearsal.MINUTES} official bars, got {0 if not expected else len(expected)}'
        expected_indices = {minute_index(bar, frozenset()) for bar in expected}
        if expected_indices != set(range(rehearsal.MINUTES)) or any(
            bar.instrument_id != INSTRUMENT_ID or bar.trade_date != trade_day or bar.session != 'DAY' or not start <= bar.start < end or bar.end > end
            for bar in expected
        ):
            return False, f'{trade_day.isoformat()}: invalid expected official bar range'
        store = self.bundle.kline_store
        if getattr(store, 'warning_code', '') == 'kline_store_checking':
            return False, f'{trade_day.isoformat()}: kline_store_checking'
        try:
            missing = store.missing_ranges(INSTRUMENT_ID, start, end)
            if missing:
                return False, f'{trade_day.isoformat()}: missing_ranges={len(missing)}'
            if not store.history_downloaded(INSTRUMENT_ID, start, end):
                return False, f'{trade_day.isoformat()}: live-source bars still present'
            stored = store.read(INSTRUMENT_ID, start, end)
        except StoreUnavailable as exc:
            return False, f'{trade_day.isoformat()}: {exc}'
        except DomainError as exc:
            if exc.code in ('kline_store_checking', 'kline_store_unavailable'):
                return False, f'{trade_day.isoformat()}: {exc.code}'
            raise
        if len(stored) != rehearsal.MINUTES:
            return False, f'{trade_day.isoformat()}: stored {len(stored)} bars, expected {rehearsal.MINUTES}'
        stored_indices = [minute_index(bar, frozenset()) for bar in stored]
        if None in stored_indices or set(stored_indices) != set(range(rehearsal.MINUTES)):
            return False, f'{trade_day.isoformat()}: incomplete official minute index set'
        if _bar_facts(stored) != _bar_facts(expected):
            return False, f'{trade_day.isoformat()}: stored official OHLCV/range mismatch'
        return True, 'ready'

    def wait_official_history_ready(
        self,
        trade_day: date,
        *,
        expected_bars: tuple[LiveBar, ...] | None = None,
        timeout: float = OFFICIAL_READY_TIMEOUT_SECONDS,
        max_steps: int = OFFICIAL_READY_MAX_STEPS,
    ) -> None:
        """Bounded read-only readiness barrier coordinated with the real HistorySync worker."""
        history = self.bundle.market_history
        previous_on_complete = history.on_complete
        woke = Event()

        def on_complete(instrument_id: str) -> None:
            try:
                previous_on_complete(instrument_id)
            finally:
                if instrument_id == INSTRUMENT_ID:
                    woke.set()

        history.on_complete = on_complete
        deadline = monotonic() + timeout
        steps = 0
        try:
            while True:
                ready, reason = self.official_history_ready(trade_day, expected_bars=expected_bars)
                if ready:
                    return
                state = history.state()
                errors = dict(state.history_error)
                checking = getattr(self.bundle.kline_store, 'warning_code', '') == 'kline_store_checking'
                pending = history.is_backfilling(INSTRUMENT_ID)
                if INSTRUMENT_ID in errors and not pending:
                    raise AssertionError(f'official history sync failed for {trade_day.isoformat()}: {errors[INSTRUMENT_ID]} ({reason})')
                if state.paused and not checking:
                    raise AssertionError(f'official history sync paused for {trade_day.isoformat()}: {reason}')
                if not pending and not checking:
                    ready, reason = self.official_history_ready(trade_day, expected_bars=expected_bars)
                    if ready:
                        return
                    raise AssertionError(f'official history not ready for {trade_day.isoformat()}: {reason}')
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise AssertionError(f'timed out waiting for official history {trade_day.isoformat()}: {reason}')
                worker = getattr(history, '_thread', None)
                if worker is not None and worker.is_alive():
                    woke.wait(min(0.05, remaining))
                    woke.clear()
                else:
                    if steps >= max_steps:
                        raise AssertionError(f'exceeded max_steps={max_steps} waiting for official history {trade_day.isoformat()}: {reason}')
                    steps += 1
                    if not history.run_next() and checking:
                        woke.wait(min(0.05, remaining))
                        woke.clear()
        finally:
            history.on_complete = previous_on_complete

    def sync_official_history(
        self,
        trade_day: date,
        *,
        timeout: float = OFFICIAL_READY_TIMEOUT_SECONDS,
        max_steps: int = OFFICIAL_READY_MAX_STEPS,
    ) -> None:
        """Download synthetic official bars through real HistorySync -> KlineStore and verify readiness."""
        start, end = session_open(trade_day), session_end(trade_day, False)
        self.bundle.market_history.request(FUTURE_WATCH, start, end, force=True)
        self.wait_official_history_ready(trade_day, timeout=timeout, max_steps=max_steps)

    def run_post_close_schedule(self, trade_day: date) -> None:
        """Run fixed bounded post-close shadow/notice turns before 14:33 without trading or broker mutations."""
        for minute, second, kind in POST_CLOSE_TURNS:
            self.clock.value = rehearsal.taipei(trade_day, 14, minute, second)
            if kind == 'shadow':
                self.drain_shadow()
            else:
                self.look()

    def shadow_day_verdicts(self, strategy_id: str = 'DS18') -> dict[date, tuple[str, str]]:
        """Read-only judged day verdicts {trade_date: (status, reason_code)} from ShadowStore."""
        shadow = getattr(self.bundle, 'shadow', None)
        if shadow is None:
            return {}
        return shadow.recorder.store.days(strategy_id, strategy_version(strategy_id))

    def tick(self, price: int):
        self.broker.price = price
        if self.broker.offline:
            return
        now = self.clock.now()
        if 'fop' in self.broker.callbacks:
            trial = now.astimezone(TAIPEI).time() < time(8, 45)
            self.broker.callbacks['fop'](
                'TAIFEX', rehearsal.SimpleNamespace(code=rehearsal.CODE, datetime=rehearsal.wall_clock(now), close=price, volume=1, simtrade=trial)
            )
        if self.feed.trading and self.feed.connected:
            local = now.astimezone(TAIPEI)
            trade_day = local.date()
            for shown in sorted(self.feed.subscribed):
                if shown == INSTRUMENT_ID:
                    if time(8, 45) <= local.time() < time(13, 45):
                        self.feed.ticks.append(Tick(shown, D(price), 1, now, now, trade_day, source='SHIOAJI'))
                elif local.time() >= time(9, 0):
                    self.feed.ticks.append(Tick(shown, D(price), 1, now, now, trade_day, source='SHIOAJI'))

    def cycle(self):
        super().cycle()
        self.drain_shadow()

    def minute(self, trade_day: date, index: int, ohlc):
        super().minute(trade_day, index, ohlc)
        if self._shadow_enabled:
            self.bundle.market_terminal.poll()
            self.drain_shadow()

    def close_of_day(self, trade_day: date):
        super().close_of_day(trade_day)
        if self._shadow_enabled:
            self.bundle.market_terminal.poll()
            self.drain_shadow()

    def dispatch_notices(self, kind: str = 'CURRENT'):
        request = Request(
            'notice-' + kind.lower(),
            rehearsal.SIM,
            self.alias,
            datetime.now(rehearsal.UTC) + timedelta(seconds=20),
            Operation.NOTICES,
            notices=NoticeQuery(kind),
        )
        return rehearsal.loads(rehearsal.dumps(rehearsal.server._dispatch(self.bundle, request))).notices

    def dispatch_shadow(self, strategy_id: str = 'DS18'):
        request = Request(
            'shadow-' + strategy_id.lower(),
            rehearsal.SIM,
            self.alias,
            datetime.now(rehearsal.UTC) + timedelta(seconds=20),
            Operation.SHADOW_RECORD,
            shadow=ShadowQuery(strategy_id),
        )
        return rehearsal.loads(rehearsal.dumps(rehearsal.server._dispatch(self.bundle, request))).shadow

    def broker_trace(self):
        """Frozen observable broker state for shadow-enabled vs shadow-absent control comparison."""
        return {
            'orders': self.orders(),
            'requests': self.broker.requests,
            'net': self.broker.net(),
            'arrived': [(when, action, qty, int(price), trade.status.status) for when, action, qty, price, trade in self.broker.arrived],
            'open_outcomes': [order.status.value for order in self.engine.state.orders if order.status in OPEN_OUTCOME],
            'state_conflicts': [code for code in (*self.engine.state.issues, *self.automatic().reasons) if code == 'state_conflict'],
        }


def _install_combined(case, *, shadow_enabled: bool, official_by_day: dict[date, tuple[LiveBar, ...]]) -> _CombinedRehearsal:
    """Install yesterday's baseline exactly like full_day_rehearsal.installed(), without editing shared helpers."""
    app = _CombinedRehearsal(
        case,
        root=rehearsal.temporary_root(case),
        now=rehearsal.taipei(rehearsal.YESTERDAY, 10),
        shadow_enabled=shadow_enabled,
        official_by_day=official_by_day,
    )
    app.start()
    app.tick(20000)
    app.query()
    app.enable_book()
    app.diagnostic()
    app.deploy_ds18()
    app.close_of_day(rehearsal.YESTERDAY)
    return app


class FullDayNoticeShadowRecoveryTests(unittest.TestCase):
    def test_full_observed_day_with_notices_shadow_restart_and_next_morning_recovery_matches_no_shadow_control(self):
        path = rehearsal.day_path()
        official_by_day = {DAY: _synthetic_day_bars(DAY, path), NEXT_DAY: _synthetic_day_bars(NEXT_DAY, path)}

        def run_scenario(shadow_enabled: bool):
            app = _install_combined(self, shadow_enabled=shadow_enabled, official_by_day=official_by_day)
            checkpoints = {}

            app.open_running(DAY, path)
            checkpoints['after_open'] = app.broker_trace()

            app.run(DAY, path, 1, 50)
            checkpoints['after_morning_entry'] = app.broker_trace()

            app.run(DAY, path, 50, 145)
            checkpoints['after_morning_exit'] = app.broker_trace()

            app.run(DAY, path, 145, 205)
            checkpoints['after_afternoon_stop'] = app.broker_trace()

            app.run(DAY, path, 205, rehearsal.MINUTES)
            self.assertNotIn(DAY, {row.trade_date for row in app.dispatch_notices('CLOSES').closes})
            app.close_of_day(DAY)
            checkpoints['after_close'] = app.broker_trace()

            # Official history flows through the real HistorySync -> KlineStore path after market close.
            # Preserve the nominal 14:31:00 / 14:31:06 cycles and 14:32:00 look, then run fixed bounded
            # post-close shadow/notice due turns before 14:33 without touching broker state.
            app.clock.value = rehearsal.taipei(DAY, 14, 31, 0)
            app.sync_official_history(DAY)
            app.cycle()
            app.clock.value = rehearsal.taipei(DAY, 14, 31, 6)
            app.cycle()
            app.clock.value = rehearsal.taipei(DAY, 14, 32, 0)
            app.look()
            app.run_post_close_schedule(DAY)
            self.assertEqual(app.official_history_ready(DAY), (True, 'ready'))
            checkpoints['after_summary_finalize'] = app.broker_trace()

            board_current = app.dispatch_notices('CURRENT')
            board_summary = app.dispatch_notices('SUMMARY')
            board_closes = app.dispatch_notices('CLOSES')
            shadow_before_restart = app.dispatch_shadow('DS18')

            # Restart on the next trading morning using the exact same persistent directory and fake broker.
            app.restart(rehearsal.taipei(NEXT_DAY, 8, 30))
            app.look()
            checkpoints['after_restart_pre_recovery'] = app.broker_trace()

            board_after_restart = app.dispatch_notices('CURRENT')
            closes_after_restart = app.dispatch_notices('CLOSES')
            shadow_after_restart = app.dispatch_shadow('DS18')

            # Original synthetic next-morning recovery path: reconcile, manual resume, test order, preflight, auto resume.
            first_minute = app.open_after_restart(NEXT_DAY, path)
            self.assertEqual(first_minute, 16)
            self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
            checkpoints['after_next_morning_recovery'] = app.broker_trace()

            # Continue next morning past the morning long entry to verify post-recovery execution & continuity.
            app.run(NEXT_DAY, path, first_minute, 50)
            checkpoints['after_next_day_entry'] = app.broker_trace()

            return {
                'app': app,
                'checkpoints': checkpoints,
                'board_current': board_current,
                'board_summary': board_summary,
                'board_closes': board_closes,
                'board_after_restart': board_after_restart,
                'closes_after_restart': closes_after_restart,
                'shadow_before_restart': shadow_before_restart,
                'shadow_after_restart': shadow_after_restart,
            }

        with_shadow = run_scenario(shadow_enabled=True)
        without_shadow = run_scenario(shadow_enabled=False)

        # 1. Shadow observation produces zero extra mutation or order divergence at every frozen checkpoint.
        self.assertEqual(with_shadow['checkpoints'], without_shadow['checkpoints'])
        self.assertEqual(with_shadow['checkpoints']['after_close']['orders'], rehearsal.model_orders(DAY, path))
        self.assertEqual(with_shadow['checkpoints']['after_close']['net'], 0)
        for name, trace in with_shadow['checkpoints'].items():
            with self.subTest(checkpoint=name):
                self.assertEqual(trace['open_outcomes'], [])
                self.assertEqual(trace['state_conflicts'], [])

        # 2. Notices: accurate fills, summary, daily closes equity/costs, timestamps and zero false alarms.
        non_info = [row for row in with_shadow['board_current'].notices if row.level != 'INFO']
        self.assertEqual(non_info, [])
        fills = [row.code for row in reversed(with_shadow['board_current'].notices) if row.code.startswith('SIMULATED_')]
        self.assertEqual(fills, ['SIMULATED_ENTRY', 'SIMULATED_EXIT'] * 2)
        summary = with_shadow['board_summary'].summary
        self.assertIsNotNone(summary)
        self.assertEqual(summary.trade_date, DAY)
        sim_closes_with = [row for row in with_shadow['board_closes'].closes if row.source == 'BROKER_SIMULATION']
        sim_closes_without = [row for row in without_shadow['board_closes'].closes if row.source == 'BROKER_SIMULATION']
        self.assertEqual(sim_closes_with, sim_closes_without)
        day_close = next(row for row in sim_closes_with if row.trade_date == DAY)
        self.assertEqual((day_close.source, day_close.unrealized), ('BROKER_SIMULATION', 0))
        shadow_closes = [row for row in with_shadow['board_closes'].closes if row.source == 'SHADOW']
        self.assertEqual(len(shadow_closes), 1)
        self.assertEqual((shadow_closes[0].trade_date, shadow_closes[0].strategy_id), (DAY, 'DS18'))
        self.assertEqual([row for row in without_shadow['board_closes'].closes if row.source == 'SHADOW'], [])

        # 3. Shadow record on disk: DS18 full day observed cleanly with both round-trips recorded and matched in timing.
        shadow_path = with_shadow['app'].root / 'market' / 'shadow_record.sqlite3'
        self.assertTrue(shadow_path.is_file())
        self.assertEqual(with_shadow['app'].shadow_day_verdicts('DS18').get(DAY), ('OBSERVED', ''))
        before_view = with_shadow['shadow_before_restart']
        self.assertEqual(before_view.strategy_id, 'DS18')
        self.assertEqual(before_view.state, 'WAITING')
        self.assertEqual(before_view.code, '')
        self.assertEqual(before_view.observed_days, 1)
        self.assertEqual(before_view.trade_count, 2)
        self.assertEqual(len(before_view.comparisons), 2)
        self.assertEqual([row.trade_date for row in before_view.comparisons], [DAY, DAY])
        self.assertEqual(
            [(row.leg, row.side, row.reason, row.model_entry_minute, row.model_exit_minute) for row in before_view.comparisons],
            [('ds18_aft_S', -1, 'stop', 151, 200), ('ds18_morn_L', 1, 'time_exit', 46, 141)],
        )
        self.assertEqual(
            [(row.shadow_entry_minute, row.shadow_exit_minute) for row in before_view.comparisons],
            [(151, 200), (46, 141)],
        )
        self.assertTrue(all(row.result in ('MATCH', 'PRICE') for row in before_view.comparisons), before_view.comparisons)
        self.assertEqual(shadow_closes[0].realized, sum(row.shadow_net_pnl for row in before_view.comparisons))
        self.assertEqual(without_shadow['shadow_before_restart'].state, 'OFFLINE')

        # 4. Restart continuity on disk: no duplicate shadow rows, no duplicate close points, no stale owner.
        after_view = with_shadow['shadow_after_restart']
        self.assertEqual(after_view.observed_days, 1)
        self.assertEqual(after_view.trade_count, 2)
        self.assertEqual(after_view.comparisons, before_view.comparisons)
        self.assertEqual(with_shadow['closes_after_restart'].closes, with_shadow['board_closes'].closes)
        non_info_after = [row for row in with_shadow['board_after_restart'].notices if row.level != 'INFO']
        self.assertEqual(non_info_after, [])

    def test_midday_fault_and_pre_close_restart_refuse_false_recovery_and_preserve_shadow_and_notice_truth(self):
        path = rehearsal.day_path()
        official_by_day = {
            DAY: _synthetic_day_bars(DAY, path),
            NEXT_DAY: _synthetic_day_bars(NEXT_DAY, path),
            FOLLOWING_DAY: _synthetic_day_bars(FOLLOWING_DAY, path),
        }
        app = _install_combined(self, shadow_enabled=True, official_by_day=official_by_day)
        app.open_running(DAY, path)
        app.run(DAY, path, 1, 50)
        self.assertEqual(app.broker.net(), 4)

        # Mid-day broker outage while holding a position -> URGENT RECONCILE_INTERRUPTED + AUTOMATIC_PAUSED.
        app.broker.offline = True
        app.run(DAY, path, 50, 53)
        told = {row.code: row for row in reversed(app.dispatch_notices('CURRENT').notices) if row.level != 'INFO'}
        self.assertEqual(told['RECONCILE_INTERRUPTED'].level, 'URGENT')
        self.assertEqual(told['RECONCILE_INTERRUPTED'].position, 'YES')
        self.assertIsNone(told['RECONCILE_INTERRUPTED'].ended_at)
        self.assertIsNotNone(told['RECONCILE_INTERRUPTED'].notified_at)
        self.assertIn('AUTOMATIC_PAUSED', told)
        self.assertIsNone(told['AUTOMATIC_PAUSED'].ended_at)

        # Reconnect broker -> outage ends truthfully, but AUTOMATIC_PAUSED must NOT falsely clear itself.
        app.broker.offline = False
        app.run(DAY, path, 53, 56)
        told_after = {row.code: row for row in reversed(app.dispatch_notices('CURRENT').notices) if row.level != 'INFO'}
        self.assertIsNotNone(told_after['RECONCILE_INTERRUPTED'].ended_at)
        self.assertGreaterEqual(told_after['RECONCILE_INTERRUPTED'].ended_at, told['RECONCILE_INTERRUPTED'].notified_at)
        self.assertIsNone(told_after['AUTOMATIC_PAUSED'].ended_at)
        self.assertTrue(app.automatic().auto_paused)

        # Let the protective/forced exit close the position, then restart BEFORE 13:45 close (no daily close verified).
        app.silence(DAY, 56, 285)
        app.broker.quotes_down = False
        app.run(DAY, path, 285, rehearsal.MINUTES)  # stops at 13:44, deliberately skipping close_of_day()
        self.assertEqual(app.broker.net(), 0)

        # Next morning after missing 13:45 close: fail closed, refuse false recovery, zero extra broker orders.
        app.restart(rehearsal.taipei(NEXT_DAY, 8, 30))
        app.before_open(NEXT_DAY)
        app.run(NEXT_DAY, path, 0, 16)
        app.query()
        self.assertEqual(app.do(UiAction.AUTO_RECONCILE).code, 'daily_close_unverified')
        app.query()
        book = ManualBookForm(app.state().manual.scope, app.engine.state.manual_books[0].capital, True)
        self.assertEqual(app.do(UiAction.RESUME, manual_book=book).code, 'account_daily_baseline_required')
        app.query()
        app.do(UiAction.CHECK_PREFLIGHT)
        refused = app.do(UiAction.AUTO_RESUME)
        self.assertEqual((refused.accepted, refused.code), (False, 'preflight_permission'))
        self.assertTrue(app.automatic().auto_paused)

        requests_before_rest = app.broker.requests
        app.silence(NEXT_DAY, 16, 285)
        app.broker.quotes_down = False
        app.run(NEXT_DAY, path, 285, rehearsal.MINUTES)
        app.close_of_day(NEXT_DAY)  # properly stay open across 13:45 this time
        self.assertEqual(app.broker.requests, requests_before_rest)

        # Sync official history and judge the earlier interrupted DAY and NEXT_DAY: require complete official
        # history readiness and genuine judged terminal UNOBSERVED verdicts (never pass while pending).
        app.clock.value = rehearsal.taipei(NEXT_DAY, 14, 31, 0)
        app.sync_official_history(DAY)
        app.sync_official_history(NEXT_DAY)
        self.assertEqual(app.official_history_ready(DAY), (True, 'ready'))
        self.assertEqual(app.official_history_ready(NEXT_DAY), (True, 'ready'))
        app.cycle()
        app.clock.value = rehearsal.taipei(NEXT_DAY, 14, 31, 6)
        app.cycle()
        app.clock.value = rehearsal.taipei(NEXT_DAY, 14, 31, 12)
        app.cycle()
        app.clock.value = rehearsal.taipei(NEXT_DAY, 14, 32, 0)
        app.look()
        app.run_post_close_schedule(NEXT_DAY)
        verdicts = app.shadow_day_verdicts('DS18')
        for interrupted_day in (DAY, NEXT_DAY):
            self.assertIn(interrupted_day, verdicts, f'shadow failed to finalize interrupted {interrupted_day.isoformat()}')
            status, reason = verdicts[interrupted_day]
            self.assertEqual(status, 'UNOBSERVED', f'{interrupted_day.isoformat()} verdict={verdicts[interrupted_day]!r}')
            self.assertTrue(reason, f'expected non-empty UNOBSERVED reason for {interrupted_day.isoformat()}')
        shadow_view = app.dispatch_shadow('DS18')
        self.assertEqual(shadow_view.observed_days, 0)
        self.assertGreaterEqual(shadow_view.unobserved_days, 2)
        self.assertEqual([row for row in shadow_view.comparisons if row.trade_date in (DAY, NEXT_DAY) and row.result != 'UNOBSERVED'], [])
        self.assertEqual([row for row in app.dispatch_notices('CLOSES').closes if row.source == 'SHADOW' and row.trade_date in (DAY, NEXT_DAY)], [])

        # Following morning cleanly recovers through the original synthetic recovery path.
        app.restart(rehearsal.taipei(FOLLOWING_DAY, 8, 30))
        first = app.open_after_restart(FOLLOWING_DAY, path)
        self.assertEqual(first, 16)
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
        self.assertEqual([order.status for order in app.engine.state.orders if order.status in OPEN_OUTCOME], [])
        self.assertNotIn('state_conflict', (*app.engine.state.issues, *app.automatic().reasons))

    def test_repeated_notice_and_shadow_reads_across_restart_never_duplicate_records_or_mutate_broker(self):
        path = rehearsal.day_path()
        official_by_day = {DAY: _synthetic_day_bars(DAY, path)}
        app = _install_combined(self, shadow_enabled=True, official_by_day=official_by_day)
        app.open_running(DAY, path)
        app.run(DAY, path, 1, rehearsal.MINUTES)
        app.close_of_day(DAY)
        app.clock.value = rehearsal.taipei(DAY, 14, 31, 0)
        app.sync_official_history(DAY)
        app.cycle()
        app.clock.value = rehearsal.taipei(DAY, 14, 31, 6)
        app.cycle()
        app.clock.value = rehearsal.taipei(DAY, 14, 32, 0)
        app.look()
        app.run_post_close_schedule(DAY)
        self.assertEqual(app.official_history_ready(DAY), (True, 'ready'))
        self.assertEqual(app.shadow_day_verdicts('DS18').get(DAY), ('OBSERVED', ''))

        trace_before = app.broker_trace()
        first_shadow = app.dispatch_shadow('DS18')
        first_notices = app.dispatch_notices('CURRENT')
        first_closes = app.dispatch_notices('CLOSES')
        self.assertEqual(first_shadow.observed_days, 1)
        self.assertEqual(first_shadow.trade_count, 2)
        self.assertEqual(len(first_shadow.comparisons), 2)
        first_shadow_closes = [row for row in first_closes.closes if row.source == 'SHADOW']
        self.assertEqual(len(first_shadow_closes), 1)
        self.assertEqual((first_shadow_closes[0].trade_date, first_shadow_closes[0].strategy_id), (DAY, 'DS18'))

        for _ in range(3):
            self.assertEqual(app.dispatch_shadow('DS18').comparisons, first_shadow.comparisons)
            self.assertEqual(app.dispatch_notices('CURRENT').notices, first_notices.notices)
            self.assertEqual(app.dispatch_notices('CLOSES').closes, first_closes.closes)
        self.assertEqual(app.broker_trace(), trace_before)

        app.restart(rehearsal.taipei(NEXT_DAY, 8, 30))
        app.look()
        trace_after_restart = app.broker_trace()
        self.assertEqual(trace_after_restart, trace_before)
        for _ in range(3):
            reloaded_shadow = app.dispatch_shadow('DS18')
            self.assertEqual(reloaded_shadow.observed_days, 1)
            self.assertEqual(reloaded_shadow.comparisons, first_shadow.comparisons)
            self.assertEqual(app.dispatch_notices('CLOSES').closes, first_closes.closes)
        self.assertEqual(app.broker_trace(), trace_before)


class FullDayRateClockTests(unittest.TestCase):
    def test_actual_shared_rate_window_preserves_cap_and_nonrate_clock(self):
        self.assertEqual(QUERIES_PER_TEN_SECONDS, 28)
        store = KlineStore(rehearsal.temporary_root(self) / 'rate.sqlite3')
        self.addCleanup(store.close)
        sync = _RehearsalHistorySync(store, _CombinedDisplayFeed({}), autostart=False)
        self.addCleanup(sync.close)
        waits = []
        concurrent_clock = []
        advance_rate_clock = sync.wait

        def observe_wait(seconds):
            if not concurrent_clock:
                # Even while the caller is inside the real limiter's wait, another
                # thread's retry/hold clock must remain the real monotonic clock.
                def read_nonrate_clock():
                    before = monotonic()
                    observed = sync.clock()
                    concurrent_clock.append((before, observed, monotonic()))

                reader = Thread(target=read_nonrate_clock, daemon=True)
                reader.start()
                reader.join(2.0)
                self.assertFalse(reader.is_alive())
            waits.append(seconds)
            advance_rate_clock(seconds)

        sync.wait = observe_wait
        moments = []
        for index in range(3 * QUERIES_PER_TEN_SECONDS + 1):
            # HistorySync.reserve_query and the sector snapshot's shared reserve_rate
            # both use the one real rate bucket; exercise both, without any SDK call.
            if index % 2:
                sync.reserve_query()
            else:
                sync.reserve_rate()
            moments.append(sync._rate_elapsed)

        self.assertEqual(moments[:QUERIES_PER_TEN_SECONDS], [0.0] * QUERIES_PER_TEN_SECONDS)
        self.assertEqual(waits, [10.0, 10.0, 10.0])
        self.assertEqual(moments[-1], 30.0)
        self.assertLessEqual(
            max(sum(start <= moment < start + 10.0 for moment in moments) for start in moments),
            QUERIES_PER_TEN_SECONDS,
        )
        self.assertEqual(len(concurrent_clock), 1)
        before, observed, after = concurrent_clock[0]
        self.assertLessEqual(before, observed)
        self.assertLessEqual(observed, after)
        before = monotonic()
        observed = sync.clock()
        self.assertLessEqual(before, observed)
        self.assertLessEqual(observed, monotonic())


if __name__ == '__main__':
    unittest.main()
