"""Durable automatic execution claims. Caller journals each returned state first."""

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from quantlab.trading.domain.auto_cycle import EvaluationCursor, ForceExitWindow, force_exit_due, should_evaluate
from quantlab.trading.application.codec import register
from quantlab.trading.domain.models import OrderStatus
from .daily_state import DailyIntent, DailyState
from . import daily_state as daily_claims


@dataclass(frozen=True)
class EvaluationStatus:
    cursor: EvaluationCursor
    evaluated_at: datetime
    next_evaluation_at: datetime | None = None
    phase: str = 'CLAIMED'
    order_result: OrderStatus | None = None
    order_id: str = ''
    code: str = ''


@dataclass(frozen=True)
class ForcedAttempt:
    lot_id: str
    attempt: int
    attempted_at: datetime
    status: OrderStatus = OrderStatus.SUBMITTING
    order_id: str = ''

    @property
    def key(self) -> str:
        return f'forced-exit:{self.lot_id}:{self.attempt}'


@dataclass(frozen=True)
class IntradayModelDecision:
    """Durable verified entry decision for intraday research-model strategies (DS18)."""

    key: str
    strategy_id: str
    version: int
    instrument_id: str
    trade_date: date
    bar_end: datetime
    side: str
    leg: str
    stop_price: Decimal
    max_hold_bars: int | None = None
    # Retained for wire/journal backward compatibility; unused by runtime logic.
    order_id: str = ''


@dataclass(frozen=True)
class AutomaticState:
    auto_paused: bool = True
    reasons: tuple[str, ...] = ('program_restarted',)
    resumed_at: datetime | None = None
    evaluations: tuple[EvaluationStatus, ...] = ()
    forced_attempts: tuple[ForcedAttempt, ...] = ()
    daily: DailyState = DailyState()
    research_model_daily_locks: tuple[date, ...] = ()
    intraday_decisions: tuple[IntradayModelDecision, ...] = ()
    intraday_afternoon_days: tuple[tuple[str, int, date], ...] = ()

    @property
    def cursors(self) -> tuple[EvaluationCursor, ...]:
        return tuple(row.cursor for row in self.evaluations)


INTRADAY_RETENTION_DAYS = 10


def _intraday_retention_cutoff(
    trading_day: date,
    calendar_days: tuple[date, ...],
    decisions: tuple[IntradayModelDecision, ...],
    afternoon_days: tuple[tuple[str, int, date], ...],
) -> date | None:
    """Earliest trading day kept so intraday histories stay bounded to the last 10 trading days."""
    cal_elapsed = sorted({d for d in calendar_days if d <= trading_day})
    if len(cal_elapsed) >= INTRADAY_RETENTION_DAYS:
        return cal_elapsed[-INTRADAY_RETENTION_DAYS]
    known = sorted(
        {
            *cal_elapsed,
            *(row.trade_date for row in decisions if row.trade_date <= trading_day),
            *(tag[2] for tag in afternoon_days if tag[2] <= trading_day),
        }
    )
    if len(known) > INTRADAY_RETENTION_DAYS:
        return known[-INTRADAY_RETENTION_DAYS]
    return None


def _prune_intraday_history(
    decisions: tuple[IntradayModelDecision, ...],
    afternoon_days: tuple[tuple[str, int, date], ...],
    trading_day: date,
    calendar_days: tuple[date, ...],
) -> tuple[tuple[IntradayModelDecision, ...], tuple[tuple[str, int, date], ...]]:
    cutoff = _intraday_retention_cutoff(trading_day, calendar_days, decisions, afternoon_days)
    if cutoff is None:
        return decisions, afternoon_days
    return (
        tuple(row for row in decisions if row.trade_date >= cutoff),
        tuple(tag for tag in afternoon_days if tag[2] >= cutoff),
    )


def record_intraday_decision(
    state: AutomaticState,
    decision: IntradayModelDecision,
    trading_day: date,
    calendar_days: tuple[date, ...] = (),
) -> AutomaticState:
    decisions, afternoon_days = _prune_intraday_history(
        (*state.intraday_decisions, decision),
        state.intraday_afternoon_days,
        trading_day,
        calendar_days,
    )
    return replace(state, intraday_decisions=decisions, intraday_afternoon_days=afternoon_days)


def record_intraday_afternoon(
    state: AutomaticState,
    tag: tuple[str, int, date],
    trading_day: date,
    calendar_days: tuple[date, ...] = (),
) -> AutomaticState:
    decisions, afternoon_days = _prune_intraday_history(
        state.intraday_decisions,
        (*state.intraday_afternoon_days, tag),
        trading_day,
        calendar_days,
    )
    return replace(state, intraday_decisions=decisions, intraday_afternoon_days=afternoon_days)


def pause(state: AutomaticState, reason: str) -> AutomaticState:
    return replace(state, auto_paused=True, reasons=tuple(sorted(set((*state.reasons, reason)))), daily=daily_claims.revoke(state.daily))


def restart(state: AutomaticState) -> AutomaticState:
    """Retain claims so a crash cannot replay evaluation or ambiguous submission."""
    evaluations = tuple(replace(row, phase='INTERRUPTED') if row.phase == 'CLAIMED' else row for row in state.evaluations)
    attempts = tuple(
        replace(row, status=OrderStatus.UNKNOWN) if row.status in (OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING) else row for row in state.forced_attempts
    )
    return pause(replace(state, evaluations=evaluations, forced_attempts=attempts, daily=daily_claims.restart(state.daily)), 'program_restarted')


def resume(state: AutomaticState, now: datetime, *, user_confirmed: bool, reconciled: bool, preflight_passed: bool) -> AutomaticState | None:
    """Automatic-only action, after current server-side proofs; manual resume never calls it."""
    if not user_confirmed or not reconciled or not preflight_passed:
        return None
    if any(row.phase in ('CLAIMED', 'INTERRUPTED') or row.order_result is OrderStatus.UNKNOWN for row in state.evaluations):
        return None
    if any(row.status in (OrderStatus.SUBMITTING, OrderStatus.UNKNOWN, OrderStatus.CANCEL_PENDING) for row in state.forced_attempts):
        return None
    return replace(state, auto_paused=False, reasons=(), resumed_at=now)


def _identity(cursor: EvaluationCursor) -> tuple[str, int, str, str]:
    return cursor.strategy_id, cursor.version, cursor.instrument_id, cursor.interval


def claim_cursor(state: AutomaticState, cursor: EvaluationCursor, evaluated_at: datetime, next_evaluation_at: datetime | None = None) -> AutomaticState | None:
    if state.auto_paused or state.resumed_at is None:
        return None
    if not state.resumed_at < cursor.bar_end <= evaluated_at:
        return None
    previous = next((row for row in state.evaluations if _identity(row.cursor) == _identity(cursor)), None)
    if previous is not None and previous.phase != 'COMPLETED':
        return None
    if not should_evaluate(previous.cursor if previous else None, *_identity(cursor), cursor.bar_end):
        return None
    row = EvaluationStatus(cursor, evaluated_at, next_evaluation_at)
    retained = tuple(old for old in state.evaluations if _identity(old.cursor) != _identity(cursor))
    return replace(state, evaluations=(*retained, row))


def entry_expired(state: AutomaticState, cursor: EvaluationCursor) -> bool:
    """The claimed bar was judged only when the next one of the strategy had ended already.

    A preserved run can wait minutes for the facts of the morning. What was a signal then is history now: the evaluation is
    recorded and nothing is bought on it. Exits are not asked here, a late one still closes the position.
    """
    row = next(row for row in state.evaluations if row.cursor == cursor)
    return row.next_evaluation_at is not None and row.next_evaluation_at <= row.evaluated_at


def complete_evaluation(
    state: AutomaticState, cursor: EvaluationCursor, result: OrderStatus | None = None, *, order_id: str = '', code: str = '', observed: bool = False
) -> AutomaticState | None:
    previous = next((row for row in state.evaluations if row.cursor == cursor), None)
    if previous is None:
        return None
    if previous.order_id and previous.order_id != order_id:
        return None
    if previous.phase != 'CLAIMED' and not observed:
        return None
    if observed and result is OrderStatus.UNKNOWN:
        return None
    if previous.order_result is OrderStatus.UNKNOWN and result is None:
        return None
    row = replace(previous, phase='COMPLETED', order_result=result, order_id=order_id, code=code)
    updated = replace(state, evaluations=tuple(row if old.cursor == cursor else old for old in state.evaluations))
    return pause(updated, 'order_result_unknown') if result is OrderStatus.UNKNOWN else updated


def claim_force_attempt(
    state: AutomaticState, lot_id: str, window: ForceExitWindow, now: datetime, *, entry_filled_later: bool = False
) -> AutomaticState | None:
    """Protective exits remain available while paused; retry only a proven terminal miss.

    A FILLED attempt closed all that was held then. Only a caller that has proven a later fill of the entry may ask again.
    """
    previous = next((row for row in state.forced_attempts if row.lot_id == lot_id), None)
    terminal = (OrderStatus.CANCELED, OrderStatus.REJECTED, *((OrderStatus.FILLED,) if entry_filled_later else ()))
    if previous is not None and previous.status not in terminal:
        return None
    if not force_exit_due(window, now, previous.attempted_at if previous else None):
        return None
    row = ForcedAttempt(lot_id, previous.attempt + 1 if previous else 1, now)
    return replace(state, forced_attempts=(*tuple(old for old in state.forced_attempts if old.lot_id != lot_id), row))


def transition_force_attempt(
    state: AutomaticState, lot_id: str, attempt: int, status: OrderStatus, *, order_id: str = '', observed: bool = False
) -> AutomaticState | None:
    previous = next((row for row in state.forced_attempts if row.lot_id == lot_id and row.attempt == attempt), None)
    if previous is None:
        return None
    if previous.order_id and previous.order_id != order_id:
        return None
    if status is OrderStatus.CANCELED and not observed:
        return None
    allowed = {
        OrderStatus.SUBMITTING: (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.UNKNOWN),
        OrderStatus.ACCEPTED: (OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.CANCEL_PENDING, OrderStatus.UNKNOWN),
        OrderStatus.PARTIALLY_FILLED: (OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.CANCEL_PENDING, OrderStatus.UNKNOWN),
        OrderStatus.CANCEL_PENDING: (OrderStatus.CANCELED, OrderStatus.FILLED, OrderStatus.UNKNOWN),
    }
    permitted = status in allowed.get(previous.status, ())
    if previous.status is OrderStatus.SUBMITTING and status is OrderStatus.SUBMITTING and not previous.order_id and bool(order_id):
        permitted = True
    if observed and previous.status is OrderStatus.UNKNOWN:
        permitted = status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED)
    if observed and status is OrderStatus.CANCELED and previous.status in (OrderStatus.SUBMITTING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
        permitted = True
    if observed and status is OrderStatus.REJECTED and previous.status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCEL_PENDING):
        permitted = True
    if observed and previous.status is OrderStatus.CANCEL_PENDING and status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
        permitted = True
    if not permitted:
        return None
    row = replace(previous, status=status, order_id=order_id)
    updated = replace(state, forced_attempts=tuple(row if old.lot_id == lot_id else old for old in state.forced_attempts))
    return pause(updated, 'order_result_unknown') if status is OrderStatus.UNKNOWN else updated


register(OrderStatus, EvaluationCursor, DailyIntent, DailyState, EvaluationStatus, ForcedAttempt, IntradayModelDecision, AutomaticState)
