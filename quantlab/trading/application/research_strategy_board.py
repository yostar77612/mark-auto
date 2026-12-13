"""Builds the research-strategy tab from the stored TMF minutes. Reads only; it never queues downloads or orders.

The models (ES10, ES18) run on the closed day sessions of roughly the last year: the warm-up needs 80 kept sessions,
and the rest gives the model position and its recent trades, so the owner can watch the models on fresh data.
"""

from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
import logging

from quantlab.trading.domain.research_strategies import (
    DEFAULT_CAPITAL,
    DEFAULT_RISK_FRACTION,
    MARGIN_CAP,
    MARGIN_RATE,
    POINT_VALUE,
    STRATEGY_IDS,
    TAIPEI,
    WARMUP_SESSIONS,
    ModelResult,
    build_sessions,
    contracts_for,
    run_model,
    session_closed,
    window_start,
)
from quantlab.trading.domain.validation import DomainError

from .research_strategy_contracts import ResearchStrategyQuery, ResearchStrategyRow, ResearchStrategyView, ResearchTradeView

logger = logging.getLogger(__name__)
WINDOW_SESSIONS = 260
RECENT_TRADES = 12
_DAY_OPEN, _DAY_CLOSE = time(8, 45), time(13, 45)
_CAPITAL_STEP = Decimal('10000')


def _capital_per_contract(risk_per_contract: Decimal, close: Decimal) -> Decimal:
    raw = max(risk_per_contract / DEFAULT_RISK_FRACTION, (MARGIN_RATE * close * POINT_VALUE) / MARGIN_CAP)
    return (raw / _CAPITAL_STEP).to_integral_value(rounding=ROUND_CEILING) * _CAPITAL_STEP


class ResearchStrategyBoard:
    """store needs read(instrument_id, start, end) and last_bar(instrument_id), as KlineStore has them.

    settlement_days returns the TAIFEX final settlement dates known to the app (the bundled official list plus the
    listed TMF contracts); a settlement day ends at 13:30 and flattens the models at 13:25."""

    def __init__(self, store, settlement_days: Callable[[], frozenset[date]], now: Callable[[], datetime], capital: Decimal = DEFAULT_CAPITAL) -> None:
        self.store, self.settlement_days, self.now, self.capital = store, settlement_days, now, capital
        self._cache: tuple[tuple, ResearchStrategyView] | None = None

    def view(self, query: ResearchStrategyQuery) -> ResearchStrategyView:
        if self.store is None:
            return ResearchStrategyView(query.instrument_id, 'OFFLINE', capital=self.capital)
        now = self.now()
        try:
            last = self.store.last_bar(query.instrument_id)
            settle = frozenset(self.settlement_days())
        except Exception as error:  # the K-line store is a disk boundary; the panel must survive any failure of it
            return ResearchStrategyView(query.instrument_id, 'EMPTY', capital=self.capital, code=_reason(error))
        today = now.astimezone(TAIPEI).date()
        closed_today = session_closed(today, today in settle, now)
        try:
            in_progress = (not closed_today) and today.weekday() < 5 and self._has_today_day_bars(query.instrument_id, today)
        except Exception as error:  # same boundary as last_bar above
            return ResearchStrategyView(query.instrument_id, 'EMPTY', capital=self.capital, code=_reason(error))
        key = (query.instrument_id, None if last is None else last.end, today, closed_today, in_progress, settle)
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1]
        try:
            view = self._build(query.instrument_id, now, today, settle, session_in_progress=in_progress)
        except Exception as error:  # same boundary: report reason code instead of failing the read
            logger.error('research strategy board failed (%s)', type(error).__name__)
            return ResearchStrategyView(query.instrument_id, 'EMPTY', capital=self.capital, code=_reason(error))
        self._cache = (key, view)
        return view

    def _has_today_day_bars(self, instrument_id: str, today: date) -> bool:
        start = datetime.combine(today, _DAY_OPEN, TAIPEI).astimezone(timezone.utc)
        end = datetime.combine(today, _DAY_CLOSE, TAIPEI).astimezone(timezone.utc)
        return any(bar.trade_date == today and bar.session.upper() == 'DAY' for bar in self.store.read(instrument_id, start, end))

    def _build(self, instrument_id: str, now: datetime, today: date, settle: frozenset[date], *, session_in_progress: bool = False) -> ResearchStrategyView:
        minutes = []
        day = window_start(today, WINDOW_SESSIONS)
        while day <= today:
            if day.weekday() < 5 and (day < today or session_closed(day, day in settle, now)):
                start = datetime.combine(day, _DAY_OPEN, TAIPEI).astimezone(timezone.utc)
                end = datetime.combine(day, _DAY_CLOSE, TAIPEI).astimezone(timezone.utc)
                minutes.extend(bar for bar in self.store.read(instrument_id, start, end) if bar.trade_date == day)
            day += timedelta(days=1)
        sessions = build_sessions(minutes, settle)
        kept = sessions.sessions
        if not kept:
            return ResearchStrategyView(instrument_id, 'EMPTY', capital=self.capital)
        first, data_date, close = kept[0].trade_date, kept[-1].trade_date, kept[-1].close
        upcoming = sorted(d for d in settle if d > data_date and d >= today)
        stale = (not session_in_progress) and (today - data_date).days > 4
        common = {
            'data_date': data_date,
            'last_close': close,
            'capital': self.capital,
            'first_date': first,
            'sessions': len(kept),
            'next_settlement': upcoming[0] if upcoming else None,
            'session_in_progress': session_in_progress,
            'stale': stale,
        }
        if len(kept) <= WARMUP_SESSIONS:
            return ResearchStrategyView(instrument_id, 'ACCUMULATING', progress_needed=WARMUP_SESSIONS + 1, **common)
        rows = tuple(self._row(run_model(sessions, strategy_id, capital=self.capital), close) for strategy_id in STRATEGY_IDS)
        return ResearchStrategyView(instrument_id, 'READY', rows=rows, **common)

    def _row(self, result: ModelResult, close: Decimal) -> ResearchStrategyRow:
        action, position = result.action, result.position
        trades = tuple(
            ResearchTradeView(t.leg, t.side, t.entry_date, t.entry_fill, t.exit_date, t.exit_fill, t.points, t.reason) for t in result.trades[-RECENT_TRADES:]
        )
        contracts = contracts_for(self.capital, action.risk_per_contract, close) if action.kind == 'ENTER' else 0
        capital_per_contract = _capital_per_contract(action.risk_per_contract, close) if action.kind == 'ENTER' else None
        return ResearchStrategyRow(
            result.strategy_id,
            action.kind,
            action.side,
            action.leg,
            action.reason,
            action.stop_points,
            action.risk_per_contract,
            contracts,
            position.side if position else 0,
            position.leg if position else '',
            position.entry_date if position else None,
            position.entry_fill if position else None,
            position.stop if position else None,
            position.sessions_held if position else 0,
            position.max_hold if position else 0,
            trades,
            len(result.trades),
            sum(1 for t in result.trades if t.net_pnl > 0),
            sum((t.points for t in result.trades), Decimal('0')),
            capital_per_contract,
        )


def _reason(error: Exception) -> str:
    return error.code if isinstance(error, DomainError) and error.code else 'kline_store_unavailable'
