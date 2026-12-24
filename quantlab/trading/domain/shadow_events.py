"""What the shadow record decides and compares (M12-A): pure functions, no I/O.

The rules are not written here. DS18 is replayed by ``run_ds18`` and ES10/ES18 by ``run_model``; a decision is whatever
those functions report for the minutes known so far. Live minute by minute, the events are the same as those of one
replay over the whole day, which is what makes the record a check of the program and not a second strategy.

A price is in index points. A positive price gap is a price worse for the trade than the one the model assumes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json

from . import intraday_models as ds18
from . import research_strategies as es
from .live_bars import LiveBar

INSTRUMENT_ID = 'TAIFEX:TMFR1'
# The id of the research that froze the rules; the recorded version adds a digest of the parameters.
_RESEARCH_IDS = {'DS18': 'D-0043', 'ES10': 'E-0057', 'ES18': 'E-0103'}
STOP_REASONS = ('stop', 'stop_gap')
# Exits that the close of the minute before already decides; the model fills them at the next open.
AT_OPEN_REASONS = ('time_exit', 'forced_close', 'settlement_forced_close')
_NOT_AN_EXIT = 'forced_close_tail_missing'  # the data ended while the position was open: it is still open
_NO_COVERAGE_LIMIT = Decimal('0')  # a day in progress is short of minutes by nature
_DS18_QUANTITY = 1


@dataclass(frozen=True)
class ShadowEvent:
    """One entry or exit of a replay: the model's fill, slippage included."""

    action: str  # ENTER or EXIT
    entry_date: date
    trade_date: date  # the day of this action
    leg: str
    side: int
    minute: int
    price: Decimal
    reason: str = ''
    quantity: int = 1
    net_pnl: Decimal | None = None  # of the whole trade, on its exit


@dataclass(frozen=True)
class OpenPosition:
    leg: str
    side: int
    stop: Decimal
    entry_date: date


@dataclass(frozen=True)
class Replay:
    events: tuple[ShadowEvent, ...] = ()
    position: OpenPosition | None = None


@dataclass(frozen=True)
class ShadowDecision:
    """A decision as the shadow made it, with the first price seen once it was made. No order exists behind it."""

    strategy_id: str
    version: str
    params: str
    commit: str
    decision_minute: int  # the minute whose close (or, for a stop, whose trade) decided; -1: before the open
    event: ShadowEvent
    seen_price: Decimal
    source_at: datetime
    received_at: datetime
    delay_seconds: Decimal


def session_minutes(settlement: bool) -> int:
    return es.SETTLEMENT_MINUTES if settlement else es.NORMAL_MINUTES


def session_open(day: date) -> datetime:
    return datetime.combine(day, es.SESSION_OPEN, es.TAIPEI)


def session_end(day: date, settlement: bool) -> datetime:
    return session_open(day) + timedelta(minutes=session_minutes(settlement))


def minute_index(bar: LiveBar, settlement_days: frozenset[date]) -> int | None:
    """The minute of the day session the bar belongs to, or None when it belongs to none."""
    local = bar.start.astimezone(es.TAIPEI)
    day = local.date()
    if bar.session != 'DAY' or bar.trade_date != day or day.weekday() >= 5:
        return None
    index = local.hour * 60 + local.minute - (es.SESSION_OPEN.hour * 60 + es.SESSION_OPEN.minute)
    return index if 0 <= index < session_minutes(day in settlement_days) else None


def following_minute(bar: LiveBar) -> LiveBar:
    """A flat minute after ``bar``: replayed with it, the model shows what it has already decided to do at the next open."""
    close = bar.close
    return LiveBar(bar.instrument_id, bar.end, bar.end + timedelta(minutes=1), bar.trade_date, bar.session, close, close, close, close, 0)


def ds18_replay(bars: Sequence[LiveBar], settlement_days: frozenset[date]) -> Replay:
    """DS18 over the minutes of one day session known so far, with the fixed one MTX contract."""
    sessions = ds18.build_intraday_sessions(bars, settlement_days, min_coverage=_NO_COVERAGE_LIMIT)
    result = ds18.run_ds18(sessions, fixed_quantity=_DS18_QUANTITY, point_value=ds18.MTX_POINT_VALUE, fee_per_side=ds18.MTX_FEE_PER_SIDE)
    events, position = [], None
    for trade in result.trades:
        entry = ShadowEvent('ENTER', trade.entry_date, trade.entry_date, trade.leg, trade.side, trade.entry_minute, trade.entry_fill, quantity=trade.quantity)
        events.append(entry)
        if trade.reason == _NOT_AN_EXIT:
            position = OpenPosition(trade.leg, trade.side, trade.stop, trade.entry_date)
        else:
            events.append(
                ShadowEvent(
                    'EXIT',
                    trade.entry_date,
                    trade.exit_date,
                    trade.leg,
                    trade.side,
                    trade.exit_minute,
                    trade.exit_fill,
                    trade.reason,
                    trade.quantity,
                    trade.net_pnl,
                )
            )
    return Replay(tuple(events), position)


def es_replay(history: es.SessionSet, bars: Sequence[LiveBar], strategy_id: str, day: date) -> Replay:
    """ES10/ES18 over the closed sessions before ``day`` plus the minutes of ``day`` known so far.

    Only what happens on ``day`` is returned, with the position the model holds after those minutes. The model also
    judges the close of its last session; that concerns the next open and is left out.
    """
    today = es.build_sessions(bars, history.settlement_days, min_coverage=_NO_COVERAGE_LIMIT).sessions
    if not today:
        return Replay()
    sessions = es.SessionSet((*history.sessions, *today), history.skipped, history.settlement_days)
    result = es.run_model(sessions, strategy_id)
    first = today[0].minutes[0].index
    events = []
    for trade in result.trades:
        if trade.entry_date == day:
            events.append(ShadowEvent('ENTER', day, day, trade.leg, trade.side, trade.entry_minute, trade.entry_fill, quantity=trade.quantity))
        if trade.exit_date == day:
            events.append(
                ShadowEvent(
                    'EXIT',
                    trade.entry_date,
                    day,
                    trade.leg,
                    trade.side,
                    trade.exit_minute,
                    trade.exit_fill,
                    trade.reason,
                    trade.quantity,
                    trade.net_pnl,
                )
            )
    held = result.position
    position = None
    if held is not None:
        position = OpenPosition(held.leg, held.side, held.stop, held.entry_date)
        if held.entry_date == day:  # a position is only ever opened at the first minute of a session
            events.append(ShadowEvent('ENTER', day, day, held.leg, held.side, first, held.entry_fill, quantity=held.quantity))
    return Replay(tuple(events), position)


def replay(strategy_id: str, history: es.SessionSet | None, bars: Sequence[LiveBar], settlement_days: frozenset[date], day: date) -> Replay:
    if strategy_id == 'DS18':
        return ds18_replay(bars, settlement_days)
    return es_replay(history, bars, strategy_id, day)


def history_gap(history: es.SessionSet, previous_day: date) -> str:
    """Why these closed sessions cannot say what the daily models do on the day after ``previous_day``, or ''.

    The models have no signal before their warm-up, and they decide by the close of the trading day before: with an
    earlier close in its place they would answer a different question.
    """
    if len(history.sessions) <= es.WARMUP_SESSIONS:
        return 'research_model_data_insufficient'
    return '' if history.sessions[-1].trade_date == previous_day else 'shadow_previous_day_missing'


def history_digest(history: es.SessionSet) -> str:
    """A mark of the closed sessions a day was decided with. Equal numbers give an equal mark, however they are written."""
    result = sha256()
    for session in history.sessions:
        minutes = (f'{m.index},{m.open.normalize()},{m.high.normalize()},{m.low.normalize()},{m.close.normalize()},{m.volume}' for m in session.minutes)
        result.update(f'{session.trade_date},{session.settlement}:{";".join(minutes)}|'.encode())
    return result.hexdigest()


def touched(position: OpenPosition, bar: LiveBar) -> bool:
    """Whether the minute has reached the stop: the trigger to replay, which alone says whether it is an exit."""
    return bar.low <= position.stop if position.side > 0 else bar.high >= position.stop


def shadow_fill(action: str, side: int, seen: Decimal) -> Decimal:
    """The seen price with the slippage the model charges, so that both are compared on the same cost basis."""
    return seen + (side if action == 'ENTER' else -side) * es.SLIPPAGE_POINTS


def price_gap(action: str, side: int, model_fill: Decimal, seen: Decimal) -> Decimal:
    difference = shadow_fill(action, side, seen) - model_fill
    return side * difference if action == 'ENTER' else -side * difference


def point_value(strategy_id: str) -> Decimal:
    return ds18.MTX_POINT_VALUE if strategy_id == 'DS18' else es.POINT_VALUE


def round_trip_net(strategy_id: str, side: int, entry_fill: Decimal, exit_fill: Decimal, quantity: int) -> Decimal:
    """Net TWD of a trade at these fills, with the fees and the tax of the model."""
    if strategy_id == 'DS18':
        return ds18.net_pnl(side, entry_fill, exit_fill, quantity, point_value=ds18.MTX_POINT_VALUE, fee_per_side=ds18.MTX_FEE_PER_SIDE)
    gross = (exit_fill - entry_fill) * es.POINT_VALUE * quantity * side
    return gross - es.fee_tax(entry_fill, quantity) - es.fee_tax(exit_fill, quantity)


def strategy_params(strategy_id: str) -> str:
    """Every number the replay depends on, as recorded with each decision."""
    if strategy_id == 'DS18':
        values = {
            'vol_m': ds18.DS18_VOL_M,
            'vol_a': ds18.DS18_VOL_A,
            'z_m': ds18.DS18_Z_M,
            'z_a': ds18.DS18_Z_A,
            'stop_mult': ds18.DS18_STOP_MULT,
            'morning_max_hold': ds18.DS18_MORNING_MAX_HOLD,
            'morning_minute': ds18.DS18_MORNING_MINUTE,
            'morning_long_pos': ds18.DS18_MORNING_LONG_POS,
            'morning_short_pos': ds18.DS18_MORNING_SHORT_POS,
            'afternoon_min_minute': ds18.DS18_AFTERNOON_MIN_MINUTE,
            'afternoon_min_remaining': ds18.DS18_AFTERNOON_MIN_REM,
            'afternoon_max_remaining': ds18.DS18_AFTERNOON_MAX_REM,
            'afternoon_short_pos': ds18.DS18_AFTERNOON_SHORT_POS,
            'median_window': ds18.MED_WINDOW,
            'median_min_periods': ds18.MED_MIN_PERIODS,
            'warmup': ds18.WARMUP_MIN_SIGNAL_IDX,
            'no_new_entry_minutes': ds18.NO_NEW_ENTRY_MINS_TO_CLOSE,
            'forced_exit_minutes': ds18.FORCED_EXIT_MINS_TO_CLOSE,
            'min_distance_mult': ds18.MIN_DISTANCE_MULT,
            'quantity': _DS18_QUANTITY,
            'point_value': ds18.MTX_POINT_VALUE,
            'fee_per_side': ds18.MTX_FEE_PER_SIDE,
        }
    else:
        values = {
            'ibs_th': es.IBS_TH,
            'rsi_th': es.RSI_TH,
            'sma_len': es.SMA_LEN,
            'stop_atr': es.STOP_ATR,
            'leg5_vol_mult': es.LEG5_VOL_MULT,
            'leg5_body_frac': es.LEG5_BODY_FRAC,
            'leg5_max_hold': es.LEG5_MAX_HOLD,
            'warmup_sessions': es.WARMUP_SESSIONS,
            'forced_exit_minutes': es.FORCED_MINUTES_TO_CLOSE,
            'capital': es.DEFAULT_CAPITAL,
            'risk_fraction': es.DEFAULT_RISK_FRACTION,
            'point_value': es.POINT_VALUE,
            'fee_per_side': es.FEE_PER_SIDE,
        }
    values.update(tax_rate=es.TAX_RATE, slippage_points=es.SLIPPAGE_POINTS)
    return json.dumps({name: str(value) for name, value in values.items()}, sort_keys=True, separators=(',', ':'))


def strategy_version(strategy_id: str) -> str:
    """A changed parameter is a new version, whose record starts again."""
    return f'{_RESEARCH_IDS[strategy_id]}.{sha256(strategy_params(strategy_id).encode()).hexdigest()[:8]}'


def observation_gap(history: Iterable[LiveBar], seen: Mapping[int, bool], settlement_days: frozenset[date]) -> str:
    """Why the shadow did not see the whole day, or '' when every stored minute was seen complete.

    ``seen`` maps a minute of the session to whether the shadow's bar of it was incomplete. A minute whose every trade
    was lost leaves no trace live, so only the stored minutes after the close can tell.
    """
    if not seen:
        return 'shadow_not_running'
    for bar in history:
        index = minute_index(bar, settlement_days)
        if index is not None and seen.get(index, True):
            return 'shadow_minute_incomplete' if index in seen else 'shadow_minutes_missing'
    return ''


def history_covers(history: Iterable[LiveBar], seen: Mapping[int, bool], settlement_days: frozenset[date]) -> bool:
    """Whether the downloaded minutes hold every minute the shadow saw complete: a trade was there, so the minute exists."""
    stored = {minute_index(bar, settlement_days) for bar in history}
    return all(incomplete or index in stored for index, incomplete in seen.items())


def reaches_the_close(history: Iterable[LiveBar], settlement_days: frozenset[date]) -> bool:
    return any(minute_index(bar, settlement_days) == session_minutes(bar.trade_date in settlement_days) - 1 for bar in history)


@dataclass(frozen=True)
class TradeSides:
    """The entry and exit of one trade on each side; None where that side has none."""

    model_entry: ShadowEvent | None = None
    model_exit: ShadowEvent | None = None
    shadow_entry: ShadowDecision | None = None
    shadow_exit: ShadowDecision | None = None


def classify(trade: TradeSides) -> str:
    """MATCH, PRICE, TIME, MISSED or EXTRA of a trade whose days were fully observed."""
    pairs = ((trade.model_entry, trade.shadow_entry), (trade.model_exit, trade.shadow_exit))
    if any(model is not None and shadow is None for model, shadow in pairs):
        return 'MISSED'
    if any(model is None and shadow is not None for model, shadow in pairs):
        return 'EXTRA'
    present = [(model, shadow) for model, shadow in pairs if model is not None]
    if any(model.minute != shadow.event.minute or model.reason != shadow.event.reason for model, shadow in present):
        return 'TIME'
    if any(price_gap(model.action, model.side, model.price, shadow.seen_price) != 0 for model, shadow in present):
        return 'PRICE'
    return 'MATCH'
