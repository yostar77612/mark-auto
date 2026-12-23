"""M7 research-strategy contracts, board service (fake store) and runtime composition tests."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.taifex_expiries import load_expiries
import quantlab.trading.runtime.protocol  # noqa: F401  # registers ResearchStrategyView/Ds18ForwardView DTOs for standalone runs
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.research_strategy_board import RECENT_TRADES, ResearchStrategyBoard
from quantlab.trading.application.research_strategy_contracts import (
    DS18_FORWARD_CAPITAL,
    DS18_FORWARD_QTY,
    DS18_FORWARD_START,
    Ds18ForwardView,
    Ds18TradeView,
    ResearchStrategyQuery,
    ResearchStrategyRow,
    ResearchStrategyView,
    ResearchTradeView,
)
from quantlab.trading.domain.intraday_models import (
    MTX_FEE_PER_SIDE,
    MTX_POINT_VALUE,
    build_intraday_sessions,
    run_ds18,
)
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import InstrumentSpec, Market, QuantityUnit
from quantlab.trading.domain.research_strategies import (
    DEFAULT_CAPITAL,
    NORMAL_MINUTES,
    SETTLEMENT_MINUTES,
    TAIPEI,
    WARMUP_SESSIONS,
    build_sessions,
    contracts_for,
    run_model,
)
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import watch_future
from quantlab.trading.runtime.research_strategies import attach_research_strategies

D = Decimal
UTC = timezone.utc


def _make_day_bars(day: date, o: int, h: int, l: int, c: int, *, settlement: bool = False, volume: int = 10, count: int | None = None) -> list[LiveBar]:
    n = count if count is not None else (SETTLEMENT_MINUTES if settlement else NORMAL_MINUTES)
    o_d, h_d, l_d, c_d = D(o), D(h), D(l), D(c)
    bars: list[LiveBar] = []
    for i in range(n):
        start = datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC) + timedelta(minutes=i)
        price = (o_d + (c_d - o_d) * i / max(1, n - 1)).to_integral_value()
        bar_open = o_d if i == 0 else price
        bar_close = c_d if i == n - 1 else price
        hi = min(h_d, max(bar_open, bar_close) + 1)
        lo = max(l_d, min(bar_open, bar_close) - 1)
        if i == n // 3:
            hi = h_d
        if i == 2 * n // 3:
            lo = l_d
        bars.append(
            LiveBar(
                'TAIFEX:TMFR1',
                start,
                start + timedelta(minutes=1),
                day,
                'DAY',
                bar_open,
                max(hi, bar_open, bar_close),
                min(lo, bar_open, bar_close),
                bar_close,
                volume,
                True,
            )
        )
    return bars


def _weekdays_ending(end_day: date, count: int) -> list[date]:
    out: list[date] = []
    day = end_day
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    out.reverse()
    return out


class FakeKlineStore:
    def __init__(self, bars: list[LiveBar] | None = None) -> None:
        self.bars: list[LiveBar] = list(bars or [])
        self.read_calls: list[tuple[str, datetime, datetime]] = []
        self.fail_last: Exception | None = None
        self.fail_read: Exception | None = None

    def last_bar(self, instrument_id: str) -> LiveBar | None:
        if self.fail_last is not None:
            raise self.fail_last
        matching = [bar for bar in self.bars if bar.instrument_id == instrument_id]
        return max(matching, key=lambda b: b.end) if matching else None

    def read(self, instrument_id: str, start: datetime, end: datetime) -> list[LiveBar]:
        self.read_calls.append((instrument_id, start, end))
        if self.fail_read is not None:
            raise self.fail_read
        return [bar for bar in self.bars if bar.instrument_id == instrument_id and start <= bar.start < end]


class ContractValidationTests(unittest.TestCase):
    def test_query_validation(self):
        self.assertEqual(ResearchStrategyQuery().instrument_id, 'TAIFEX:TMFR1')
        self.assertEqual(ResearchStrategyQuery('TAIFEX:TXFR1').instrument_id, 'TAIFEX:TXFR1')
        for bad in ('', 'TWSE:2330', 'TAIFEX:MXFR1'):
            with self.subTest(bad=bad), self.assertRaises(DomainError):
                ResearchStrategyQuery(bad)

    def test_trade_view_validation(self):
        good = ResearchTradeView('leg1', 1, date(2026, 5, 4), D('20000'), date(2026, 5, 6), D('20120'), D('120'), 'rule_exit')
        self.assertEqual(good.points, D('120'))
        for kwargs in (
            {'leg': ''},
            {'leg': 'leg9'},
            {'side': 0},
            {'side': 2},
            {'reason': ''},
            {'reason': 'unknown'},
        ):
            base = dict(
                leg='leg1',
                side=1,
                entry_date=date(2026, 5, 4),
                entry_price=D('20000'),
                exit_date=date(2026, 5, 6),
                exit_price=D('20120'),
                points=D('120'),
                reason='rule_exit',
            )
            base.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(DomainError):
                ResearchTradeView(**base)

    def test_row_and_view_validation(self):
        row = ResearchStrategyRow('ES10', 'ENTER', 1, 'leg1', '', D('200.5'), D('5000'), 6)
        self.assertEqual(row.contracts, 6)
        for kwargs in (
            {'strategy_id': 'ES99'},
            {'action': 'BUY'},
            {'side': 2},
            {'position_side': -2},
            {'leg': 'leg6'},
            {'position_leg': 'bad'},
            {'action_reason': 'bogus'},
            {'contracts': -1},
            {'position_sessions': -1},
            {'position_max_sessions': -1},
            {'trade_count': -1},
            {'win_count': -1},
            {'trade_count': 2, 'win_count': 3},
            {'stop_points': D('-1')},
            {'risk_per_contract': D('-10')},
            {'action': 'ENTER', 'capital_per_contract': D('0')},
            {'action': 'ENTER', 'capital_per_contract': D('-10000')},
            {'action': 'NONE', 'capital_per_contract': D('1000000')},
        ):
            base = {'strategy_id': 'ES10'}
            base.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(DomainError):
                ResearchStrategyRow(**base)
        for kwargs in (
            {'state': 'LIVE'},
            {'sessions': -1},
            {'progress_needed': -1},
            {'capital': D('0')},
            {'capital': D('-1')},
            {'session_in_progress': 1},
            {'stale': 'yes'},
        ):
            base = {'instrument_id': 'TAIFEX:TMFR1'}
            base.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(DomainError):
                ResearchStrategyView(**base)


class ResearchStrategyBoardTests(unittest.TestCase):
    def _build_entry_series(self, end_day: date, *, total_days: int = 92, include_entry_next: bool = False):
        days = _weekdays_ending(end_day, total_days)
        bars: list[LiveBar] = []
        base = 20000
        # Rising trend with upper-half closes so no signals fire during warmup.
        trend_count = total_days - (2 if include_entry_next else 1)
        for idx in range(trend_count):
            o = base + idx * 10
            bars.extend(_make_day_bars(days[idx], o, o + 80, o - 40, o + 40, volume=10))
        prev_close = base + (trend_count - 1) * 10 + 40
        # Climax weak close on 3x volume above SMA20 -> triggers leg5 in ES18 and leg1 in ES10.
        climax_day = days[trend_count]
        bars.extend(_make_day_bars(climax_day, prev_close + 150, prev_close + 160, prev_close - 20, prev_close - 10, volume=30))
        if include_entry_next:
            nxt_day = days[trend_count + 1]
            c_close = prev_close - 10
            bars.extend(_make_day_bars(nxt_day, c_close + 5, c_close + 200, c_close, c_close + 190, volume=10))
        return days, bars

    def test_offline_empty_and_accumulating_states(self):
        now = datetime(2026, 6, 15, 6, 0, tzinfo=UTC)  # 14:00 Taipei (after close)
        offline = ResearchStrategyBoard(None, frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual((offline.state, offline.rows), ('OFFLINE', ()))

        empty_store = FakeKlineStore()
        empty = ResearchStrategyBoard(empty_store, frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual((empty.state, empty.rows), ('EMPTY', ()))

        # Exactly 80 kept sessions -> still ACCUMULATING (needs 81).
        days = _weekdays_ending(date(2026, 6, 15), WARMUP_SESSIONS)
        bars = [bar for i, d in enumerate(days) for bar in _make_day_bars(d, 20000 + i * 5, 20080 + i * 5, 19960 + i * 5, 20040 + i * 5)]
        acc = ResearchStrategyBoard(FakeKlineStore(bars), frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual((acc.state, acc.sessions, acc.progress_needed, acc.rows), ('ACCUMULATING', WARMUP_SESSIONS, WARMUP_SESSIONS + 1, ()))

    def test_reads_day_window_only_excludes_intraday_today_and_invalidates_after_close(self):
        days, bars = self._build_entry_series(date(2026, 6, 12), total_days=92)
        today = date(2026, 6, 15)  # Monday after Friday 2026-06-12
        # Start before today's first day bar arrives (night bar only -> not yet in progress).
        night_start = datetime(today.year, today.month, today.day, 15, 0, tzinfo=TAIPEI).astimezone(UTC)
        bars.append(LiveBar('TAIFEX:TMFR1', night_start, night_start + timedelta(minutes=1), today, 'NIGHT', D(1), D(2), D(1), D(1), 5, True))
        store = FakeKlineStore(bars)
        clock = [datetime(2026, 6, 15, 0, 50, tzinfo=UTC)]  # 08:50 Taipei (intraday, before day bars)
        board = ResearchStrategyBoard(store, frozenset, lambda: clock[0])

        pre_open_view = board.view(ResearchStrategyQuery())
        self.assertEqual(pre_open_view.state, 'READY')
        self.assertFalse(pre_open_view.session_in_progress)
        self.assertFalse(pre_open_view.stale)

        # First day-session bar for today arrives -> cache must invalidate and session_in_progress becomes True,
        # while today's partial session is still excluded from data_date/sessions!
        store.bars.extend(_make_day_bars(today, 21000, 21050, 20950, 21020, count=100))
        clock[0] = datetime(2026, 6, 15, 2, 30, tzinfo=UTC)  # 10:30 Taipei
        intraday_view = board.view(ResearchStrategyQuery())
        self.assertEqual(intraday_view.state, 'READY')
        self.assertTrue(intraday_view.session_in_progress)
        self.assertFalse(intraday_view.stale)
        self.assertEqual(intraday_view.data_date, date(2026, 6, 12))
        self.assertEqual(intraday_view.sessions, 92)
        for _inst, start, end in store.read_calls:
            self.assertEqual(start.astimezone(TAIPEI).time(), time(8, 45))
            self.assertEqual(end.astimezone(TAIPEI).time(), time(13, 45))
        by_id = {row.strategy_id: row for row in intraday_view.rows}
        self.assertEqual((by_id['ES10'].action, by_id['ES10'].leg), ('ENTER', 'leg1'))
        self.assertEqual((by_id['ES18'].action, by_id['ES18'].leg), ('ENTER', 'leg5'))

        # Cache hit while nothing changed (only today's single intraday probe runs; historical window is not re-read).
        calls_before = len(store.read_calls)
        cached = board.view(ResearchStrategyQuery())
        self.assertIs(cached, intraday_view)
        self.assertEqual(len(store.read_calls), calls_before + 1)

        # Transition past 13:45 Taipei WITHOUT changing last_bar.end -> cache invalidates, session_in_progress False.
        clock[0] = datetime(2026, 6, 15, 5, 50, tzinfo=UTC)  # 13:50 Taipei
        after_close = board.view(ResearchStrategyQuery())
        self.assertGreater(len(store.read_calls), calls_before + 100)
        self.assertFalse(after_close.session_in_progress)
        self.assertEqual(after_close.data_date, date(2026, 6, 12))  # today had only 100 min -> skipped

        # Post-close cache hit makes 0 store.read() calls.
        calls_after_close = len(store.read_calls)
        self.assertIs(board.view(ResearchStrategyQuery()), after_close)
        self.assertEqual(len(store.read_calls), calls_after_close)

    def test_first_day_bar_arrival_invalidates_cache_even_at_same_clock_timestamp(self):
        _days, bars = self._build_entry_series(date(2026, 6, 12), total_days=92)
        today = date(2026, 6, 15)
        store = FakeKlineStore(bars)
        now = datetime(2026, 6, 15, 0, 47, tzinfo=UTC)  # 08:47 Taipei
        board = ResearchStrategyBoard(store, frozenset, lambda: now)

        before = board.view(ResearchStrategyQuery())
        self.assertFalse(before.session_in_progress)
        store.bars.extend(_make_day_bars(today, 21000, 21010, 20990, 21005, count=1))
        after = board.view(ResearchStrategyQuery())
        self.assertTrue(after.session_in_progress)
        self.assertEqual(after.data_date, date(2026, 6, 12))

    def test_stale_flag_and_next_settlement_not_before_today(self):
        # Data ends 2026-12-04, today is 2026-12-20 (> 4 calendar days) -> stale=True, and 2026-12-16 is skipped.
        _days, bars = self._build_entry_series(date(2026, 12, 4), total_days=92)
        settle = frozenset({date(2026, 12, 16), date(2027, 1, 20)})
        # Exactly 4 calendar days later (2026-12-08) -> NOT stale; 5 calendar days later (2026-12-09) -> stale=True.
        fresh_now = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
        fresh = ResearchStrategyBoard(FakeKlineStore(bars), lambda: settle, lambda: fresh_now).view(ResearchStrategyQuery())
        self.assertFalse(fresh.stale)
        self.assertEqual(fresh.next_settlement, date(2026, 12, 16))

        boundary_stale_now = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
        boundary_stale = ResearchStrategyBoard(FakeKlineStore(bars), lambda: settle, lambda: boundary_stale_now).view(ResearchStrategyQuery())
        self.assertTrue(boundary_stale.stale)
        self.assertFalse(boundary_stale.session_in_progress)
        self.assertEqual(boundary_stale.next_settlement, date(2026, 12, 16))

        # Long break (> 4 days old) but today's day session is already in progress -> session_in_progress=True, stale=False.
        reopen_day = date(2026, 12, 14)
        reopen_bars = bars + _make_day_bars(reopen_day, 21000, 21030, 20980, 21010, count=20)
        reopen_now = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI).astimezone(UTC)
        reopen_view = ResearchStrategyBoard(FakeKlineStore(reopen_bars), lambda: settle, lambda: reopen_now).view(ResearchStrategyQuery())
        self.assertEqual(reopen_view.data_date, date(2026, 12, 4))
        self.assertTrue(reopen_view.session_in_progress)
        self.assertFalse(reopen_view.stale)

        # 16 calendar days later (2026-12-20) -> stale=True, next_settlement skips past 2026-12-16 -> 2027-01-20.
        stale_now = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
        stale_view = ResearchStrategyBoard(FakeKlineStore(bars), lambda: settle, lambda: stale_now).view(ResearchStrategyQuery())
        self.assertTrue(stale_view.stale)
        self.assertFalse(stale_view.session_in_progress)
        self.assertEqual(stale_view.next_settlement, date(2027, 1, 20))

        # ACCUMULATING also reports stale=True when data is > 4 calendar days old.
        short_days = _weekdays_ending(date(2026, 12, 4), 20)
        short_bars = [b for i, d in enumerate(short_days) for b in _make_day_bars(d, 20000 + i * 5, 20080 + i * 5, 19960 + i * 5, 20040 + i * 5)]
        acc = ResearchStrategyBoard(FakeKlineStore(short_bars), lambda: settle, lambda: stale_now).view(ResearchStrategyQuery())
        self.assertEqual((acc.state, acc.stale, acc.session_in_progress, acc.next_settlement), ('ACCUMULATING', True, False, date(2027, 1, 20)))

    def test_settlement_day_cache_invalidates_between_1329_and_1331_taipei(self):
        # M2b: same board, same store bars; 13:29 Taipei excludes settlement day, 13:31 includes it!
        _days, bars = self._build_entry_series(date(2026, 6, 12), total_days=92)
        settle_day = date(2026, 6, 15)
        bars.extend(_make_day_bars(settle_day, 21000, 21050, 20950, 21020, settlement=True))
        store = FakeKlineStore(bars)
        settle = frozenset({settle_day, date(2026, 7, 15)})
        clock = [datetime(2026, 6, 15, 13, 29, tzinfo=TAIPEI).astimezone(UTC)]
        board = ResearchStrategyBoard(store, lambda: settle, lambda: clock[0])

        at_1329 = board.view(ResearchStrategyQuery())
        self.assertEqual(at_1329.data_date, date(2026, 6, 12))
        self.assertTrue(at_1329.session_in_progress)
        self.assertEqual(at_1329.next_settlement, settle_day)

        clock[0] = datetime(2026, 6, 15, 13, 31, tzinfo=TAIPEI).astimezone(UTC)
        at_1331 = board.view(ResearchStrategyQuery())
        self.assertEqual(at_1331.data_date, settle_day)
        self.assertFalse(at_1331.session_in_progress)
        self.assertEqual(at_1331.sessions, at_1329.sessions + 1)
        self.assertEqual(at_1331.next_settlement, date(2026, 7, 15))

    def test_recent_trades_keeps_exact_newest_12_when_model_produces_more(self):
        # X1: produce > 12 trades so we verify RECENT_TRADES == 12 keeps newest 12 and excludes oldest.
        days = _weekdays_ending(date(2026, 11, 20), 170)
        bars: list[LiveBar] = []
        base = 20000
        for idx in range(85):
            o = base + idx * 10
            bars.extend(_make_day_bars(days[idx], o, o + 80, o - 40, o + 40, volume=10))
        level = base + 84 * 10 + 40
        # Repeated 3-day cycles: weak pullback above SMA20 -> strong rebound above prev high -> normal day (15+ trades).
        for step, idx in enumerate(range(85, 170)):
            mod = step % 3
            if mod == 0:
                bars.extend(_make_day_bars(days[idx], level + 150, level + 160, level - 20, level - 10, volume=30))
            elif mod == 1:
                bars.extend(_make_day_bars(days[idx], level - 5, level + 210, level - 10, level + 200, volume=10))
                level += 60
            else:
                bars.extend(_make_day_bars(days[idx], level + 10, level + 90, level - 30, level + 50, volume=10))
                level += 30
        now = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)
        view = ResearchStrategyBoard(FakeKlineStore(bars), frozenset, lambda: now).view(ResearchStrategyQuery())
        built = build_sessions(bars, frozenset())
        self.assertEqual(view.state, 'READY')
        for row in view.rows:
            direct = run_model(built, row.strategy_id, capital=DEFAULT_CAPITAL)
            self.assertGreater(len(direct.trades), RECENT_TRADES)
            self.assertEqual(len(row.trades), 12)
            self.assertEqual(row.trade_count, len(direct.trades))
            self.assertEqual([t.entry_date for t in row.trades], [t.entry_date for t in direct.trades[-12:]])
            self.assertNotIn(direct.trades[0].entry_date, [t.entry_date for t in row.trades])

    def test_settlement_truncation_next_settlement_and_contracts_for_matches_run_model(self):
        days, bars = self._build_entry_series(date(2026, 6, 12), total_days=92)
        settle_day = date(2026, 6, 15)  # treat Monday as settlement day (ends 13:30)
        future_settle = date(2026, 7, 15)
        bars.extend(_make_day_bars(settle_day, 21000, 21050, 20950, 21020, settlement=False))  # 300 mins stored; truncated at 285
        store = FakeKlineStore(bars)
        # 13:35 Taipei on settlement day -> already closed!
        now = datetime(2026, 6, 15, 5, 35, tzinfo=UTC)
        settle = frozenset({settle_day, future_settle})
        board = ResearchStrategyBoard(store, lambda: settle, lambda: now)

        view = board.view(ResearchStrategyQuery())
        self.assertEqual(view.state, 'READY')
        self.assertEqual(view.data_date, settle_day)
        self.assertEqual(view.next_settlement, future_settle)

        # Direct run_model comparison on exact same sessions.
        built = build_sessions(bars, settle)
        self.assertEqual(len(built.sessions[-1].minutes), SETTLEMENT_MINUTES)
        for row in view.rows:
            direct = run_model(built, row.strategy_id, capital=DEFAULT_CAPITAL)
            self.assertEqual(
                (row.action, row.side, row.leg, row.action_reason), (direct.action.kind, direct.action.side, direct.action.leg, direct.action.reason)
            )
            self.assertEqual(row.trade_count, len(direct.trades))
            self.assertEqual(row.win_count, sum(1 for t in direct.trades if t.net_pnl > 0))
            self.assertEqual(row.net_points, sum((t.points for t in direct.trades), D('0')))
            self.assertEqual(len(row.trades), len(direct.trades[-RECENT_TRADES:]))
            # Position entered at Monday open and forced-closed at 13:25 settlement!
            self.assertEqual(row.trades[-1].reason, 'settlement_forced_close')
            # When not ENTER, contracts must be 0 and capital_per_contract must be None.
            if row.action != 'ENTER':
                self.assertEqual(row.contracts, 0)
                self.assertIsNone(row.capital_per_contract)

        # Verify ENTER contracts == contracts_for(capital, risk_per_contract, last_close) and capital_per_contract bounds.
        pre_now = datetime(2026, 6, 12, 6, 0, tzinfo=UTC)
        pre_bars = [b for b in bars if b.trade_date <= date(2026, 6, 12)]
        pre_view = ResearchStrategyBoard(FakeKlineStore(pre_bars), lambda: settle, lambda: pre_now).view(ResearchStrategyQuery())
        for row in pre_view.rows:
            self.assertEqual(row.action, 'ENTER')
            expected_contracts = contracts_for(DEFAULT_CAPITAL, row.risk_per_contract, pre_view.last_close)
            self.assertGreater(expected_contracts, 0)
            self.assertEqual(row.contracts, expected_contracts)
            self.assertIsNotNone(row.capital_per_contract)
            self.assertEqual(row.capital_per_contract % D('10000'), D('0'))
            self.assertGreaterEqual(contracts_for(row.capital_per_contract, row.risk_per_contract, pre_view.last_close), 1)
            self.assertEqual(contracts_for(row.capital_per_contract - D('10000'), row.risk_per_contract, pre_view.last_close), 0)

    def test_high_risk_enter_has_zero_contracts_and_accurate_capital_per_contract(self):
        # Wide volatility around 41,000 points makes risk_per_contract > 30,000 TWD so 1,000,000 capital fits 0 contracts.
        end_day = date(2026, 6, 12)
        days = _weekdays_ending(end_day, 92)
        bars: list[LiveBar] = []
        base = 41000
        for idx in range(91):
            o = base + idx * 5
            bars.extend(_make_day_bars(days[idx], o, o + 1800, o - 300, o + 1100, volume=10))
        prev_close = base + 90 * 5 + 1100
        bars.extend(_make_day_bars(days[91], prev_close + 1600, prev_close + 1800, prev_close - 400, prev_close - 200, volume=30))
        now = datetime(2026, 6, 12, 6, 0, tzinfo=UTC)
        view = ResearchStrategyBoard(FakeKlineStore(bars), frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual(view.state, 'READY')
        for row in view.rows:
            self.assertEqual(row.action, 'ENTER')
            self.assertEqual(row.contracts, 0)
            self.assertIsNotNone(row.capital_per_contract)
            self.assertGreater(row.capital_per_contract, DEFAULT_CAPITAL)
            self.assertEqual(row.capital_per_contract % D('10000'), D('0'))
            self.assertGreaterEqual(contracts_for(row.capital_per_contract, row.risk_per_contract, view.last_close), 1)
            self.assertEqual(contracts_for(row.capital_per_contract - D('10000'), row.risk_per_contract, view.last_close), 0)

    def test_store_errors_return_empty_with_reason_code(self):
        now = datetime(2026, 6, 15, 6, 0, tzinfo=UTC)
        store = FakeKlineStore()
        store.fail_last = sqlite3.OperationalError('database is locked')
        view = ResearchStrategyBoard(store, frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual((view.state, view.code, view.rows), ('EMPTY', 'kline_store_unavailable', ()))

        store.fail_last = None
        store.fail_read = DomainError('custom_store_error', 'broken')
        view2 = ResearchStrategyBoard(store, frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual((view2.state, view2.code, view2.rows), ('EMPTY', 'custom_store_error', ()))


class RuntimeAttachmentTests(unittest.TestCase):
    def test_attach_research_strategies_unions_bundled_expiries_with_catalog_tmf_expiries(self):
        effective = datetime(2026, 1, 1, tzinfo=TAIPEI)
        common = dict(currency='TWD', version='v1', source='test', effective_at=effective)
        stock = InstrumentSpec(
            'TWSE:2330', Market.STOCK, unit=QuantityUnit.SHARE, lot_size=1000, multiplier=D('1'), tick_size=D('0.05'), underlying='2330', **common
        )
        tmf_local = InstrumentSpec(
            'TAIFEX:TMF:202703',
            Market.INDEX_FUTURE,
            unit=QuantityUnit.CONTRACT,
            lot_size=1,
            multiplier=D('10'),
            tick_size=D('1'),
            underlying='TAIWAN_INDEX',
            expiry=date(2027, 3, 17),
            margin=D('35050'),
            exchange='TAIFEX',
            delivery_month='202703',
            **common,
        )
        tmf_broker = InstrumentSpec(
            'TMF:202704',
            Market.INDEX_FUTURE,
            unit=QuantityUnit.CONTRACT,
            lot_size=1,
            multiplier=D('10'),
            tick_size=D('1'),
            underlying='TMF',
            expiry=date(2027, 4, 21),
            margin=D('35050'),
            exchange='TAIFEX',
            delivery_month='202704',
            **common,
        )
        stock_fut = InstrumentSpec(
            'TAIFEX:2330F:202705',
            Market.STOCK_FUTURE,
            unit=QuantityUnit.CONTRACT,
            lot_size=1,
            multiplier=D('2000'),
            tick_size=D('0.05'),
            underlying='2330',
            expiry=date(2027, 5, 19),
            margin=D('20000'),
            exchange='TAIFEX',
            delivery_month='202705',
            **common,
        )
        stock_fut_tmf_underlying = InstrumentSpec(
            'TAIFEX:TMFF:202706',
            Market.STOCK_FUTURE,
            unit=QuantityUnit.CONTRACT,
            lot_size=1,
            multiplier=D('2000'),
            tick_size=D('0.05'),
            underlying='TMF',
            expiry=date(2027, 6, 16),
            margin=D('20000'),
            exchange='TAIFEX',
            delivery_month='202706',
            **common,
        )
        bundle = SimpleNamespace(
            kline_store=FakeKlineStore(),
            engine=SimpleNamespace(catalog=Catalog((stock, tmf_local, stock_fut, stock_fut_tmf_underlying))),
            resources=SimpleNamespace(catalog=Catalog((tmf_broker,))),
            research_strategies=None,
        )
        board = attach_research_strategies(bundle)
        self.assertIs(bundle.research_strategies, board)
        days = board.settlement_days()
        bundled = {date.fromisoformat(row['expiry_date']) for row in load_expiries()['expiries']}
        self.assertTrue(bundled <= days)
        self.assertIn(date(2027, 3, 17), days)
        self.assertIn(date(2027, 4, 21), days)
        self.assertNotIn(date(2027, 5, 19), days)  # stock future expiry excluded
        self.assertNotIn(date(2027, 6, 16), days)  # X3: non-INDEX_FUTURE with underlying='TMF' excluded

    def test_load_expiries_is_lazy_cached_and_failure_returns_empty_without_failing_attach(self):
        # N7: broken bundled expiries must not break attach_research_strategies; view() returns EMPTY + code.
        bundle = SimpleNamespace(kline_store=FakeKlineStore(), engine=None, resources=None, research_strategies=None)
        with patch('quantlab.trading.runtime.research_strategies.load_expiries', side_effect=ValueError('corrupt expiries')):
            board = attach_research_strategies(bundle, now=lambda: datetime(2026, 12, 17, 6, 0, tzinfo=UTC))
            self.assertIs(bundle.research_strategies, board)
            view = board.view(ResearchStrategyQuery())
        self.assertEqual(view.state, 'EMPTY')
        self.assertEqual(view.code, 'settlement_days_unavailable')

        # Successful first load is cached across subsequent settlement_days() calls.
        real = load_expiries()
        with patch('quantlab.trading.runtime.research_strategies.load_expiries', return_value=real) as loader:
            board2 = attach_research_strategies(bundle, now=lambda: datetime(2026, 12, 17, 6, 0, tzinfo=UTC))
            self.assertEqual(loader.call_count, 0)
            board2.settlement_days()
            board2.settlement_days()
            self.assertEqual(loader.call_count, 1)

    def test_settlement_days_third_wednesday_fallback_respects_bundled_catalog_and_horizon(self):
        clock_dec17 = lambda: datetime(2026, 12, 17, 10, 0, tzinfo=TAIPEI).astimezone(UTC)

        # 1. No catalog, clock 2026-12-17 Taipei -> includes 2026-12-16 and 2027-01-20, not 2027-02-*,
        #    and preserves holiday-adjusted bundled 2026-02-23 without adding 2026-02-18.
        empty_bundle = SimpleNamespace(kline_store=FakeKlineStore(), engine=None, resources=None, research_strategies=None)
        board = attach_research_strategies(empty_bundle, now=clock_dec17)
        days = board.settlement_days()
        self.assertIn(date(2026, 12, 16), days)
        self.assertIn(date(2027, 1, 20), days)
        self.assertIn(date(2026, 2, 23), days)
        self.assertNotIn(date(2026, 2, 18), days)
        self.assertFalse(any((d.year, d.month) == (2027, 2) for d in days))

        # The third Wednesday of 2027-09 is a holiday, so the contract settles on the next trading day; a schedule is not read here.
        autumn = attach_research_strategies(empty_bundle, now=lambda: datetime(2027, 9, 20, 2, 0, tzinfo=UTC)).settlement_days()
        self.assertEqual({d for d in autumn if (d.year, d.month) == (2027, 9)}, {date(2027, 9, 16)})
        self.assertEqual(
            sorted(d for d in autumn if d.year == 2027),
            [date.fromisoformat(row['expiry_date']) for row in load_expiries()['scheduled_expiries'][:10]],
        )

        # 2. Catalog supplies a different 202701 date (2027-01-21) -> catalog wins over third Wednesday 2027-01-20.
        effective = datetime(2026, 1, 1, tzinfo=TAIPEI)
        custom_jan = InstrumentSpec(
            'TMF:202701',
            Market.INDEX_FUTURE,
            currency='TWD',
            unit=QuantityUnit.CONTRACT,
            lot_size=1,
            multiplier=D('10'),
            tick_size=D('1'),
            underlying='TMF',
            version='v1',
            source='test',
            effective_at=effective,
            expiry=date(2027, 1, 21),
            margin=D('35050'),
            exchange='TAIFEX',
            delivery_month='202701',
        )
        cat_bundle = SimpleNamespace(
            kline_store=FakeKlineStore(),
            engine=SimpleNamespace(catalog=Catalog((custom_jan,))),
            resources=None,
            research_strategies=None,
        )
        days_with_cat = attach_research_strategies(cat_bundle, now=clock_dec17).settlement_days()
        self.assertIn(date(2026, 12, 16), days_with_cat)
        self.assertIn(date(2027, 1, 21), days_with_cat)
        self.assertNotIn(date(2027, 1, 20), days_with_cat)
        self.assertFalse(any((d.year, d.month) == (2027, 2) for d in days_with_cat))

    def test_attach_research_strategies_registers_tmfr1_background_sync_when_market_terminal_present(self):
        recorded: list[tuple] = []
        terminal = SimpleNamespace(keep_synced=lambda items: recorded.append(items))
        bundle = SimpleNamespace(
            kline_store=FakeKlineStore(),
            engine=None,
            resources=None,
            research_strategies=None,
            market_terminal=terminal,
        )
        board = attach_research_strategies(bundle)
        self.assertIs(bundle.research_strategies, board)
        self.assertEqual(recorded, [(watch_future('TMFR1'),)])


class Ds18ForwardBoardTests(unittest.TestCase):
    """M10 Test Plan #1 & #3: DS18 forward record in ResearchStrategyBoard (300k, fixed 1 MTX) + codec."""

    @staticmethod
    def _ds18_day_bars(day: date, *, trigger_morning: bool, settlement: bool = False, count: int | None = None) -> list[LiveBar]:
        total = count if count is not None else (SETTLEMENT_MINUTES if settlement else NORMAL_MINUTES)
        bars: list[LiveBar] = []
        for m in range(total):
            start = datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC) + timedelta(minutes=m)
            if m < 45 or not trigger_morning:
                o, h, lo, c = D('20000'), D('20010'), D('19990'), D('20000')
            elif m == 45:
                o, h, lo, c = D('20110'), D('20125'), D('20105'), D('20120')
            elif m == 141:
                # Profitable exit bar after 95-bar hold.
                o, h, lo, c = D('20180'), D('20190'), D('20170'), D('20180')
            else:
                o, h, lo, c = D('20120'), D('20130'), D('20110'), D('20120')
            bars.append(LiveBar('TAIFEX:TMFR1', start, start + timedelta(minutes=1), day, 'DAY', o, h, lo, c, 10, True))
        return bars

    def test_plan1_ds18_forward_start_mtx_parity_recent_12_and_today_completeness(self):
        # Build 3 days BEFORE 2026-12-01 (must be excluded from forward stats!) + 16 weekdays from 2026-12-01 onward
        # (including a settlement day 2026-12-16 and a <60% incomplete historical day 2026-12-04).
        pre_days = [date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)]
        fwd_days = [d for d in _weekdays_ending(date(2026, 12, 23), 17) if d >= DS18_FORWARD_START]
        self.assertEqual(fwd_days[0], DS18_FORWARD_START)
        settle_day = date(2026, 12, 16)
        incomplete_hist = date(2026, 12, 4)
        today = fwd_days[-1]  # 2026-12-23
        settle = frozenset({settle_day})

        bars: list[LiveBar] = []
        # Pre-12-01 days have morning signals -> must NOT enter DS18 forward stats!
        for d in pre_days:
            bars.extend(self._ds18_day_bars(d, trigger_morning=True))
        # Forward days before today: 14 complete trigger days + 1 incomplete (<60%) day -> 14 trades (> 12!).
        for d in fwd_days[:-1]:
            if d == incomplete_hist:
                bars.extend(self._ds18_day_bars(d, trigger_morning=True, count=100))
            elif d == settle_day:
                bars.extend(self._ds18_day_bars(d, trigger_morning=True, settlement=True))
            else:
                bars.extend(self._ds18_day_bars(d, trigger_morning=True))
        # Today starts with partial 200 bars (missing final minute 299!).
        bars.extend(self._ds18_day_bars(today, trigger_morning=True, count=200))

        store = FakeKlineStore(bars)
        clock = [datetime(today.year, today.month, today.day, 11, 0, tzinfo=TAIPEI).astimezone(UTC)]
        board = ResearchStrategyBoard(store, lambda: settle, lambda: clock[0])

        # 1. Intraday (11:00 Taipei): ES is ACCUMULATING (<81 sessions), but DS18 is ALREADY READY up to previous complete day!
        v_intraday = board.view(ResearchStrategyQuery())
        self.assertEqual(v_intraday.state, 'ACCUMULATING')
        self.assertIsNotNone(v_intraday.ds18)
        self.assertEqual(v_intraday.ds18.state, 'READY')
        self.assertEqual(v_intraday.ds18.today_status, 'in_progress')
        self.assertEqual(v_intraday.ds18.latest_date, fwd_days[-2])
        self.assertEqual(v_intraday.ds18.forward_start, DS18_FORWARD_START)
        self.assertEqual(v_intraday.ds18.capital, DS18_FORWARD_CAPITAL)
        self.assertEqual(v_intraday.ds18.fixed_quantity, DS18_FORWARD_QTY)

        # Direct run_ds18 parity on exact kept forward sessions (< today).
        kept_before_today = build_intraday_sessions(bars, settle, start_date=DS18_FORWARD_START, end_date=fwd_days[-2])
        direct = run_ds18(
            kept_before_today,
            capital=DS18_FORWARD_CAPITAL,
            fixed_quantity=DS18_FORWARD_QTY,
            point_value=MTX_POINT_VALUE,
            fee_per_side=MTX_FEE_PER_SIDE,
        )
        self.assertGreater(len(direct.trades), RECENT_TRADES)
        self.assertEqual(v_intraday.ds18.trading_days, len(kept_before_today))
        self.assertEqual(v_intraday.ds18.trade_count, len(direct.trades))
        self.assertEqual(v_intraday.ds18.win_count, sum(1 for t in direct.trades if t.net_pnl > 0))
        self.assertEqual(v_intraday.ds18.net_pnl, direct.net_pnl)
        self.assertEqual(v_intraday.ds18.max_drawdown, direct.max_drawdown)
        self.assertEqual(v_intraday.ds18.return_pct, (direct.net_pnl / DS18_FORWARD_CAPITAL) * D('100'))
        self.assertEqual(v_intraday.ds18.max_drawdown_pct, (direct.max_drawdown / DS18_FORWARD_CAPITAL) * D('100'))
        self.assertEqual(v_intraday.ds18.worst_trade, min(t.net_pnl for t in direct.trades))
        self.assertEqual(len(v_intraday.ds18.trades), RECENT_TRADES)
        self.assertEqual([t.trade_date for t in v_intraday.ds18.trades], [t.entry_date for t in direct.trades[-RECENT_TRADES:]])
        self.assertNotIn(pre_days[0], [t.trade_date for t in v_intraday.ds18.trades])

        # 2. Closed < 10 min (13:50 Taipei): today_status == 'awaiting_close_delay', today still excluded!
        clock[0] = datetime(today.year, today.month, today.day, 13, 50, tzinfo=TAIPEI).astimezone(UTC)
        v_await = board.view(ResearchStrategyQuery())
        self.assertEqual(v_await.ds18.today_status, 'awaiting_close_delay')
        self.assertEqual(v_await.ds18.latest_date, fwd_days[-2])

        # 3. Closed >= 10 min (13:56 Taipei), but today only has 200 bars (missing final minute 299!) -> 'incomplete', today excluded!
        clock[0] = datetime(today.year, today.month, today.day, 13, 56, tzinfo=TAIPEI).astimezone(UTC)
        v_incomp = board.view(ResearchStrategyQuery())
        self.assertEqual(v_incomp.ds18.today_status, 'incomplete')
        self.assertEqual(v_incomp.ds18.latest_date, fwd_days[-2])

        # Cache hit at same clock & store state makes 0 store.read calls.
        reads_before = len(store.read_calls)
        self.assertIs(board.view(ResearchStrategyQuery()), v_incomp)
        self.assertEqual(len(store.read_calls), reads_before)

        # 4. Remaining bars for today (200..299, including final minute 299) arrive -> cache invalidates, today INCLUDED!
        today_rest = self._ds18_day_bars(today, trigger_morning=True)[200:]
        store.bars.extend(today_rest)
        v_done = board.view(ResearchStrategyQuery())
        self.assertEqual(v_done.ds18.today_status, '')
        self.assertEqual(v_done.ds18.latest_date, today)
        self.assertEqual(v_done.ds18.trading_days, len(kept_before_today) + 1)
        self.assertEqual(len(v_done.ds18.latest_trades), 1)
        self.assertEqual(v_done.ds18.latest_trades[0].leg, 'ds18_morn_L')

        # 5. Codec wire omission when ds18=None & lossless round-trip when populated.
        plain = ResearchStrategyView('TAIFEX:TMFR1', 'EMPTY')
        wire_plain = dumps(plain)
        self.assertNotIn('"ds18"', wire_plain)
        self.assertEqual(loads(wire_plain), plain)
        self.assertEqual(loads(dumps(v_done)), v_done)

    def test_ds18_contract_validation(self):
        good = Ds18TradeView(date(2026, 12, 2), 'ds18_morn_L', 1, 1, 46, D('20121'), D('19921'), 141, D('20179'), 'time_exit', D('2800'))
        self.assertEqual(good.quantity, 1)
        for bad in ({'leg': 'leg1'}, {'side': 0}, {'quantity': 0}, {'entry_minute': -1}, {'reason': 'bogus'}):
            kw = dict(
                trade_date=date(2026, 12, 2),
                leg='ds18_morn_L',
                side=1,
                quantity=1,
                entry_minute=46,
                entry_price=D('20121'),
                stop_price=D('19921'),
                exit_minute=141,
                exit_price=D('20179'),
                reason='time_exit',
                net_pnl=D('2800'),
            )
            kw.update(bad)
            with self.subTest(bad=bad), self.assertRaises(DomainError):
                Ds18TradeView(**kw)
        for bad_view in ({'state': 'ACCUMULATING'}, {'today_status': 'bad'}, {'capital': D('0')}, {'fixed_quantity': 0}, {'max_drawdown': D('-1')}):
            with self.subTest(bad_view=bad_view), self.assertRaises(DomainError):
                Ds18ForwardView(**bad_view)

    def test_n3_ds18_failure_isolated_so_es_rows_stay_ready_and_identical(self):
        # Build 92 days ending 2026-12-04 so ES10/ES18 are READY and DS18 has forward days.
        end_day = date(2026, 12, 4)
        days = _weekdays_ending(end_day, 92)
        bars: list[LiveBar] = []
        base = 20000
        for idx in range(91):
            o = base + idx * 10
            bars.extend(_make_day_bars(days[idx], o, o + 80, o - 40, o + 40, volume=10))
        prev_close = base + 90 * 10 + 40
        bars.extend(_make_day_bars(days[91], prev_close + 150, prev_close + 160, prev_close - 20, prev_close - 10, volume=30))
        now = datetime(2026, 12, 4, 14, 0, tzinfo=TAIPEI).astimezone(UTC)

        baseline = ResearchStrategyBoard(FakeKlineStore(bars), frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual(baseline.state, 'READY')
        self.assertEqual(baseline.ds18.state, 'READY')

        with patch('quantlab.trading.application.research_strategy_board.run_ds18', side_effect=DomainError('ds18_calc_failed', 'boom')):
            isolated = ResearchStrategyBoard(FakeKlineStore(bars), frozenset, lambda: now).view(ResearchStrategyQuery())
        self.assertEqual(isolated.state, 'READY')
        self.assertEqual(isolated.rows, baseline.rows)
        self.assertEqual(isolated.data_date, baseline.data_date)
        self.assertEqual(isolated.ds18, Ds18ForwardView(state='EMPTY', code='ds18_calc_failed'))

    def test_n4_weekday_national_holiday_shows_no_incomplete_today_status(self):
        # 2026-12-25 is a Friday national holiday in Taiwan (built_in_calendar has 2026-12-24 then 2026-12-28).
        bars = []
        for d in (date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24)):
            bars.extend(self._ds18_day_bars(d, trigger_morning=True))
        store = FakeKlineStore(bars)
        holiday_after_close = datetime(2026, 12, 25, 14, 5, tzinfo=TAIPEI).astimezone(UTC)
        bundle = SimpleNamespace(kline_store=store, engine=None, resources=None, research_strategies=None)
        board = attach_research_strategies(bundle, now=lambda: holiday_after_close)

        holiday_view = board.view(ResearchStrategyQuery())
        self.assertEqual(holiday_view.ds18.state, 'READY')
        self.assertEqual(holiday_view.ds18.latest_date, date(2026, 12, 24))
        self.assertEqual(holiday_view.ds18.today_status, '')

        # Contrast: on an actual trading day (2026-12-28 Monday) after 13:55 with no today bars, today_status IS 'incomplete'.
        trading_day_after_close = datetime(2026, 12, 28, 14, 5, tzinfo=TAIPEI).astimezone(UTC)
        board_td = attach_research_strategies(bundle, now=lambda: trading_day_after_close)
        td_view = board_td.view(ResearchStrategyQuery())
        self.assertEqual(td_view.ds18.today_status, 'incomplete')

    def test_mutations_post_close_delay_with_complete_today_stale_boundary_and_worst_trade_min(self):
        # 1. Complete today (all 300 normal bars present) MUST still be excluded before close+10m (13:54) and included at 13:55.
        d1, d2 = date(2026, 12, 2), date(2026, 12, 3)
        complete_bars = self._ds18_day_bars(d1, trigger_morning=True) + self._ds18_day_bars(d2, trigger_morning=True)
        store = FakeKlineStore(complete_bars)
        clock = [datetime(2026, 12, 3, 13, 54, tzinfo=TAIPEI).astimezone(UTC)]
        board = ResearchStrategyBoard(store, frozenset, lambda: clock[0])

        before_delay = board.view(ResearchStrategyQuery())
        self.assertEqual(before_delay.ds18.today_status, 'awaiting_close_delay')
        self.assertEqual(before_delay.ds18.latest_date, d1)
        self.assertEqual(before_delay.ds18.trading_days, 1)

        clock[0] = datetime(2026, 12, 3, 13, 55, tzinfo=TAIPEI).astimezone(UTC)
        at_delay = board.view(ResearchStrategyQuery())
        self.assertEqual(at_delay.ds18.today_status, '')
        self.assertEqual(at_delay.ds18.latest_date, d2)
        self.assertEqual(at_delay.ds18.trading_days, 2)

        # 2. DS18 stale boundary: latest_date = 2026-12-03 -> 4 days later (12-07) False; 5 days later (12-08) True; intraday False.
        for label, moment, add_today_bar, expected_stale in (
            ('4_days_fresh', datetime(2026, 12, 7, 14, 0, tzinfo=TAIPEI).astimezone(UTC), False, False),
            ('5_days_stale', datetime(2026, 12, 8, 14, 0, tzinfo=TAIPEI).astimezone(UTC), False, True),
            ('intraday_not_stale', datetime(2026, 12, 10, 10, 0, tzinfo=TAIPEI).astimezone(UTC), True, False),
        ):
            with self.subTest(stale_case=label):
                case_bars = list(complete_bars)
                if add_today_bar:
                    case_bars.extend(self._ds18_day_bars(date(2026, 12, 10), trigger_morning=False, count=15))
                v = ResearchStrategyBoard(FakeKlineStore(case_bars), frozenset, lambda m=moment: m).view(ResearchStrategyQuery())
                self.assertEqual(v.ds18.stale, expected_stale)

        # 3. worst_trade picks exact minimum across trades with distinct P&L (worst trade strictly in the middle!).
        def _day_with_exit(day: date, exit_open: Decimal) -> list[LiveBar]:
            out = []
            for m in range(NORMAL_MINUTES):
                start = datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC) + timedelta(minutes=m)
                if m < 45:
                    o, h, lo, c = D('20000'), D('20010'), D('19990'), D('20000')
                elif m == 45:
                    o, h, lo, c = D('20110'), D('20125'), D('20105'), D('20120')
                elif m == 141:
                    o, h, lo, c = exit_open, exit_open + D('10'), exit_open - D('10'), exit_open
                else:
                    o, h, lo, c = D('20120'), D('20130'), D('20110'), D('20120')
                out.append(LiveBar('TAIFEX:TMFR1', start, start + timedelta(minutes=1), day, 'DAY', o, h, lo, c, 10, True))
            return out

        # Trade 1 (12-01): +80 pts; Trade 2 (12-02): -100 pts (worst, in the middle!); Trade 3 (12-03): +20 pts.
        mixed_bars = (
            _day_with_exit(date(2026, 12, 1), D('20200')) + _day_with_exit(date(2026, 12, 2), D('20020')) + _day_with_exit(date(2026, 12, 3), D('20140'))
        )
        mixed_now = datetime(2026, 12, 3, 14, 0, tzinfo=TAIPEI).astimezone(UTC)
        mixed_view = ResearchStrategyBoard(FakeKlineStore(mixed_bars), frozenset, lambda: mixed_now).view(ResearchStrategyQuery())
        pnls = [t.net_pnl for t in mixed_view.ds18.trades]
        self.assertEqual(len(pnls), 3)
        self.assertLess(pnls[1], D('0'))
        self.assertGreater(pnls[0], D('0'))
        self.assertGreater(pnls[2], D('0'))
        self.assertEqual(mixed_view.ds18.worst_trade, pnls[1])
        self.assertEqual(mixed_view.ds18.worst_trade, min(pnls))


if __name__ == '__main__':
    unittest.main()
