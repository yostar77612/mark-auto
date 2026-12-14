"""Researched 1m intraday model for the TMF day session (DS18): pure rules, no I/O.

Ported verbatim from D-SCALP research (``MarkAuto-research/scripts/scalp/``: ``families_b4.py``,
``families_b9b.py`` ``DS18_FROZEN``, ``engine.py`` ``run_backtest``, ``markets.py`` ``TMF_SPEC``).
All arithmetic uses ``Decimal``; rolling median is computed strictly within a single day session
over the trailing up to 60 present 1m bars (minimum 10 bars, even count averaged like pandas).
"""

from __future__ import annotations

from bisect import bisect_left, insort
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .research_strategies import (
    MARGIN_CAP,
    MARGIN_RATE,
    POINT_VALUE,
    SLIPPAGE_POINTS,
    fee_tax,
)
from .validation import DomainError

STRATEGY_ID = 'DS18'

MED_WINDOW = 60
MED_MIN_PERIODS = 10
WARMUP_MIN_SIGNAL_IDX = 10
NO_NEW_ENTRY_MINS_TO_CLOSE = 30
FORCED_EXIT_MINS_TO_CLOSE = 5
MIN_DISTANCE_MULT = Decimal('2')

DEFAULT_CAPITAL = Decimal('1000000')
DEFAULT_RISK_FRACTION = Decimal('0.01')

# Frozen D-0043 (DS18) parameters.
DS18_VOL_M = Decimal('5.5')
DS18_VOL_A = Decimal('5.5')
DS18_Z_M = Decimal('5.5')
DS18_Z_A = Decimal('2.0')
DS18_STOP_MULT = Decimal('10')
DS18_MORNING_MAX_HOLD = 95
DS18_MORNING_MINUTE = 45
DS18_MORNING_LONG_POS = Decimal('0.75')
DS18_MORNING_SHORT_POS = Decimal('0.25')
DS18_AFTERNOON_MIN_MINUTE = 142
DS18_AFTERNOON_MIN_REM = 120
DS18_AFTERNOON_MAX_REM = 150
DS18_AFTERNOON_SHORT_POS = Decimal('0.30')
BPS_SCALE = Decimal('10000')

_ZERO = Decimal('0')
_TWO = Decimal('2')


@dataclass(frozen=True)
class IntradayBar:
    """One completed 1m day-session bar."""

    minute_idx: int  # minutes after 08:45 Taipei (0 .. session_minutes - 1)
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class IntradaySession:
    """One day session of ordered 1m bars."""

    trade_date: date
    settlement: bool
    session_minutes: int  # 300 on normal days, 285 on final settlement days
    bars: tuple[IntradayBar, ...]


@dataclass(frozen=True)
class IntradaySignal:
    """Entry signal decided at a bar's close."""

    side: int  # +1 LONG, -1 SHORT
    leg: str  # 'ds18_morn_L', 'ds18_morn_S', or 'ds18_aft_S'
    stop_distance: Decimal
    max_hold_bars: int | None


@dataclass(frozen=True)
class IntradayTrade:
    """One completed intraday trade."""

    leg: str
    side: int
    quantity: int
    entry_date: date
    entry_minute: int
    entry_fill: Decimal
    stop: Decimal
    exit_date: date
    exit_minute: int
    exit_fill: Decimal
    reason: str
    net_pnl: Decimal

    @property
    def points(self) -> Decimal:
        return (self.exit_fill - self.entry_fill) * self.side


@dataclass(frozen=True)
class IntradayModelResult:
    """Replay summary for DS18 over an ordered sequence of day sessions."""

    strategy_id: str
    initial_capital: Decimal
    final_capital: Decimal
    net_pnl: Decimal
    max_drawdown: Decimal
    trades: tuple[IntradayTrade, ...]
    sessions_run: int
    first_date: date | None
    last_date: date | None
    total_signals: int = 0
    skipped_zero_qty: int = 0
    entry_bar_missing: int = 0
    forced_close_missing: int = 0


def _median_sorted(values: list[Decimal]) -> Decimal:
    count = len(values)
    mid = count // 2
    if count % 2 == 1:
        return values[mid]
    return (values[mid - 1] + values[mid]) / _TWO


def rolling_median_range(bars: Sequence[IntradayBar], t: int) -> Decimal | None:
    """Causal rolling median of (high - low) over bars[max(0, t - 59) .. t], requiring >= 10 bars."""
    if t < MED_MIN_PERIODS - 1 or t >= len(bars):
        return None
    start = max(0, t - MED_WINDOW + 1)
    ranges = sorted(bars[i].high - bars[i].low for i in range(start, t + 1))
    return _median_sorted(ranges)


def _session_rolling_medians(bars: Sequence[IntradayBar]) -> list[Decimal | None]:
    """Causal rolling median of (high - low) across every bar index in one session."""
    result: list[Decimal | None] = []
    window_vals: list[Decimal] = []
    ordered: list[Decimal] = []
    for bar in bars:
        rng = bar.high - bar.low
        window_vals.append(rng)
        insort(ordered, rng)
        if len(window_vals) > MED_WINDOW:
            expired = window_vals.pop(0)
            ordered.pop(bisect_left(ordered, expired))
        if len(ordered) < MED_MIN_PERIODS:
            result.append(None)
        else:
            result.append(_median_sorted(ordered))
    return result


def ds18_stop_price(entry_fill: Decimal, stop_distance: Decimal, side: int) -> Decimal:
    """Protective stop anchored at entry_fill, rounded outward to whole TMF ticks."""
    raw = entry_fill - side * stop_distance
    return raw.to_integral_value(rounding=ROUND_FLOOR if side > 0 else ROUND_CEILING)


def ds18_loss_at_stop(entry_ref: Decimal, stop_price: Decimal, quantity: int) -> Decimal:
    """Planned full-in loss at protective stop for ``quantity`` TMF contracts."""
    if quantity <= 0:
        return _ZERO
    dist_loss = abs(entry_ref - stop_price) * POINT_VALUE * quantity
    rt_fee_tax = fee_tax(entry_ref, quantity) + fee_tax(stop_price, quantity)
    rt_slip = _TWO * SLIPPAGE_POINTS * POINT_VALUE * quantity
    return dist_loss + rt_fee_tax + rt_slip


def ds18_contracts_for(
    capital: Decimal,
    entry_ref: Decimal,
    stop_price: Decimal,
    side: int,
    *,
    risk_fraction: Decimal = DEFAULT_RISK_FRACTION,
) -> int:
    """Whole TMF contracts within ``risk_fraction`` of capital and 50% conservative margin cap."""
    if capital <= _ZERO or entry_ref <= _ZERO or stop_price <= _ZERO or risk_fraction <= _ZERO:
        return 0
    if (side > 0 and stop_price >= entry_ref) or (side < 0 and stop_price <= entry_ref):
        return 0
    margin_per_unit = MARGIN_RATE * entry_ref * POINT_VALUE
    if margin_per_unit <= _ZERO:
        return 0
    margin_cap = int((MARGIN_CAP * capital) // margin_per_unit)
    if margin_cap < 1:
        return 0
    risk_budget = capital * risk_fraction
    lo, hi = 0, margin_cap
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if ds18_loss_at_stop(entry_ref, stop_price, mid) <= risk_budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _prepare_session_signals(
    session: IntradaySession,
    medians: Sequence[Decimal | None],
    *,
    up_to: int | None = None,
) -> dict[int, IntradaySignal]:
    """Generate DS18 entry signals causally for bars 0..up_to within a single session."""
    bars = session.bars
    n = len(bars)
    if n == 0:
        return {}
    limit = n - 1 if up_to is None else min(up_to, n - 1)
    if limit < 0:
        return {}

    o0 = bars[0].open
    run_hi = bars[0].high
    run_lo = bars[0].low
    aft_triggered = False
    signals: dict[int, IntradaySignal] = {}

    for i in range(limit + 1):
        bar = bars[i]
        if bar.high > run_hi:
            run_hi = bar.high
        if bar.low < run_lo:
            run_lo = bar.low
        med = medians[i]
        if med is None or med <= _ZERO:
            continue
        ct = bar.close
        if ct <= _ZERO:
            continue
        span = run_hi - run_lo
        if span <= _ZERO:
            continue
        med_bps = (med / ct) * BPS_SCALE
        pos = (ct - run_lo) / span
        mi = bar.minute_idx
        m_rem = session.session_minutes - mi

        if mi == DS18_MORNING_MINUTE and med_bps >= DS18_VOL_M:
            drift = ct - o0
            if drift >= DS18_Z_M * med and pos >= DS18_MORNING_LONG_POS:
                signals[i] = IntradaySignal(1, 'ds18_morn_L', DS18_STOP_MULT * med, DS18_MORNING_MAX_HOLD)
            elif drift <= -DS18_Z_M * med and pos <= DS18_MORNING_SHORT_POS:
                signals[i] = IntradaySignal(-1, 'ds18_morn_S', DS18_STOP_MULT * med, DS18_MORNING_MAX_HOLD)

        if not aft_triggered and mi >= DS18_AFTERNOON_MIN_MINUTE and DS18_AFTERNOON_MIN_REM <= m_rem <= DS18_AFTERNOON_MAX_REM and med_bps >= DS18_VOL_A:
            if ct < o0 - DS18_Z_A * med and pos <= DS18_AFTERNOON_SHORT_POS:
                signals[i] = IntradaySignal(-1, 'ds18_aft_S', DS18_STOP_MULT * med, None)
                aft_triggered = True
    return signals


def ds18_signal(session: IntradaySession, t: int) -> IntradaySignal | None:
    """Evaluate DS18 causally at bar index ``t`` using only bars ``0..t`` of ``session``."""
    bars = session.bars
    if t < WARMUP_MIN_SIGNAL_IDX or t >= len(bars):
        return None
    medians = _session_rolling_medians(bars[: t + 1])
    signals = _prepare_session_signals(session, medians, up_to=t)
    return signals.get(t)


def _close_trade(
    *,
    session_date: date,
    side: int,
    quantity: int,
    leg: str,
    entry_minute: int,
    exit_minute: int,
    entry_fill: Decimal,
    stop: Decimal,
    exit_fill: Decimal,
    reason: str,
) -> IntradayTrade:
    filled_pnl = (exit_fill - entry_fill) * POINT_VALUE * quantity * side
    costs = fee_tax(entry_fill, quantity) + fee_tax(exit_fill, quantity)
    return IntradayTrade(
        leg=leg,
        side=side,
        quantity=quantity,
        entry_date=session_date,
        entry_minute=entry_minute,
        entry_fill=entry_fill,
        stop=stop,
        exit_date=session_date,
        exit_minute=exit_minute,
        exit_fill=exit_fill,
        reason=reason,
        net_pnl=filled_pnl - costs,
    )


def run_ds18(
    sessions: Sequence[IntradaySession],
    capital: Decimal = DEFAULT_CAPITAL,
    risk_fraction: Decimal = DEFAULT_RISK_FRACTION,
) -> IntradayModelResult:
    """Replay DS18 across an ordered sequence of day sessions with research-engine fill parity."""
    if not capital.is_finite() or capital <= _ZERO:
        raise DomainError('validation_failed', 'ds18 capital')
    if not risk_fraction.is_finite() or not (_ZERO < risk_fraction <= Decimal('0.05')):
        raise DomainError('validation_failed', 'ds18 risk_fraction')

    initial = Decimal(capital)
    equity = initial
    peak_equity = initial
    max_drawdown = _ZERO
    trades: list[IntradayTrade] = []

    total_signals = 0
    skipped_zero_qty = 0
    entry_bar_missing = 0
    forced_close_missing = 0

    for session in sessions:
        bars = session.bars
        n = len(bars)
        if n <= WARMUP_MIN_SIGNAL_IDX + 1:
            continue

        medians = _session_rolling_medians(bars)
        signals = _prepare_session_signals(session, medians)

        pos_active = False
        pos_side = 0
        pos_qty = 0
        pos_entry_idx = 0
        pos_entry_min = 0
        pos_entry_fill = _ZERO
        pos_stop = _ZERO
        pos_max_hold: int | None = None
        pos_leg = ''
        pending_exit_reason: str | None = None

        pend_entry: tuple[IntradaySignal, Decimal, int] | None = None

        def record_close(exit_minute: int, exit_ref: Decimal, reason: str) -> None:
            nonlocal equity, peak_equity, max_drawdown, pos_active, pending_exit_reason
            exit_fill = exit_ref - pos_side * SLIPPAGE_POINTS
            trade = _close_trade(
                session_date=session.trade_date,
                side=pos_side,
                quantity=pos_qty,
                leg=pos_leg,
                entry_minute=pos_entry_min,
                exit_minute=exit_minute,
                entry_fill=pos_entry_fill,
                stop=pos_stop,
                exit_fill=exit_fill,
                reason=reason,
            )
            trades.append(trade)
            equity += trade.net_pnl
            if equity > peak_equity:
                peak_equity = equity
            dd = peak_equity - equity
            if dd > max_drawdown:
                max_drawdown = dd
            pos_active = False
            pending_exit_reason = None

        for i, bar in enumerate(bars):
            o, h, l = bar.open, bar.high, bar.low
            m_idx = bar.minute_idx
            m_rem = session.session_minutes - m_idx
            entered_this_bar = False

            # Phase 1: Bar OPEN — forced close, pending close-evaluated exit, or pending market entry.
            if pos_active:
                if m_rem <= FORCED_EXIT_MINS_TO_CLOSE:
                    record_close(m_idx, o, 'forced_close')
                elif pending_exit_reason is not None:
                    record_close(m_idx, o, pending_exit_reason)
            elif pend_entry is not None:
                sig, sig_med, expected_min = pend_entry
                pend_entry = None
                if m_idx != expected_min:
                    entry_bar_missing += 1
                elif m_rem <= NO_NEW_ENTRY_MINS_TO_CLOSE:
                    pass
                else:
                    entry_fill = o + sig.side * SLIPPAGE_POINTS
                    stop_p = ds18_stop_price(entry_fill, sig.stop_distance, sig.side)
                    if abs(entry_fill - stop_p) > MIN_DISTANCE_MULT * sig_med:
                        qty = ds18_contracts_for(equity, o, stop_p, sig.side, risk_fraction=risk_fraction)
                        if qty < 1:
                            skipped_zero_qty += 1
                        else:
                            pos_active = True
                            entered_this_bar = True
                            pos_side = sig.side
                            pos_qty = qty
                            pos_entry_idx = i
                            pos_entry_min = m_idx
                            pos_entry_fill = entry_fill
                            pos_stop = stop_p
                            pos_max_hold = sig.max_hold_bars
                            pos_leg = sig.leg
                            pending_exit_reason = None

            # Phase 2: Intrabar protective STOP check (including entry bar; gap-through uses open on later bars).
            if pos_active:
                stopped = (l <= pos_stop) if pos_side > 0 else (h >= pos_stop)
                if stopped:
                    if not entered_this_bar:
                        exit_ref = (o if o <= pos_stop else pos_stop) if pos_side > 0 else (o if o >= pos_stop else pos_stop)
                    else:
                        exit_ref = pos_stop
                    record_close(m_idx, exit_ref, 'stop')

            # Phase 3: Bar CLOSE — holding limit check or new entry signal.
            if pos_active:
                bars_held = i - pos_entry_idx + 1
                if pos_max_hold is not None and bars_held >= pos_max_hold:
                    pending_exit_reason = 'time_exit'
            else:
                next_min_rem = m_rem - 1
                if pend_entry is None and i >= WARMUP_MIN_SIGNAL_IDX and next_min_rem > NO_NEW_ENTRY_MINS_TO_CLOSE:
                    sig = signals.get(i)
                    if sig is not None:
                        total_signals += 1
                        med = medians[i]
                        if med is not None and med > _ZERO and sig.stop_distance > MIN_DISTANCE_MULT * med:
                            if i + 1 >= n:
                                entry_bar_missing += 1
                            else:
                                pend_entry = (sig, med, m_idx + 1)

        # End-of-session safety cleanup.
        if pend_entry is not None:
            entry_bar_missing += 1
            pend_entry = None
        if pos_active:
            record_close(bars[-1].minute_idx, bars[-1].close, 'forced_close_tail_missing')
            forced_close_missing += 1

    return IntradayModelResult(
        strategy_id=STRATEGY_ID,
        initial_capital=initial,
        final_capital=equity,
        net_pnl=equity - initial,
        max_drawdown=max_drawdown,
        trades=tuple(trades),
        sessions_run=len(sessions),
        first_date=sessions[0].trade_date if sessions else None,
        last_date=sessions[-1].trade_date if sessions else None,
        total_signals=total_signals,
        skipped_zero_qty=skipped_zero_qty,
        entry_bar_missing=entry_bar_missing,
        forced_close_missing=forced_close_missing,
    )
