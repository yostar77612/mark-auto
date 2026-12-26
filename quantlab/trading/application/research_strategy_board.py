"""Builds the research-strategy tab from the stored TMF minutes. It never queues orders; showing the tab only reads.

The models (ES10, ES18) run on the closed day sessions of roughly the last year: the warm-up needs 80 kept sessions,
and the rest gives the model position and its recent trades, so the owner can watch the models on fresh data.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
import logging

from quantlab.trading.domain.intraday_models import (
    MTX_FEE_PER_SIDE,
    MTX_POINT_VALUE,
    IntradaySession,
    build_intraday_sessions,
    run_ds18,
)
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
    SessionSet,
    build_sessions,
    contracts_for,
    run_model,
    session_closed,
    window_start,
)
from quantlab.trading.domain.validation import DomainError

from .research_strategy_contracts import (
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

logger = logging.getLogger(__name__)
DEFAULT_INSTRUMENT = 'TAIFEX:TMFR1'
WINDOW_SESSIONS = 260
RECENT_TRADES = 12
_DAY_OPEN, _DAY_CLOSE = time(8, 45), time(13, 45)
_SETTLEMENT_CLOSE = time(13, 30)
_SETTLE_DELAY = timedelta(minutes=10)
_CAPITAL_STEP = Decimal('10000')
_ASK_EVERY = timedelta(minutes=30)  # longer than a failing download is retried, so its retries never overlap
_STRETCHES = 20  # queries asked for at once; the rest of many separate holes has its turn at the next time


def _day_session(day: date, settle: frozenset[date]) -> tuple[datetime, datetime]:
    close = _SETTLEMENT_CLOSE if day in settle else _DAY_CLOSE
    return tuple(datetime.combine(day, at, TAIPEI).astimezone(timezone.utc) for at in (_DAY_OPEN, close))


def _post_settle_delay(today: date, settle: frozenset[date], current: datetime) -> bool:
    close_at = datetime.combine(today, _SETTLEMENT_CLOSE if today in settle else _DAY_CLOSE, TAIPEI).astimezone(timezone.utc)
    return current >= close_at + _SETTLE_DELAY


@dataclass(frozen=True)
class ModelSessionSnapshot:
    sessions: SessionSet
    settlement_days: frozenset[date]
    today: date
    closed_today: bool
    cache_key: tuple
    revision: object = None


def _capital_per_contract(risk_per_contract: Decimal, close: Decimal) -> Decimal:
    raw = max(risk_per_contract / DEFAULT_RISK_FRACTION, (MARGIN_RATE * close * POINT_VALUE) / MARGIN_CAP)
    return (raw / _CAPITAL_STEP).to_integral_value(rounding=ROUND_CEILING) * _CAPITAL_STEP


class ResearchStrategyBoard:
    """store needs read(instrument_id, start, end) and last_bar(instrument_id), as KlineStore has them.

    settlement_days returns the TAIFEX final settlement dates known to the app (the bundled official list plus the
    listed TMF contracts); a settlement day ends at 13:30 and flattens the models at 13:25.

    download asks for stretches of the series that are not stored yet and says whether it could; only an automatic decision
    that lacks a day calls it."""

    def __init__(
        self,
        store,
        settlement_days: Callable[[], frozenset[date]],
        now: Callable[[], datetime],
        capital: Decimal = DEFAULT_CAPITAL,
        *,
        is_trading_day: Callable[[date], bool] | None = None,
        download: Callable[[tuple[tuple[datetime, datetime], ...]], bool] = lambda ranges: False,
    ) -> None:
        self.store, self.settlement_days, self.now, self.capital = store, settlement_days, now, capital
        self.is_trading_day, self.download = is_trading_day, download
        self._asked_at: datetime | None = None
        self._agreed: ModelSessionSnapshot | None = None  # whose thin and empty days are known to be all the store has
        self._cache: tuple[tuple, ResearchStrategyView] | None = None
        self._session_cache: tuple[tuple, ModelSessionSnapshot] | None = None
        self._model_cache: dict[tuple, tuple[ModelResult, ModelSessionSnapshot]] = {}
        self._incomplete_gap: ModelSessionSnapshot | None = None
        self._last_history_gap: ModelSessionSnapshot | None = None

    def _is_trading_day(self, day: date) -> bool:
        if self.is_trading_day is not None:
            return bool(self.is_trading_day(day))
        return day.weekday() < 5

    def _read_day_minutes(self, instrument_id: str, now: datetime, today: date, settle: frozenset[date], start_day: date) -> list:
        minutes = []
        day = start_day
        while day <= today:
            if day.weekday() < 5 and (day < today or session_closed(day, day in settle, now)):
                start = datetime.combine(day, _DAY_OPEN, TAIPEI).astimezone(timezone.utc)
                end = datetime.combine(day, _DAY_CLOSE, TAIPEI).astimezone(timezone.utc)
                minutes.extend(bar for bar in self.store.read(instrument_id, start, end) if bar.trade_date == day)
            day += timedelta(days=1)
        return minutes

    def _read_sessions(self, instrument_id: str, now: datetime, today: date, settle: frozenset[date]) -> SessionSet:
        return build_sessions(self._read_day_minutes(instrument_id, now, today, settle, window_start(today, WINDOW_SESSIONS)), settle)

    def load_sessions(self, instrument_id: str = DEFAULT_INSTRUMENT, *, now: datetime | None = None) -> ModelSessionSnapshot:
        """Load the closed day sessions for ``instrument_id`` using the shared M7 window and cache."""
        if self.store is None:
            raise DomainError('research_model_source_unavailable', 'K-line store unavailable')
        current = now or self.now()
        try:
            revision = self.model_revision(instrument_id, wait=True)
            last = self.store.last_bar(instrument_id)
            settle = frozenset(self.settlement_days())
        except Exception as error:
            raise DomainError(_reason(error), 'research model data unavailable') from error
        today = current.astimezone(TAIPEI).date()
        closed_today = session_closed(today, today in settle, current)
        post_delay = closed_today and _post_settle_delay(today, settle, current)
        key = (instrument_id, None if last is None else last.end, today, closed_today, post_delay, settle, revision)
        if self._session_cache is not None and self._session_cache[0] == key:
            return self._session_cache[1]
        try:
            sessions = self._read_sessions(instrument_id, current, today, settle)
            after = self.model_revision(instrument_id, wait=True)
        except Exception as error:
            raise DomainError(_reason(error), 'research model sessions unavailable') from error
        snapshot = ModelSessionSnapshot(sessions, settle, today, closed_today, key, revision)
        if after == revision:
            self._session_cache = (key, snapshot)
            self._model_cache.clear()
        return snapshot

    def model_revision(self, instrument_id: str = DEFAULT_INSTRUMENT, *, wait: bool):
        """A bounded verification of data changes for one instrument, including edits behind the last bar."""
        read = getattr(self.store, 'model_revision', None)
        if read is None:
            return None
        try:
            return read(instrument_id, wait=wait)
        except TypeError:
            return read(wait=wait)

    def forget_sessions(self) -> None:
        """Minutes that were filled in before the last one do not change its time, so the key of the cache does not show them."""
        self._session_cache = None
        self._incomplete_gap = None

    def note_incomplete_gap(self, snapshot: ModelSessionSnapshot | None) -> None:
        """Remember one consistent ordinary-gap snapshot until its data changes or is invalidated."""
        if snapshot is None:
            self._incomplete_gap = None
            return
        if self._session_cache is not None and self._session_cache[1] is snapshot:
            self._incomplete_gap = snapshot

    def gap_snapshot_cleared(self, snapshot: ModelSessionSnapshot) -> bool:
        """Whether ``snapshot`` was forgotten by a verified disagreement check."""
        return self._incomplete_gap is not snapshot

    def pending_gap_snapshot(self, instrument_id: str = DEFAULT_INSTRUMENT, *, now: datetime | None = None) -> tuple[ModelSessionSnapshot, object] | None:
        """Return a previously observed ordinary-gap snapshot when the same base key advanced revision."""
        prior = self._incomplete_gap
        if prior is None or prior.cache_key[0] != instrument_id:
            return None
        if self.store is None:
            raise DomainError('research_model_source_unavailable', 'K-line store unavailable')
        current = now or self.now()
        try:
            revision = self.model_revision(instrument_id, wait=True)
            last = self.store.last_bar(instrument_id)
            settle = frozenset(self.settlement_days())
        except Exception as error:
            raise DomainError(_reason(error), 'research model data unavailable') from error
        today = current.astimezone(TAIPEI).date()
        closed_today = session_closed(today, today in settle, current)
        post_delay = closed_today and _post_settle_delay(today, settle, current)
        base_key = (instrument_id, None if last is None else last.end, today, closed_today, post_delay, settle)
        if base_key != prior.cache_key[:6]:
            self._incomplete_gap = None
            return None
        if revision is None or revision == prior.revision:
            return None
        return prior, revision

    def history_whole(self, snapshot: ModelSessionSnapshot, today: date) -> bool:
        """Whether ``snapshot`` misses no day session between its first one and ``today``; asks for those that are missing.

        A day is there with every minute of it, or once its whole session was downloaded: the official history has few
        minutes of some days and none of a holiday or a day closed by a typhoon. Only the day sessions are looked at, as
        nights may never have been fetched. ``today`` is asked for like the others; whether it is whole is judged elsewhere."""
        self._last_history_gap = None
        settle, now = snapshot.settlement_days, self.now()
        kept = {session.trade_date: session for session in snapshot.sessions.sessions}
        if not kept:
            return False
        thin, day = [], min(kept)
        last = today if session_closed(today, today in settle, now) and _post_settle_delay(today, settle, now) else today - timedelta(days=1)
        while day <= last:
            if day.weekday() < 5 and (day not in kept or len(kept[day].minutes) != kept[day].expected):
                thin.append(day)
            day += timedelta(days=1)
        if not thin:
            return True
        instrument_id = snapshot.cache_key[0]
        try:
            fetched = self._not_fetched(instrument_id, thin, settle)
            missing = [day for day in fetched if self._is_trading_day(day)]
            if missing:
                self._ask_for(missing, settle, now)
            if any(day < today for day in missing):
                self._last_history_gap = snapshot
                return False
            return self._agrees(snapshot, [day for day in thin if day < today and day not in fetched], kept, now)
        except (DomainError, OSError) as error:  # the store is a disk boundary: what it cannot say is not there
            logger.warning('model history not checked (%s)', type(error).__name__)
            return False

    def _not_fetched(self, instrument_id: str, days: list[date], settle: frozenset[date]) -> list[date]:
        query = getattr(self.store, 'missing_ranges', None)
        if query is None:
            return days
        sessions = {day: _day_session(day, settle) for day in days}
        gaps = query(instrument_id, sessions[days[0]][0], sessions[days[-1]][1])
        return [day for day, (opens, closes) in sessions.items() if any(start < closes and end > opens for start, end in gaps)]

    def _agrees(self, snapshot: ModelSessionSnapshot, days: list[date], kept: dict, now: datetime) -> bool:
        """The sessions were read once; a day downloaded since then does not show in them, so they are read again."""
        if self._agreed is snapshot:
            return True
        settle = snapshot.settlement_days
        for day in days:
            stored = build_sessions(self._read_day_minutes(snapshot.cache_key[0], now, day, settle, day), settle)
            if stored.sessions != ((kept[day],) if day in kept else ()) or bool(stored.skipped) != (day in snapshot.sessions.skipped):
                self.forget_sessions()
                return False
        self._agreed = snapshot
        return True

    def _ask_for(self, days: list[date], settle: frozenset[date], now: datetime) -> None:
        if self._asked_at is not None and timedelta(0) <= now - self._asked_at < _ASK_EVERY:
            return
        stretches: list[list[date]] = []  # the trading day before the first missing one, and the last missing one
        for day in days:
            before = day - timedelta(days=1)
            while before.weekday() >= 5 or not self._is_trading_day(before):
                before -= timedelta(days=1)
            if stretches and stretches[-1][1] == before:
                stretches[-1][1] = day
            else:
                stretches.append([before, day])
        # From the close before on: an answer with nothing in it does not count as fetched, and the night has trades even
        # when the day turns out to have been closed.
        if self.download(tuple((_day_session(before, settle)[1], _day_session(last, frozenset())[1]) for before, last in stretches[:_STRETCHES])):
            self._asked_at = now
            logger.info('model history lacks %d day(s) from %s to %s; asked for again', len(days), days[0], days[-1])

    def evaluate_model(
        self,
        model_id: str,
        capital: Decimal,
        *,
        instrument_id: str = DEFAULT_INSTRUMENT,
        risk_fraction: Decimal = DEFAULT_RISK_FRACTION,
        now: datetime | None = None,
    ) -> tuple[ModelResult, ModelSessionSnapshot]:
        """Run ``model_id`` over the cached closed sessions for ``capital`` and ``risk_fraction``."""
        snapshot = self.load_sessions(instrument_id, now=now)
        cache_key = (snapshot.cache_key, model_id, capital, risk_fraction)
        cached = self._model_cache.get(cache_key)
        if cached is not None and cached[1] is snapshot:  # sessions read again have the same key
            return cached
        result = run_model(snapshot.sessions, model_id, capital=capital, risk_fraction=risk_fraction)
        pair = (result, snapshot)
        self._model_cache[cache_key] = pair
        return pair

    def cached_evaluation(
        self,
        model_id: str,
        capital: Decimal,
        *,
        instrument_id: str = DEFAULT_INSTRUMENT,
        risk_fraction: Decimal = DEFAULT_RISK_FRACTION,
        now: datetime | None = None,
    ) -> tuple[ModelResult, ModelSessionSnapshot] | None:
        """Reuse a result after a read failure only if its source can still prove the revision."""
        if self._session_cache is None:
            return None
        snapshot = self._session_cache[1]
        try:
            revision = self.model_revision(instrument_id, wait=True)
        except Exception:
            return None
        if revision is None or revision != snapshot.revision:
            return None
        current = now or self.now()
        today = current.astimezone(TAIPEI).date()
        closed_today = session_closed(today, today in snapshot.settlement_days, current)
        post_delay = closed_today and _post_settle_delay(today, snapshot.settlement_days, current)
        if snapshot.cache_key[0] != instrument_id or snapshot.today != today or snapshot.closed_today != closed_today or snapshot.cache_key[4] != post_delay:
            return None
        found = self._model_cache.get((snapshot.cache_key, model_id, capital, risk_fraction))
        return found if found is not None and found[1] is snapshot else None

    def view(self, query: ResearchStrategyQuery) -> ResearchStrategyView:
        if self.store is None:
            return ResearchStrategyView(query.instrument_id, 'OFFLINE', capital=self.capital, ds18=Ds18ForwardView(state='OFFLINE'))
        now = self.now()
        try:
            last = self.store.last_bar(query.instrument_id)
            settle = frozenset(self.settlement_days())
        except Exception as error:  # the K-line store is a disk boundary; the panel must survive any failure of it
            code = _reason(error)
            return ResearchStrategyView(query.instrument_id, 'EMPTY', capital=self.capital, code=code, ds18=Ds18ForwardView(state='EMPTY', code=code))
        today = now.astimezone(TAIPEI).date()
        is_trading_today = self._is_trading_day(today)
        closed_today = session_closed(today, today in settle, now)
        post_delay = closed_today and _post_settle_delay(today, settle, now)
        try:
            in_progress = (not closed_today) and is_trading_today and self._has_today_day_bars(query.instrument_id, today)
        except Exception as error:  # same boundary as last_bar above
            code = _reason(error)
            return ResearchStrategyView(query.instrument_id, 'EMPTY', capital=self.capital, code=code, ds18=Ds18ForwardView(state='EMPTY', code=code))
        key = (query.instrument_id, None if last is None else last.end, today, is_trading_today, closed_today, post_delay, in_progress, settle)
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1]
        try:
            view = self._build(
                query.instrument_id,
                now,
                today,
                settle,
                is_trading_today=is_trading_today,
                closed_today=closed_today,
                post_delay=post_delay,
                session_in_progress=in_progress,
            )
        except Exception as error:  # same boundary: report reason code instead of failing the read
            logger.error('research strategy board failed (%s)', type(error).__name__)
            code = _reason(error)
            return ResearchStrategyView(query.instrument_id, 'EMPTY', capital=self.capital, code=code, ds18=Ds18ForwardView(state='EMPTY', code=code))
        self._cache = (key, view)
        return view

    def _has_today_day_bars(self, instrument_id: str, today: date) -> bool:
        start = datetime.combine(today, _DAY_OPEN, TAIPEI).astimezone(timezone.utc)
        end = datetime.combine(today, _DAY_CLOSE, TAIPEI).astimezone(timezone.utc)
        return any(bar.trade_date == today and bar.session.upper() == 'DAY' for bar in self.store.read(instrument_id, start, end))

    def _build_ds18(
        self,
        minutes: list,
        today: date,
        settle: frozenset[date],
        *,
        is_trading_today: bool,
        closed_today: bool,
        post_delay: bool,
        session_in_progress: bool,
    ) -> Ds18ForwardView:
        if today < DS18_FORWARD_START:
            return Ds18ForwardView(state='EMPTY')
        today_status = ''
        if is_trading_today:
            if not closed_today:
                today_status = 'in_progress' if session_in_progress else ''
            elif not post_delay:
                today_status = 'awaiting_close_delay'
        end_day = today if (is_trading_today and closed_today and post_delay) else today - timedelta(days=1)
        raw_sessions: tuple[IntradaySession, ...] = (
            build_intraday_sessions(minutes, settle, start_date=DS18_FORWARD_START, end_date=end_day) if end_day >= DS18_FORWARD_START else ()
        )
        kept: list[IntradaySession] = []
        today_complete = False
        for sess in raw_sessions:
            if sess.trade_date == today:
                if sess.bars and sess.bars[-1].minute_idx == sess.session_minutes - 1:
                    kept.append(sess)
                    today_complete = True
            else:
                kept.append(sess)
        if is_trading_today and closed_today and post_delay and not today_complete:
            today_status = 'incomplete'
        if not kept:
            return Ds18ForwardView(state='EMPTY', today_status=today_status)
        result = run_ds18(
            kept,
            capital=DS18_FORWARD_CAPITAL,
            fixed_quantity=DS18_FORWARD_QTY,
            point_value=MTX_POINT_VALUE,
            fee_per_side=MTX_FEE_PER_SIDE,
        )
        trade_views = tuple(
            Ds18TradeView(
                trade_date=t.entry_date,
                leg=t.leg,
                side=t.side,
                quantity=t.quantity,
                entry_minute=t.entry_minute,
                entry_price=t.entry_fill,
                stop_price=t.stop,
                exit_minute=t.exit_minute,
                exit_price=t.exit_fill,
                reason=t.reason,
                net_pnl=t.net_pnl,
            )
            for t in result.trades
        )
        latest_date = kept[-1].trade_date
        latest_trades = tuple(t for t in trade_views if t.trade_date == latest_date)
        return_pct = (result.net_pnl / DS18_FORWARD_CAPITAL) * Decimal('100')
        max_dd_pct = (result.max_drawdown / DS18_FORWARD_CAPITAL) * Decimal('100')
        worst_trade = min((t.net_pnl for t in result.trades), default=None)
        stale = (today_status not in ('in_progress', 'awaiting_close_delay')) and (today - latest_date).days > 4
        return Ds18ForwardView(
            state='READY',
            latest_date=latest_date,
            latest_trades=latest_trades,
            today_status=today_status,
            forward_start=DS18_FORWARD_START,
            capital=DS18_FORWARD_CAPITAL,
            fixed_quantity=DS18_FORWARD_QTY,
            trading_days=len(kept),
            trade_count=len(result.trades),
            win_count=sum(1 for t in result.trades if t.net_pnl > 0),
            net_pnl=result.net_pnl,
            return_pct=return_pct,
            max_drawdown=result.max_drawdown,
            max_drawdown_pct=max_dd_pct,
            worst_trade=worst_trade,
            last_updated=latest_date,
            trades=trade_views[-RECENT_TRADES:],
            stale=stale,
        )

    def _build(
        self,
        instrument_id: str,
        now: datetime,
        today: date,
        settle: frozenset[date],
        *,
        is_trading_today: bool = True,
        closed_today: bool = True,
        post_delay: bool = True,
        session_in_progress: bool = False,
    ) -> ResearchStrategyView:
        es_start = window_start(today, WINDOW_SESSIONS)
        read_start = min(es_start, DS18_FORWARD_START - timedelta(days=7)) if today >= DS18_FORWARD_START else es_start
        all_minutes = self._read_day_minutes(instrument_id, now, today, settle, read_start)
        es_minutes = all_minutes if read_start == es_start else [bar for bar in all_minutes if bar.trade_date >= es_start]
        sessions = build_sessions(es_minutes, settle)
        try:
            ds18_view = self._build_ds18(
                all_minutes,
                today,
                settle,
                is_trading_today=is_trading_today,
                closed_today=closed_today,
                post_delay=post_delay,
                session_in_progress=session_in_progress,
            )
        except Exception as error:  # isolate DS18 errors so ES10/ES18 views remain unaffected
            logger.error('ds18 forward board failed (%s)', type(error).__name__)
            ds18_view = Ds18ForwardView(state='EMPTY', code=_reason(error))
        kept = sessions.sessions
        if not kept:
            return ResearchStrategyView(instrument_id, 'EMPTY', capital=self.capital, ds18=ds18_view)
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
            'ds18': ds18_view,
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
