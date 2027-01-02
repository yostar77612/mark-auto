"""Which open positions should have been closed and were not (M12-B). It asks the rules the engine itself closes by; it sends nothing.

The engine closes a position for its stop, the expiry of the contract, the longest holding time, the forced exit of the day,
the time limit of an intraday model, and the exit its strategy decides at the close of a bar. While automatic trading is
paused it decides none of the last two kinds, so nobody writes down that an exit is due; here the same rules are asked for them.

An exit that was sent is watched as well: the position is there until it is filled.
"""

from collections.abc import Callable
from datetime import date, datetime, timedelta

from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.automatic import _consecutive_rejected, _exit_history, _history
from quantlab.trading.application.execution import is_program_exit
from quantlab.trading.application.codec import loads
from quantlab.trading.application.daily_signal_data import uses_official_daily
from quantlab.trading.application.daily_signal_projection import prepare_daily_projection
from quantlab.trading.application.research import ResearchResult, exit_signal
from quantlab.trading.application.research_model_execution import _today_session_complete, is_research_model_record, model_exit_reason
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.application.state import ACTIVE
from quantlab.trading.domain.auto_cycle import (
    EXIT_REJECT_THRESHOLD,
    RETRY_INTERVAL,
    complete_buckets,
    exit_retry_interval,
    force_exit_window,
    held_bars_over,
    position_overdue,
    standing_exit,
)
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import Environment, Market, OrderStatus
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.strategy import is_intraday_research_model
from .official_daily_source import OfficialDailyStockSource

UNSENT, IN_DOUBT, OVERDUE = 'EXIT_UNSENT', 'EXIT_UNKNOWN', 'EXIT_OVERDUE'
REJECTED = 'EXIT_REJECTED'
UNFILLED, PARTLY, LEFT_OPEN = 'EXIT_UNFILLED', 'EXIT_PARTLY_FILLED', 'EXIT_LEFT_OPEN'
SENDING = 'SENDING'
_ASK_AGAIN = timedelta(minutes=5)  # for a decision whose history is not there yet
CLOSING_AUCTION = timedelta(minutes=5)  # of the stocks: nothing trades from 13:25 to the single match at 13:30


def trading_until(spec, session) -> datetime:
    """When an order can no longer be filled at once."""
    return session.closes_at - CLOSING_AUCTION if spec.market is Market.STOCK else session.closes_at


def remaining(state, lot) -> str:
    """'2/4': what is left of a position some of which its exits have closed; '' when they closed nothing."""
    closed = sum(order.filled for order in state.orders if order.plan.exit_lot_id == lot.lot_id)
    return f'{lot.quantity}/{lot.quantity + closed}' if closed else ''


class ExitWatch:
    def __init__(self, store: KlineStore, settlement_days: Callable[[], frozenset[date]]) -> None:
        self.store, self.settlement_days = store, settlement_days
        self._owed: dict[str, datetime] = {}  # lot -> the close of the minute bar at which its strategy wanted out
        self._bars: dict[str, datetime] = {}  # lot -> the last bar asked about
        self._daily: dict[tuple[str, date], bool] = {}  # (lot, trading day) -> whether it was to be closed that day
        self._asked: dict[tuple[str, date], datetime] = {}

    def of(self, engine, state, lot, observations=()) -> str:
        """One of the codes above, or '' when nothing is wrong with this position."""
        now = engine.clock.now()
        attempt = next((row for row in state.automatic.forced_attempts if row.lot_id == lot.lot_id), None)
        intent = next((row for row in reversed(state.automatic.daily.intents) if row.action == 'EXIT' and row.lot_id == lot.lot_id), None)
        orders = [order for order in state.orders if order.plan.exit_lot_id == lot.lot_id and is_program_exit(state, order)]
        states = {order.status for order in orders} | ({attempt.status} if attempt is not None else set())
        if OrderStatus.UNKNOWN in states or intent is not None and intent.phase == 'UNKNOWN':
            return IN_DOUBT
        for order in state.orders:
            if order.plan.exit_lot_id != lot.lot_id:
                continue
            history = _exit_history(engine)
            if order.order_id in history.unknown and (not order.broker_ref or history.numbered.get(order.order_id) != order.broker_ref):
                return IN_DOUBT
        if OrderStatus.SUBMITTING in states or intent is not None and intent.phase == 'CLAIMED':
            return SENDING
        record = next((row for row in state.strategies if (row.strategy_id, row.version) == (lot.strategy_id, lot.strategy_version)), None)
        typed = record is not None and record.parameters is not None and state.environment is Environment.BROKER_SIMULATION
        spec = engine.catalog.resolve(lot.instrument_id)
        calendar = calendar_for_instrument(engine.calendar, spec)
        window = force_exit_window(lot.policy.kind, spec.market, calendar.day_session(lot.holding_origin)) if typed else None
        working = any(order.plan.reduce_only and order.plan.exit_lot_id == lot.lot_id and order.status in ACTIVE for order in state.orders)
        # A contradictory fill can prevent adoption of the very refresh that reports it.
        rejected = {order.order_id: order.filled for order in orders if order.status is OrderStatus.REJECTED}
        if any(
            row.local_order_id in rejected and row.cumulative_quantity > rejected[row.local_order_id]
            for observation in observations
            if observation.account_ref == lot.account_ref
            for row in observation.orders
        ):
            return IN_DOUBT
        if working and window is not None and position_overdue(window, now, lot.quantity):
            return OVERDUE
        if state.environment is Environment.BROKER_SIMULATION:  # the local simulation fills when its owner advances it
            sent = self._sent(state, lot, orders, spec, calendar, window, now)
            if sent:
                return sent
        if working:
            return ''
        today = now.astimezone(TAIPEI).date()
        if state.environment is Environment.BROKER_SIMULATION:
            today_program = [order for order in orders if order.plan.decision_at.astimezone(TAIPEI).date() == today]
            streak = _consecutive_rejected(today_program)
            if streak >= EXIT_REJECT_THRESHOLD:
                return REJECTED
            if today_program and today_program[-1].status in (OrderStatus.CANCELED, OrderStatus.REJECTED):
                cancels = getattr(getattr(engine, 'exit_history', None), 'cancels', {})
                extra_cancels = sum(
                    max(0, cancel[0] - (1 if row.status is OrderStatus.CANCELED else 0)) for row in today_program if (cancel := cancels.get(row.order_id))
                )
                interval = exit_retry_interval(len(today_program) - 1 + extra_cancels, streak, forced=window is not None and now >= window.due_at)
                if timedelta(0) <= now - today_program[-1].plan.decision_at < interval:
                    return ''
        due = (
            window is not None
            and now >= window.due_at
            or intent is not None
            and (intent.phase in ('EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER') or intent.phase == 'READY' and now >= intent.not_before)
            or bool(orders)
            and orders[-1].status is OrderStatus.REJECTED
            and orders[-1].plan.decision_at.astimezone(TAIPEI).date() == today
            or self._standing(engine, state, lot, spec, now)
            or typed
            and self._decided(engine, state, lot, record, calendar, now)
        )
        return UNSENT if due else ''

    @staticmethod
    def _sent(state, lot, orders, spec, calendar, window, now: datetime) -> str:
        """What became of the exit that was sent last: not filled in the time after which the engine itself would send another
        one, or still not when its session closed."""
        if not orders or orders[-1].status in (OrderStatus.REJECTED, OrderStatus.FILLED):
            return ''
        last = orders[-1].plan.decision_at
        days = [row for row in calendar.sessions if row.kind == 'DAY']
        session = next((row for row in days if row.trade_date == last.astimezone(TAIPEI).date()), None)
        if session is None:
            return ''
        if now >= session.closes_at:
            if any(row.trade_date > session.trade_date and row.opens_at <= now for row in days):
                return ''  # the next session decides anew
            return OVERDUE if window is not None else LEFT_OPEN
        if orders[-1].status not in ACTIVE:
            return ''
        # A forced exit cancelled and sent again at a new price is one exit, waiting since the first attempt of that exit.
        first = min((row.plan.decision_at for row in orders if window is not None and row.plan.decision_at >= window.due_at), default=last)
        waited = min(now, trading_until(spec, session)) - max(min(first, last), session.opens_at)
        if waited <= RETRY_INTERVAL:
            return ''
        return PARTLY if remaining(state, lot) else UNFILLED

    @staticmethod
    def _standing(engine, state, lot, spec, now: datetime) -> bool:
        entry = next((order for order in state.orders if order.order_id == lot.lot_id), None)
        if entry is None:
            return False
        stop = dict(state.protection_stops).get(lot.lot_id, entry.plan.stop_price)
        age = engine.calendar.age(lot.holding_origin, state.trading_day)
        return any(standing_exit(lot, spec, stop, engine.quotes.get(lot.instrument_id), state.trading_day, age, now))

    def _decided(self, engine, state, lot, record, calendar, now: datetime) -> bool:
        """The strategy wants out: at the close of one of today's bars, or since the close of the day before."""
        interval = record.parameters.bar_interval
        session = calendar.day_session(state.trading_day)
        minutes = getattr(engine, 'automatic_minute_bars', {}).get(lot.instrument_id, ())
        if interval == '1d':
            return self._decided_before(engine, state, lot, record, calendar, session, minutes, now)
        bars = complete_buckets(minutes, interval, session, now)
        if is_intraday_research_model(record.parameters):
            return self._time_limit(state, lot, bars, session, now)
        if not state.automatic.auto_paused:
            self._owed.pop(lot.lot_id, None)  # the engine decides on every bar itself
            return False
        if bars and self._bars.get(lot.lot_id) != bars[-1].end:
            self._bars[lot.lot_id] = end = bars[-1].end
            history = tuple(bar for bar in _history(engine, lot.instrument_id, interval, bars)[lot.instrument_id] if bar.available_at <= end)
            if engine.calendar.age(lot.holding_origin, state.trading_day) >= lot.policy.min_days and exit_signal(record, history, end):
                self._owed.setdefault(lot.lot_id, end)
        return lot.lot_id in self._owed

    @staticmethod
    def _time_limit(state, lot, bars, session, now: datetime) -> bool:
        entry = next((order for order in state.orders if order.order_id == lot.lot_id), None)
        decision = next((row for row in reversed(state.automatic.intraday_decisions) if entry is not None and row.key == entry.key), None)
        if decision is None or decision.max_hold_bars is None:
            return False
        # Without a single bar of the day the clock is all there is, as for an engine that was started late.
        end = bars[-1].end if bars else min(now.replace(second=0, microsecond=0), session.closes_at)
        from_open = bool(bars) and bars[0].start == session.opens_at
        return held_bars_over(decision.max_hold_bars, decision.bar_end, (bar.end for bar in bars), end, from_open=from_open)

    def _decided_before(self, engine, state, lot, record, calendar, session, minutes, now: datetime) -> bool:
        """A daily strategy decides after a close for the next day. What the engine decided is an intent and was looked at already;
        a decision it did not make, because it was paused or not running, is asked here once."""
        self._after_close(engine, state, lot, record, calendar, session, minutes, now)
        key = lot.lot_id, state.trading_day
        if key in self._daily:
            return self._daily[key]
        previous = next((row for row in reversed(calendar.sessions) if row.kind == 'DAY' and row.trade_date < state.trading_day), None)
        if (
            previous is None
            or lot.holding_origin > previous.trade_date
            or any(
                row.phase == 'COMPLETED'
                and row.cursor.interval == '1d'
                and (row.cursor.strategy_id, row.cursor.version) == (record.strategy_id, record.version)
                and row.cursor.bar_end.astimezone(TAIPEI).date() == previous.trade_date
                for row in state.automatic.evaluations
            )
        ):
            self._daily[key] = False
            return False
        if key in self._asked and timedelta(0) <= now - self._asked[key] < _ASK_AGAIN:
            return False
        self._asked[key] = now
        answer = None
        if is_research_model_record(record):
            answer = self._model_wants_out(engine, lot, record, previous.trade_date, session.opens_at)
        elif uses_official_daily(record):
            answer = self._official_exit(engine, lot, record, calendar, previous)
        if answer is None:
            return False  # its history is not complete yet; asked again
        self._daily[key] = answer
        return answer

    def _model_wants_out(self, engine, lot, record, decided_on: date, opens_at: datetime) -> bool | None:
        # A board of its own: the one of the engine keeps a cache for the trading loop.
        board = ResearchStrategyBoard(self.store, self.settlement_days, engine.clock.now)
        result, snapshot = board.evaluate_model(record.parameters.research_model, record.form.allocation, risk_fraction=record.form.risk_fraction, now=opens_at)
        if result.last_date != decided_on or not _today_session_complete(board, snapshot, decided_on):
            return None
        return model_exit_reason(result, lot) is not None

    def _official_exit(self, engine, lot, record, calendar, previous) -> bool | None:
        research = loads(record.research_blob) if record.research_blob else None
        if not isinstance(research, ResearchResult) or research.daily_basis is None:
            return None
        basis = research.daily_basis
        history = OfficialDailyStockSource(self.store, engine.clock).history(lot.instrument_id, calendar, through=previous.trade_date, start=basis.start)
        signals = prepare_daily_projection(history, calendar, basis, previous.trade_date).signals
        return exit_signal(record, tuple(bar for bar in signals if bar.available_at <= previous.closes_at), previous.closes_at)

    def _after_close(self, engine, state, lot, record, calendar, session, minutes, now: datetime) -> None:
        """A daily strategy on the live minutes of a contract: they are gone the next day, so it is asked after the close."""
        if is_research_model_record(record) or uses_official_daily(record) or not state.automatic.auto_paused or now < session.closes_at:
            return
        bars = complete_buckets(minutes, '1d', session, now)
        following = next((row for row in calendar.sessions if row.kind == 'DAY' and row.trade_date > state.trading_day), None)
        if bars and following is not None and (lot.lot_id, following.trade_date) not in self._daily:
            history = _history(engine, lot.instrument_id, '1d', bars)[lot.instrument_id]
            self._daily[lot.lot_id, following.trade_date] = exit_signal(record, history, bars[-1].end)
