"""Research-model strategy (ES10/ES18) research evidence, close decisions and isolated risk."""

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import partial
from hashlib import sha256
from typing import TYPE_CHECKING

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.auto_cycle import EvaluationCursor, complete_buckets, evaluation_key, force_exit_window, held_bars_over
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT
from quantlab.trading.domain.intraday_models import (
    DEFAULT_RISK_FRACTION as DS18_RISK_FRACTION,
    MTX_POINT_VALUE,
    NO_NEW_ENTRY_MINS_TO_CLOSE,
    IntradayBar,
    IntradaySession,
    ds18_contracts_for,
    ds18_signal,
    ds18_stop_price,
    run_ds18,
)
from quantlab.trading.domain.models import Environment, HoldingKind, InstrumentSpec, OrderStatus, Side
from quantlab.trading.domain.research_strategies import (
    NORMAL_MINUTES,
    POINT_VALUE,
    SESSION_OPEN,
    SETTLEMENT_MINUTES,
    SLIPPAGE_POINTS,
    TAIPEI,
    WARMUP_SESSIONS,
    contracts_for,
    fee_tax,
    session_closed,
)
from quantlab.trading.domain.risk import RiskPolicy
from quantlab.trading.domain.strategy import (
    MXF_CONSERVATIVE_MARGIN,
    TMF_CONSERVATIVE_MARGIN,
    effective_strategy_spec,
    is_intraday_research_model,
    is_mxf,
    is_research_model_parameters,
    is_tmf,
    research_model_spec,
    resolve_near,
    resolve_tmf_near,
)
from quantlab.trading.domain.validation import DomainError

from . import automatic_state as claims, daily_state as pending
from .manual_book import CAPACITY_SOURCE, ManualRiskCapacity
from .research import ResearchResult, ResearchTrade, research_fingerprint
from .state import ACTIVE, StrategyRecord

if TYPE_CHECKING:
    from .daily_state import DailyIntent
    from .engine import TradingEngine

ZERO = Decimal('0')
MIN_RESEARCH_SESSIONS = 120
RESEARCH_MODEL_PRODUCER = 'markauto-research-model-1'
RESEARCH_MODEL_EVIDENCE = 'RESEARCH_MODEL_TRAINING'
RESEARCH_MODEL_GROUP_FRACTION = Decimal('0.04')
CANONICAL_TMF_ID = 'TMF:200001'
CANONICAL_TMF_MONTH = '200001'
CANONICAL_MXF_ID = 'MXF:200001'
CANONICAL_MXF_MONTH = '200001'
CANONICAL_TMF_EXPIRY = date(2000, 1, 1)
CANONICAL_TMF_EFFECTIVE_AT = datetime(2000, 1, 1, tzinfo=timezone.utc)
DECISION_SETTLE_DELAY = timedelta(minutes=10)
# 'journal_failed': the entry itself used up the space kept for exits. A failed write raises before it is looked up here.
NON_PAUSING_INTRADAY_CODES = (
    'research_model_size_zero',
    'research_model_session_incomplete',
    'research_model_margin_insufficient',
    'journal_failed',
    'fee_schedule_invalid',
)


def _session_close_at(day: date, settlement: bool) -> datetime:
    return datetime.combine(day, time(13, 30) if settlement else time(13, 45), tzinfo=TAIPEI).astimezone(timezone.utc)


def _today_session_state(source, snapshot, today: date) -> tuple[bool, bool]:
    sessions = snapshot.sessions.sessions
    if len(sessions) <= WARMUP_SESSIONS:
        return False, False
    today_session = next((row for row in reversed(sessions) if row.trade_date == today), None)
    if today_session is None or not today_session.minutes or today_session.minutes[-1].index != today_session.expected - 1:
        return False, False
    if len(today_session.minutes) == today_session.expected:
        return True, False
    # A minute is missing. The official history has no bar for one without trades; a day that was joined late looks the same.
    return _official_history_state(source, snapshot.cache_key[0], today_session)


def _today_session_complete(source, snapshot, today: date) -> bool:
    return _today_session_state(source, snapshot, today)[0]


def _official_history_state(source, instrument_id: str, session) -> tuple[bool, bool]:
    """Return ``(agrees, uncovered_gap)`` for a retained partial session against official coverage."""
    query = getattr(getattr(source, 'store', None), 'missing_ranges', None)
    if query is None:
        return False, False
    opens = datetime.combine(session.trade_date, SESSION_OPEN, tzinfo=TAIPEI).astimezone(timezone.utc)
    closes = _session_close_at(session.trade_date, session.settlement)
    try:
        if query(instrument_id, opens, closes):
            return False, True
        stored = sum(bar.session.upper() == 'DAY' and bar.trade_date == session.trade_date for bar in source.store.read(instrument_id, opens, closes))
    except (DomainError, OSError):  # a store that cannot answer vouches for nothing
        return False, False
    if stored != len(session.minutes):
        source.forget_sessions()  # downloaded since they were read; the next round decides on the whole day
        return False, False
    return True, False


def _official_history_agrees(source, instrument_id: str, session) -> bool:
    """The whole session was downloaded, and the store holds no other minutes of it than the ones decided on."""
    return _official_history_state(source, instrument_id, session)[0]


def is_research_model_record(record: StrategyRecord | None) -> bool:
    return record is not None and is_research_model_parameters(record.parameters)


def research_model_product_root(record: StrategyRecord | None) -> str:
    if record is not None and is_research_model_parameters(record.parameters):
        return research_model_spec(record.parameters.research_model).product_root
    return 'TMF'


def resolve_research_model_spec(engine: 'TradingEngine', record: StrategyRecord | None = None, *, allow_settlement_day: bool = False) -> InstrumentSpec:
    """Resolve the live near-month contract for a research model without relying on stored form.instrument_id."""
    root = research_model_product_root(record)
    try:
        if root == 'TMF':
            return resolve_tmf_near(engine.catalog.instruments, engine.calendar, engine.state.trading_day)
        return resolve_near(engine.catalog.instruments, engine.calendar, engine.state.trading_day, root)
    except DomainError as error:
        if not allow_settlement_day or error.code != 'strategy_settlement_day':
            raise
        day = engine.state.trading_day
        matcher = is_mxf if root == 'MXF' else is_tmf
        contracts = sorted((spec for spec in engine.catalog.instruments if matcher(spec) and spec.expiry >= day), key=lambda spec: spec.expiry)
        if not contracts:
            raise DomainError('instrument_unresolved', f'{root} near-month contract unavailable') from None
        return contracts[0]


def canonical_research_model_spec(spec: InstrumentSpec) -> InstrumentSpec:
    """Normalize month- and login-varying futures fields so research fingerprints survive rolls and restarts."""
    if is_tmf(spec):
        return replace(
            spec,
            instrument_id=CANONICAL_TMF_ID,
            effective_at=CANONICAL_TMF_EFFECTIVE_AT,
            expiry=CANONICAL_TMF_EXPIRY,
            delivery_month=CANONICAL_TMF_MONTH,
            margin=TMF_CONSERVATIVE_MARGIN,
        )
    if is_mxf(spec):
        return replace(
            spec,
            instrument_id=CANONICAL_MXF_ID,
            effective_at=CANONICAL_TMF_EFFECTIVE_AT,
            expiry=CANONICAL_TMF_EXPIRY,
            delivery_month=CANONICAL_MXF_MONTH,
            margin=MXF_CONSERVATIVE_MARGIN,
        )
    raise DomainError('strategy_instrument_restricted', 'research models require supported index futures')


def research_model_evidence_materials(engine: 'TradingEngine', record: StrategyRecord | None = None):
    """Return canonical futures spec and projected calendar for stable research_fingerprint verification."""
    spec = canonical_research_model_spec(resolve_research_model_spec(engine, record, allow_settlement_day=True))
    return spec, calendar_for_instrument(engine.calendar, spec)


def research_model_fingerprint_extra(record: StrategyRecord, mxf_fee_per_contract: Decimal | None) -> tuple[object, ...]:
    """Bind MXF fee setting into DS18-MXF research evidence only, keeping TMF/stock fingerprints untouched."""
    if not is_research_model_record(record):
        return ()
    if research_model_spec(record.parameters.research_model).product_root != 'MXF':
        return ()
    fee = DEFAULT_MXF_FEE_PER_CONTRACT if mxf_fee_per_contract is None else mxf_fee_per_contract
    return (('mxf_fee_per_contract', fee),)


def research_model_keys(engine: 'TradingEngine') -> frozenset[tuple[str, int]]:
    return frozenset((row.strategy_id, row.version) for row in engine.state.strategies if is_research_model_record(row))


def assert_research_model_environment(environment: Environment) -> None:
    if environment is Environment.LIVE:
        raise DomainError('production_orders_disabled')
    if environment is not Environment.BROKER_SIMULATION:
        raise DomainError('research_model_simulation_only', 'research models are restricted to broker simulation')


@decimal_operation
def research_model_risk_policy(record: StrategyRecord) -> RiskPolicy:
    model_spec = research_model_spec(record.parameters.research_model)
    multiplier = model_spec.risk_budget_multiplier
    return RiskPolicy(
        total_budget=record.form.allocation * multiplier,
        trade_fraction=model_spec.risk_fraction,
        daily_fraction=model_spec.daily_loss_fraction / multiplier,
        group_fraction=RESEARCH_MODEL_GROUP_FRACTION,
    )


def _dataset_digest(model_id: str, snapshot) -> str:
    hasher = sha256()
    hasher.update(f'model:{model_id}\n'.encode('utf-8'))
    for session in snapshot.sessions.sessions:
        hasher.update(f'S:{session.trade_date.isoformat()}:{int(session.settlement)}\n'.encode('utf-8'))
        for minute in session.minutes:
            hasher.update(f'{minute.index},{minute.open},{minute.high},{minute.low},{minute.close},{minute.volume}\n'.encode('utf-8'))
    for day in sorted(snapshot.settlement_days):
        hasher.update(f'E:{day.isoformat()}\n'.encode('utf-8'))
    return hasher.hexdigest()


@decimal_operation
def research_model_evidence(
    record: StrategyRecord,
    spec: InstrumentSpec,
    calendar,
    fees,
    profile,
    source,
    now: datetime,
    *,
    mxf_fee_per_contract: Decimal | None = None,
) -> ResearchResult:
    """Replay the frozen research model (ES10/ES18/DS18/DS18_MXF) outside engine.lock to produce typed training evidence."""
    assert_research_model_environment(record.form.environment)
    if source is None:
        raise DomainError('research_model_source_unavailable', 'research model data source required')
    model_id = record.parameters.research_model
    is_mxf_model = model_id == 'DS18_MXF'
    if model_id in ('DS18', 'DS18_MXF'):
        snapshot = source.load_sessions(now=now)
        kept = snapshot.sessions.sessions
        if len(kept) < MIN_RESEARCH_SESSIONS:
            raise DomainError('research_model_data_insufficient', 'at least 120 kept day sessions required')
        intraday_sessions = tuple(
            IntradaySession(
                trade_date=session.trade_date,
                settlement=session.settlement,
                session_minutes=session.expected,
                bars=tuple(IntradayBar(m.index, m.open, m.high, m.low, m.close) for m in session.minutes),
            )
            for session in kept
        )
        if is_mxf_model:
            fee = DEFAULT_MXF_FEE_PER_CONTRACT if mxf_fee_per_contract is None else mxf_fee_per_contract
            model_result = run_ds18(
                intraday_sessions,
                capital=record.form.allocation,
                fixed_quantity=1,
                point_value=MTX_POINT_VALUE,
                fee_per_side=fee,
            )
        else:
            model_result = run_ds18(intraday_sessions, capital=record.form.allocation)
    else:
        model_result, snapshot = source.evaluate_model(model_id, record.form.allocation, risk_fraction=record.form.risk_fraction, now=now)
        kept = snapshot.sessions.sessions
        if len(kept) < MIN_RESEARCH_SESSIONS:
            raise DomainError('research_model_data_insufficient', 'at least 120 kept day sessions required')
    day_index = {session.trade_date: idx for idx, session in enumerate(kept)}
    trades: list[ResearchTrade] = []
    equity = peak = drawdown = ZERO
    for trade in model_result.trades:
        if is_mxf_model:
            gross = (trade.exit_fill - trade.entry_fill) * MTX_POINT_VALUE * trade.quantity * trade.side
            costs = gross - trade.net_pnl
        else:
            gross = (trade.exit_fill - trade.entry_fill) * POINT_VALUE * trade.quantity * trade.side
            costs = fee_tax(trade.entry_fill, trade.quantity) + fee_tax(trade.exit_fill, trade.quantity)
        trades.append(ResearchTrade(day_index[trade.entry_date], day_index[trade.exit_date], trade.quantity, trade.entry_fill, trade.exit_fill, gross, costs))
        equity += gross - costs
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    dataset_id = _dataset_digest(model_id, snapshot)
    extra = research_model_fingerprint_extra(record, mxf_fee_per_contract)
    fingerprint = research_fingerprint(record, spec, calendar, fees, dataset_id, profile, extra_material=extra)
    return ResearchResult(
        record.strategy_id,
        record.version,
        dataset_id,
        RESEARCH_MODEL_PRODUCER,
        'TRAINING',
        equity,
        sum((item.costs for item in trades), ZERO),
        drawdown,
        tuple(trades),
        len(kept),
        fingerprint,
        profile.profile_id if profile else '',
        profile.source_digest if profile else '',
        data_period=f'{kept[0].trade_date.isoformat()} ~ {kept[-1].trade_date.isoformat()}',
    )


def _owned_lots(engine: 'TradingEngine', record: StrategyRecord):
    return tuple(
        sorted(
            (
                lot
                for lot in engine.state.positions
                if lot.quantity and lot.origin == 'MANAGED' and (lot.strategy_id, lot.strategy_version) == (record.strategy_id, record.version)
            ),
            key=lambda row: row.lot_id,
        )
    )


def _candidates(engine: 'TradingEngine'):
    rows = []
    for record in engine.state.strategies:
        if not is_research_model_record(record) or is_intraday_research_model(record.parameters):
            continue
        owned = _owned_lots(engine, record)
        if record.state == 'ACTIVE' or owned:
            rows.append((record, owned))
    return tuple(rows)


ModelKey = tuple[str, Decimal, Decimal]  # model, capital, risk fraction


def _stage(settlement_days: frozenset[date], now: datetime) -> tuple[date, bool, bool]:
    """What an evaluation depends on the time for: the day, whether its session is over and whether its last minutes had time to come."""
    day = now.astimezone(TAIPEI).date()
    settlement = day in settlement_days
    return day, session_closed(day, settlement, now), now >= _session_close_at(day, settlement) + DECISION_SETTLE_DELAY


@dataclass(frozen=True)
class ModelEvaluations:
    """What the models say and whether every day of it is there, all of it about the same sessions."""

    today: date
    now: datetime
    rows: dict[ModelKey, tuple[object, object, bool]]
    revisions: dict[str, object]

    def usable(self, keys, today: date, now: datetime, source) -> bool:
        try:
            for instrument_id, expected in self.revisions.items():
                if _model_revision(source, instrument_id, wait=False) != expected:
                    return False
        except DomainError:
            return False
        return (
            today == self.today
            and all(key in self.rows for key in keys)
            and all(_stage(snapshot.settlement_days, now) == _stage(snapshot.settlement_days, self.now) for _, snapshot, _ in self.rows.values())
        )


def _model_revision(source, instrument_id: str | None = None, *, wait: bool):
    read = getattr(source, 'model_revision', None)
    if read is None:
        return None
    if instrument_id is None:
        return read(wait=wait)
    try:
        return read(instrument_id, wait=wait)
    except TypeError:
        return read(wait=wait)


def evaluate_models(source, keys, today: date, now: datetime, *, again: bool = False) -> ModelEvaluations | None:
    """Reads the store and runs the models, so never under a lock; None while new minutes come in between every time.

    A result is bound to the revision of each instrument it read, including the completeness checks."""

    def evaluated(key: ModelKey):
        known = source.cached_evaluation(key[0], key[1], risk_fraction=key[2], now=now) if again else None
        return source.evaluate_model(key[0], key[1], risk_fraction=key[2], now=now) if known is None else known

    for _ in range(3):
        if not again:
            pending_gap = getattr(source, 'pending_gap_snapshot', None)
            check = pending_gap(now=now) if pending_gap is not None else None
            if check is not None:
                prior, rev_before = check
                instrument_id = prior.cache_key[0]
                prior_whole = source.history_whole(prior, today) and _today_session_complete(source, prior, today)
                rev_after = _model_revision(source, instrument_id, wait=True)
                if rev_after != rev_before:
                    continue
                if not prior_whole and getattr(source, 'gap_snapshot_cleared', lambda _snap: False)(prior):
                    rows = {key: (None, prior, False) for key in keys}
                    return ModelEvaluations(today, now, rows, {instrument_id: rev_after})
                if prior_whole:
                    source.forget_sessions()
        found = {key: evaluated(key) for key in keys}
        first = next(iter(found.values()))[1]
        if not all(snapshot is first or snapshot.sessions == first.sessions for _, snapshot in found.values()):
            continue
        rows = {}
        ordinary_gap = None
        for key, (result, snapshot) in found.items():
            history_ok = source.history_whole(snapshot, today)
            history_gap = (not history_ok) and getattr(source, '_last_history_gap', None) is snapshot
            today_ok, today_gap = _today_session_state(source, snapshot, today) if history_ok else (False, False)
            rows[key] = (result, snapshot, history_ok and today_ok)
            if (history_gap or today_gap) and ordinary_gap is None:
                ordinary_gap = snapshot
        instruments = tuple(dict.fromkeys(snapshot.cache_key[0] for _, snapshot, _ in rows.values()))
        revisions = {instrument_id: _model_revision(source, instrument_id, wait=True) for instrument_id in instruments}
        if all(getattr(snapshot, 'revision', None) == revisions[snapshot.cache_key[0]] for _, snapshot, _ in rows.values()):
            note_gap = getattr(source, 'note_incomplete_gap', None)
            if not again and note_gap is not None:
                note_gap(None if all(whole for _, _, whole in rows.values()) else ordinary_gap)
            return ModelEvaluations(today, now, rows, revisions)
    return None


def model_key(record: StrategyRecord) -> ModelKey:
    return record.parameters.research_model, record.form.allocation, record.form.risk_fraction


def _set_signal(engine: 'TradingEngine', record: StrategyRecord, signal: str) -> None:
    if record.recent_signal != signal:
        engine.update_strategy(replace(record, recent_signal=signal), 'strategy_signal_evaluated')


def model_exit_reason(model_result, lot) -> str | None:
    """Why a daily research model no longer holds this position after its last closed session; None while it does."""
    act, pos = model_result.action, model_result.position
    if pos is None or (pos.side > 0) != (lot.direction is Side.BUY):
        return 'model_flat'
    return act.reason if act.kind == 'EXIT' else None


def _plan_record_actions(
    engine: 'TradingEngine',
    record: StrategyRecord,
    owned,
    model_result,
    settle: frozenset[date],
    cursor_instrument: str,
    today: date,
    close_at: datetime,
    origin,
    target,
    now,
):
    act = model_result.action
    if owned:
        exits = []
        for lot in owned:
            reason = model_exit_reason(model_result, lot)
            if reason is None:
                continue
            lot_calendar = calendar_for_instrument(engine.calendar, engine.catalog.resolve(lot.instrument_id))
            lot_origin = lot_calendar.day_session(today)
            lot_next = next((row for row in lot_calendar.sessions if row.kind == 'DAY' and row.trade_date > lot_origin.trade_date), None)
            if lot_next is None or not close_at <= now < lot_next.opens_at:
                return [], ''
            bar_end = close_at if close_at < lot_origin.closes_at else lot_origin.closes_at
            cursor = EvaluationCursor(record.strategy_id, record.version, lot.instrument_id, '1d', bar_end)
            intent = pending.create_intent(
                cursor,
                record.form.account_ref,
                'EXIT',
                lot.instrument_id,
                lot.lot_id,
                record.evidence_hash,
                lot_calendar,
                now,
                allow_settlement_close=close_at < lot_origin.closes_at,
            )
            exits.append((cursor, replace(intent, model_reason=reason)))
        if exits:
            return exits, f'EXIT:{exits[0][1].model_reason}'
        cursor = EvaluationCursor(record.strategy_id, record.version, owned[0].instrument_id, '1d', close_at)
        return [(cursor, None)], 'HOLD'

    has_pending = any(o.plan.strategy_id == record.strategy_id and not o.plan.reduce_only and o.status in ACTIVE for o in engine.state.orders)
    if act.kind == 'ENTER' and record.state == 'ACTIVE' and not has_pending:
        try:
            if target.trade_date in settle:
                raise DomainError('strategy_settlement_day')
            target_spec = resolve_tmf_near(engine.catalog.instruments, engine.calendar, target.trade_date)
        except DomainError as error:
            if error.code == 'strategy_settlement_day':
                cursor = EvaluationCursor(record.strategy_id, record.version, cursor_instrument, '1d', close_at)
                return [(cursor, None)], 'strategy_settlement_day'
            raise
        target_calendar = calendar_for_instrument(engine.calendar, target_spec)
        target_origin = target_calendar.day_session(today)
        target_next = next((row for row in target_calendar.sessions if row.kind == 'DAY' and row.trade_date > target_origin.trade_date), None)
        if target_next is None or not close_at <= now < target_next.opens_at:
            return [], ''
        side_str = 'BUY' if act.side > 0 else 'SELL'
        bar_end = close_at if close_at < target_origin.closes_at else target_origin.closes_at
        cursor = EvaluationCursor(record.strategy_id, record.version, target_spec.instrument_id, '1d', bar_end)
        intent = pending.create_intent(
            cursor,
            record.form.account_ref,
            'ENTRY',
            target_spec.instrument_id,
            '',
            record.evidence_hash,
            target_calendar,
            now,
            allow_settlement_close=close_at < target_origin.closes_at,
        )
        enriched = replace(intent, side=side_str, stop_points=act.stop_points, model_reason=act.leg)
        return [(cursor, enriched)], f'ENTER:{side_str}'

    cursor = EvaluationCursor(record.strategy_id, record.version, cursor_instrument, '1d', close_at)
    return [(cursor, None)], act.kind


def observe_models(engine: 'TradingEngine', prepared: ModelEvaluations | DomainError | None = None) -> None:
    """Close-time ES10/ES18 decision; never submits orders and never holds engine.lock during compute.

    The trading loop calls it with its outer locks in hand, so there it decides only on what was prepared before: nothing
    is read or computed here, and without a usable preparation everything stays as it is until a later round."""
    # Avoid circular import between daily_execution and research_model_execution.
    from .daily_execution import _authorized

    with engine.lock:
        assert_research_model_environment(engine.configuration.environment)
        engine.assert_execution_allowed()
        if engine.state.automatic.auto_paused or not engine.state.automatic.daily.authorized_run:
            return
        _authorized(engine)
        candidates = _candidates(engine)
        if not candidates:
            return
        source = getattr(engine, 'research_model_source', None)
        if source is None:
            raise DomainError('research_model_source_unavailable', 'research model data source required')
        today, now = engine.state.trading_day, engine.clock.now()
        keys = tuple(dict.fromkeys(model_key(record) for record, _ in candidates))
        if prepared is None and not getattr(engine, 'daily_signal_cached_only', False):
            with engine.lock.suspended():  # everything it could race with is checked again below
                prepared = evaluate_models(source, keys, today, now)
        if isinstance(prepared, DomainError):
            raise prepared
        if prepared is None or not prepared.usable(keys, today, now, source):
            return
        if (
            engine.state.engine_closed
            or engine.storage_failed
            or engine.state.automatic.auto_paused
            or not engine.state.automatic.daily.authorized_run
            or engine.state.trading_day != today
        ):
            return
        for record, prior_owned in candidates:
            current = next((s for s in engine.state.strategies if (s.strategy_id, s.version) == (record.strategy_id, record.version)), None)
            owned = _owned_lots(engine, record)
            if current != record or owned != prior_owned:
                continue
            model_result, snapshot, whole = prepared.rows[model_key(record)]
            settle = snapshot.settlement_days
            is_settlement = today in settle
            if not session_closed(today, is_settlement, now):
                continue
            close_at = _session_close_at(today, is_settlement)
            if now < close_at + DECISION_SETTLE_DELAY:
                continue
            active_spec = engine.catalog.resolve(owned[0].instrument_id) if owned else resolve_research_model_spec(engine, current, allow_settlement_day=True)
            calendar = calendar_for_instrument(engine.calendar, active_spec)
            origin = calendar.day_session(today)
            next_day = next((row for row in calendar.sessions if row.kind == 'DAY' and row.trade_date > origin.trade_date), None)
            if next_day is None or not close_at <= now < next_day.opens_at:
                continue
            if not whole or model_result is None or model_result.last_date != today:
                _set_signal(engine, current, 'research_model_data_missing')
                continue
            planned, signal = _plan_record_actions(
                engine, current, owned, model_result, settle, active_spec.instrument_id, today, close_at, origin, next_day, now
            )
            if not planned:
                continue
            by_cursor: dict[EvaluationCursor, list] = {}
            for cursor, intent in planned:
                by_cursor.setdefault(cursor, [])
                if intent is not None:
                    by_cursor[cursor].append(intent)
            any_claimed = False
            for cursor, actions in by_cursor.items():
                claimed = claims.claim_cursor(engine.state.automatic, cursor, now, next_day.closes_at)
                if claimed is None:
                    continue
                any_claimed = True
                engine._persist('daily_evaluation_claimed', replace(engine.state, automatic=claimed))
                daily = pending.append_batch(engine.state.automatic.daily, tuple(actions))
                completed = claims.complete_evaluation(engine.state.automatic, cursor)
                engine._persist(
                    'daily_signals_saved',
                    replace(engine.state, automatic=replace(completed, daily=replace(daily, waiting_session=True))),
                )
            if any_claimed:
                refreshed = engine.strategy(f'{record.strategy_id}:{record.version}')
                _set_signal(engine, refreshed, signal)


@decimal_operation
def research_model_entry_plan(engine: 'TradingEngine', record: StrategyRecord, daily_signal: 'DailyIntent'):
    """Resolve TMF_NEAR contract, rounded model stop price, and live risk-based contract count."""
    assert_research_model_environment(engine.configuration.environment)
    if daily_signal.action != 'ENTRY' or daily_signal.side not in ('BUY', 'SELL') or daily_signal.stop_points is None or daily_signal.stop_points <= 0:
        raise DomainError('daily_signal_invalidated', 'research model entry intent missing side or stop distance')
    spec = engine._strategy_spec(resolve_tmf_near(engine.catalog.instruments, engine.calendar, engine.state.trading_day), record)
    quote = engine.quotes.get(spec.instrument_id)
    if quote is None:
        raise DomainError('stale_quote', 'no verified decision quote')
    side = Side.BUY if daily_signal.side == 'BUY' else Side.SELL
    sign = 1 if side is Side.BUY else -1
    price = quote.ask if side is Side.BUY else quote.bid
    raw_stop = price - sign * daily_signal.stop_points
    if raw_stop <= 0:
        raise DomainError('risk_rejected', 'research model stop price non-positive')
    stop = spec.round_price(raw_stop, up=sign < 0)
    risk_per_contract = abs(price - stop) * POINT_VALUE + fee_tax(price, 1) + fee_tax(stop, 1) + 2 * SLIPPAGE_POINTS * POINT_VALUE
    quantity = min(contracts_for(record.form.allocation, risk_per_contract, price, record.form.risk_fraction), record.parameters.contracts)
    if quantity <= 0:
        raise DomainError('research_model_size_zero', 'research model capital insufficient for one contract')
    return spec, side, price, stop, quantity


def _order_trade_day(order) -> date:
    if order.fill_count_day is not None:
        return order.fill_count_day
    return order.plan.decision_at.astimezone(TAIPEI).date()


@decimal_operation
def _open_unrealized(engine: 'TradingEngine', lots) -> Decimal:
    total = ZERO
    for lot in lots:
        if not lot.quantity:
            continue
        quote = engine.quotes.get(lot.instrument_id)
        if (
            quote is None
            or quote.quality != 'VERIFIED'
            or not 0 <= (engine.clock.now() - quote.source_at).total_seconds() <= 30
            or not 0 <= (engine.clock.now() - quote.received_at).total_seconds() <= 30
        ):
            raise DomainError('stale_quote', 'research model position valuation is not current')
        spec = engine.catalog.resolve(lot.instrument_id)
        sign = 1 if lot.direction is Side.BUY else -1
        total += (quote.last - lot.entry_price) * lot.quantity * spec.multiplier * sign
    return total


@decimal_operation
def research_model_daily_pnl(engine: 'TradingEngine', account_ref: str | None = None) -> Decimal:
    """Today's closed ES net PnL (including today's entry costs) plus open ES unrealized PnL."""
    es_keys = research_model_keys(engine)
    if not es_keys:
        return ZERO
    today = engine.state.trading_day
    orders = tuple(
        row
        for row in engine.state.orders
        if (row.plan.strategy_id, row.plan.strategy_version) in es_keys and (account_ref is None or row.plan.account_ref == account_ref)
    )
    lots = tuple(
        lot for lot in engine.state.positions if (lot.strategy_id, lot.strategy_version) in es_keys and (account_ref is None or lot.account_ref == account_ref)
    )
    closed_today = {row.plan.exit_lot_id for row in orders if row.plan.reduce_only and row.filled > 0 and _order_trade_day(row) == today}
    today_entry_costs = sum((row.costs for row in orders if not row.plan.reduce_only and row.costs and _order_trade_day(row) == today), ZERO)
    realized_today = sum((lot.realized_pnl for lot in lots if lot.lot_id in closed_today), ZERO)
    return realized_today - today_entry_costs + _open_unrealized(engine, lots)


@decimal_operation
def research_model_capacity(engine: 'TradingEngine', record: StrategyRecord, *, for_exit: bool = False) -> ManualRiskCapacity:
    """Isolated virtual capacity for ES10/ES18; uses form.allocation and ES-only realized/margin."""
    assert_research_model_environment(engine.configuration.environment)
    account_ref = record.form.account_ref
    books = tuple(book for book in engine.state.manual_books if book.account_ref == account_ref)
    if len(books) != 1 or books[0].source != CAPACITY_SOURCE:
        raise DomainError('manual_book_not_enabled', 'one confirmed virtual SIM book per account is required')
    es_keys = research_model_keys(engine)
    lots = tuple(lot for lot in engine.state.positions if lot.account_ref == account_ref and (lot.strategy_id, lot.strategy_version) in es_keys)
    entry_costs = sum(
        (
            order.costs
            for order in engine.state.orders
            if order.plan.account_ref == account_ref and not order.plan.reduce_only and (order.plan.strategy_id, order.plan.strategy_version) in es_keys
        ),
        ZERO,
    )
    realized = sum((lot.realized_pnl for lot in lots), ZERO) - entry_costs
    owned = ZERO
    for lot in lots:
        if for_exit or not lot.quantity:
            continue
        spec = engine.catalog.resolve(lot.instrument_id)
        if spec.instrument_id in getattr(engine, 'unverified_automatic_margins', frozenset()):
            spec = replace(spec, margin=None)
        spec = effective_strategy_spec(spec)
        if spec.margin is None:
            raise DomainError('instrument_unresolved', 'unverified futures margin')
        owned += spec.margin * lot.quantity
    capital = record.form.allocation
    cash = max(ZERO, capital + realized)
    equity = cash if for_exit else max(ZERO, capital + realized + _open_unrealized(engine, lots))
    return ManualRiskCapacity(
        account_ref,
        Environment.BROKER_SIMULATION,
        equity,
        capital,
        cash,
        cash,
        ZERO,
        owned,
        engine.clock.now(),
        engine.state.version,
    )


def _active_model_limit_basis(engine: 'TradingEngine') -> tuple[Decimal, Decimal] | None:
    active = next((row for row in engine.state.strategies if is_research_model_record(row) and row.state == 'ACTIVE'), None)
    if active is not None:
        return active.form.allocation, research_model_spec(active.parameters.research_model).daily_loss_fraction
    es_keys = research_model_keys(engine)
    if not es_keys:
        return None
    today = engine.state.trading_day
    relevant_keys = {
        (lot.strategy_id, lot.strategy_version) for lot in engine.state.positions if (lot.strategy_id, lot.strategy_version) in es_keys and lot.quantity
    }
    relevant_keys.update(
        (order.plan.strategy_id, order.plan.strategy_version)
        for order in engine.state.orders
        if (order.plan.strategy_id, order.plan.strategy_version) in es_keys and order.filled > 0 and _order_trade_day(order) == today
    )
    if not relevant_keys:
        return None
    latest = next((row for row in reversed(engine.state.strategies) if (row.strategy_id, row.version) in relevant_keys), None)
    if latest is None:
        return None
    return latest.form.allocation, research_model_spec(latest.parameters.research_model).daily_loss_fraction


@decimal_operation
def observe_research_model_limits(engine: 'TradingEngine') -> None:
    """Latch research_model_daily_loss_limit and pause automatic execution if model daily loss hits its cap."""
    event, proposed = research_model_limit_state(engine)
    if event:
        engine._persist(event, proposed)


@decimal_operation
def research_model_limit_state(engine):
    """Return the canonical risk decision without touching the engine or journal."""
    if engine.configuration.environment is not Environment.BROKER_SIMULATION:
        return '', engine.state
    basis = _active_model_limit_basis(engine)
    if basis is None:
        return '', engine.state
    allocation, loss_fraction = basis
    state = engine.state
    today = state.trading_day
    if today in state.automatic.research_model_daily_locks:
        paused = claims.pause(state.automatic, 'research_model_daily_loss_limit')
        proposed = replace(
            state,
            stopped=True,
            automatic=paused,
            issues=tuple(sorted(set((*state.issues, 'research_model_daily_loss_limit')))),
        )
        return ('research_model_daily_loss_limit' if proposed != state else ''), proposed
    try:
        daily_pnl = research_model_daily_pnl(engine)
    except DomainError as exc:
        # Mirror observe_account_limits: only closed-market scheduled waiting may defer stale_quote.
        from .account_risk import account_markets_closed
        from .daily_execution import scheduled_waiting

        es_keys = research_model_keys(engine)
        accounts = {lot.account_ref for lot in state.positions if lot.quantity and (lot.strategy_id, lot.strategy_version) in es_keys}
        if exc.code == 'stale_quote' and scheduled_waiting(engine) and accounts and all(account_markets_closed(engine, ref) for ref in accounts):
            return '', engine.state
        proposed = replace(state, stopped=True, issues=tuple(sorted(set((*state.issues, exc.code)))))
        return ('research_model_risk_observed' if proposed != state else ''), proposed
    if -daily_pnl >= allocation * loss_fraction:
        locks = tuple(sorted(set((*state.automatic.research_model_daily_locks, today))))
        paused = claims.pause(replace(state.automatic, research_model_daily_locks=locks), 'research_model_daily_loss_limit')
        proposed = replace(
            state,
            stopped=True,
            automatic=paused,
            issues=tuple(sorted(set((*state.issues, 'research_model_daily_loss_limit')))),
        )
        return 'research_model_daily_loss_limit', proposed
    return '', state


@decimal_operation
def _assert_fixed_contract_margin(
    engine: 'TradingEngine', record: StrategyRecord, live_spec: InstrumentSpec, price: Decimal, side: Side, quantity: int
) -> None:
    """Refuse fixed-contract entry without pausing automatic execution when strategy margin/cash cannot cover 1 lot."""
    required_cash = engine.fees.entry_cash(live_spec, price, quantity, side, mxf_fee_per_contract=engine.mxf_fee_per_contract)
    pending_cash = sum(
        (
            r.cash
            for r in engine.reservations()
            if any(o.order_id == r.reservation_id and o.plan.strategy_id == record.strategy_id for o in engine.state.orders)
        ),
        ZERO,
    )
    owned_cash = ZERO
    for lot in engine.state.positions:
        if lot.strategy_id == record.strategy_id and lot.quantity:
            inst = engine._strategy_spec(engine.catalog.resolve(lot.instrument_id), record)
            owned_cash += (inst.margin or ZERO) * lot.quantity
    strategy_pnl = sum((track.equity for track in engine.state.performance_tracks if track.strategy_id == record.strategy_id), ZERO)
    available_cash = max(ZERO, record.form.allocation + min(ZERO, strategy_pnl) - owned_cash - pending_cash)
    if any(book.account_ref == record.form.account_ref for book in engine.state.manual_books):
        cap = research_model_capacity(engine, record, for_exit=False)
        cap_cash = max(ZERO, min(cap.allocated_cash, cap.settled_cash, cap.broker_limit) - cap.settlement_reserved - cap.margin_used - pending_cash)
        available_cash = min(available_cash, cap_cash)
    if required_cash > available_cash:
        raise DomainError('research_model_margin_insufficient', 'insufficient margin for fixed-contract research model entry')


def research_model_intraday_entry_plan(
    engine: 'TradingEngine', record: StrategyRecord, decision: claims.IntradayModelDecision
) -> tuple[InstrumentSpec, Side, Decimal, Decimal, int]:
    """Build verified entry parameters for an intraday research-model decision (DS18 / DS18_MXF)."""
    assert_research_model_environment(engine.configuration.environment)
    assert_research_model_environment(record.form.environment)
    if not is_intraday_research_model(record.parameters):
        raise DomainError('strategy_parameters_invalid', 'intraday research model record required')
    if (decision.strategy_id, decision.version) != (record.strategy_id, record.version) or decision.trade_date != engine.state.trading_day:
        raise DomainError('risk_rejected', 'intraday research model decision mismatch')
    spec = engine._strategy_spec(engine.catalog.resolve(decision.instrument_id), record)
    quote = engine.quotes.get(spec.instrument_id)
    if quote is None:
        raise DomainError('stale_quote', 'no verified decision quote')
    side = Side(decision.side)
    price = quote.ask if side is Side.BUY else quote.bid
    stop = decision.stop_price
    if stop <= ZERO:
        raise DomainError('risk_rejected', 'research model stop price non-positive')
    model_spec = research_model_spec(record.parameters.research_model)
    if model_spec.fixed_contracts is not None:
        qty = model_spec.fixed_contracts
        _assert_fixed_contract_margin(engine, record, spec, price, side, qty)
        return spec, side, price, stop, qty
    sign = 1 if side is Side.BUY else -1
    qty = min(
        ds18_contracts_for(record.form.allocation, price, stop, sign, risk_fraction=DS18_RISK_FRACTION),
        record.parameters.contracts,
    )
    if qty < 1:
        raise DomainError('research_model_size_zero', 'model risk sizing yielded zero contracts')
    return spec, side, price, stop, qty


@decimal_operation
def evaluate_intraday_research_model(engine: 'TradingEngine', record: StrategyRecord, owned, cache, incoming_bars, exits_only: bool) -> bool:
    """Evaluate completed 1m bars for DS18/DS18_MXF intraday research models; returns True if caller must stop."""
    from .automatic import UNCERTAIN, _cursor_orders, _evaluation_result, _submit_managed_exit, _today_program_exits, pause_automatic
    from .coordinator import _entry_decision, _exit_decision
    from .execution import is_awaiting_submit

    assert_research_model_environment(engine.configuration.environment)
    assert_research_model_environment(record.form.environment)
    model_spec = research_model_spec(record.parameters.research_model)
    entry_id = ''
    if record.state == 'ACTIVE':
        try:
            if model_spec.product_root == 'TMF':
                entry_id = resolve_tmf_near(engine.catalog.instruments, engine.calendar, engine.state.trading_day).instrument_id
            else:
                entry_id = resolve_near(engine.catalog.instruments, engine.calendar, engine.state.trading_day, model_spec.product_root).instrument_id
        except DomainError as error:
            if error.code == 'strategy_settlement_day':
                if not owned:
                    _set_signal(engine, engine.strategy(f'{record.strategy_id}:{record.version}'), 'strategy_settlement_day')
            else:
                raise
    instruments = {lot.instrument_id for lot in owned} | ({entry_id} if entry_id else set())
    incoming_ids = {bar.instrument_id for bar in incoming_bars}
    open_mins = SESSION_OPEN.hour * 60 + SESSION_OPEN.minute

    for instrument_id in sorted(instruments & incoming_ids):
        spec = engine.catalog.resolve(instrument_id)
        session = calendar_for_instrument(engine.calendar, spec).day_session(engine.state.trading_day)
        buckets = complete_buckets(cache.get(instrument_id, ()), '1m', session, engine.clock.now())
        if not buckets:
            continue
        is_settlement = spec.expiry == engine.state.trading_day
        expected = SETTLEMENT_MINUTES if is_settlement else NORMAL_MINUTES
        pairs = []
        for bar in buckets:
            local = bar.start.astimezone(TAIPEI)
            min_idx = (local.hour * 60 + local.minute) - open_mins
            if 0 <= min_idx < expected:
                pairs.append((bar, IntradayBar(min_idx, bar.open, bar.high, bar.low, bar.close)))
        if not pairs:
            continue
        intraday_session = IntradaySession(engine.state.trading_day, is_settlement, expected, tuple(ib for _, ib in pairs))

        for t, (bar, ib) in enumerate(pairs):
            cursor = EvaluationCursor(record.strategy_id, record.version, instrument_id, '1m', bar.end)
            automatic_state = claims.claim_cursor(engine.state.automatic, cursor, engine.clock.now(), bar.end + timedelta(minutes=1))
            if automatic_state is None:
                continue
            engine._persist('automatic_evaluation_claimed', replace(engine.state, automatic=automatic_state))
            key, code = evaluation_key(cursor), ''
            try:
                current_owned = _owned_lots(engine, record)
                for lot in current_owned:
                    if lot.instrument_id != instrument_id or _today_program_exits(engine.state, lot.lot_id):
                        continue
                    send = partial(
                        _exit_decision, engine, lot, {}, intraday_timer=False, evaluate_signal=False, as_of=bar.end, decision_key=key + ':exit:' + lot.lot_id
                    )
                    _submit_managed_exit(engine, lot, send)
                current_owned = _owned_lots(engine, record)
                for lot in current_owned:
                    if lot.instrument_id != instrument_id or _today_program_exits(engine.state, lot.lot_id):
                        continue
                    if any(o.plan.exit_lot_id == lot.lot_id and o.status in ACTIVE for o in engine.state.orders):
                        continue
                    entry_order = next((o for o in engine.state.orders if o.order_id == lot.lot_id), None)
                    decision = next(
                        (d for d in reversed(engine.state.automatic.intraday_decisions) if entry_order is not None and d.key == entry_order.key),
                        None,
                    )
                    if decision is not None and decision.max_hold_bars is not None:
                        ends = (b.end for b, _ in pairs)
                        if held_bars_over(decision.max_hold_bars, decision.bar_end, ends, bar.end, from_open=pairs[0][1].minute_idx == 0):
                            _submit_managed_exit(engine, lot, partial(engine.exit_lot, lot.lot_id, protective=False, key=key + ':exit:' + lot.lot_id))
                            _set_signal(engine, engine.strategy(f'{record.strategy_id}:{record.version}'), 'DS18:EXITED')

                current_owned = _owned_lots(engine, record)
                has_pending = any(o.plan.strategy_id == record.strategy_id and not o.plan.reduce_only and o.status in ACTIVE for o in engine.state.orders)
                enters = not exits_only and not engine.journal_nearly_full and record.state == 'ACTIVE' and instrument_id == entry_id
                enters = enters and engine.expiry_conflict(instrument_id) is None and not claims.entry_expired(automatic_state, cursor)
                if enters and not current_owned and not has_pending:
                    window = force_exit_window(HoldingKind.INTRADAY, spec.market, session)
                    if window is not None and engine.clock.now() >= window.due_at:
                        raise DomainError('intraday_force_exit')
                    # A hole changes the range and the warm-up of the model. Whether nobody traded or the minute was lost
                    # cannot be told here, so the day goes on without entries.
                    if ib.minute_idx != t:
                        code = 'research_model_session_incomplete'
                        _set_signal(engine, engine.strategy(f'{record.strategy_id}:{record.version}'), 'research_model_session_incomplete')
                    else:
                        m_rem = expected - ib.minute_idx
                        if m_rem - 1 > NO_NEW_ENTRY_MINS_TO_CLOSE:
                            sig = ds18_signal(intraday_session, t)
                            cal_days = tuple(row.trade_date for row in engine.calendar.sessions if row.kind == 'DAY')
                            if sig is not None and sig.leg == 'ds18_aft_S':
                                aft_tag = (record.strategy_id, record.version, engine.state.trading_day)
                                if aft_tag in engine.state.automatic.intraday_afternoon_days:
                                    sig = None
                                else:
                                    updated_auto = claims.record_intraday_afternoon(
                                        engine.state.automatic,
                                        aft_tag,
                                        engine.state.trading_day,
                                        cal_days,
                                    )
                                    engine._persist('intraday_afternoon_triggered', replace(engine.state, automatic=updated_auto))
                            if sig is not None:
                                live_spec = engine._strategy_spec(spec, record)
                                quote = engine.quotes.get(live_spec.instrument_id)
                                if quote is None:
                                    raise DomainError('stale_quote', 'no verified decision quote')
                                side = Side.BUY if sig.side > 0 else Side.SELL
                                price = quote.ask if side is Side.BUY else quote.bid
                                if model_spec.fixed_contracts is not None:
                                    raw_stop = price - sig.side * sig.stop_distance
                                    if raw_stop <= ZERO:
                                        raise DomainError('risk_rejected', 'research model stop price non-positive')
                                    stop = live_spec.round_price(raw_stop, up=sig.side < 0)
                                    qty = model_spec.fixed_contracts
                                    try:
                                        _assert_fixed_contract_margin(engine, record, live_spec, price, side, qty)
                                    except DomainError as margin_error:
                                        if margin_error.code == 'research_model_margin_insufficient':
                                            code = 'research_model_margin_insufficient'
                                            _set_signal(engine, engine.strategy(f'{record.strategy_id}:{record.version}'), code)
                                            qty = 0
                                        else:
                                            raise
                                else:
                                    stop = ds18_stop_price(price, sig.stop_distance, sig.side)
                                    if stop <= ZERO:
                                        raise DomainError('risk_rejected', 'research model stop price non-positive')
                                    qty = min(
                                        ds18_contracts_for(record.form.allocation, price, stop, sig.side, risk_fraction=DS18_RISK_FRACTION),
                                        record.parameters.contracts,
                                    )
                                    if qty < 1:
                                        code = 'research_model_size_zero'
                                        _set_signal(engine, engine.strategy(f'{record.strategy_id}:{record.version}'), 'research_model_size_zero')
                                if qty >= 1:
                                    decision = claims.IntradayModelDecision(
                                        key=key,
                                        strategy_id=record.strategy_id,
                                        version=record.version,
                                        instrument_id=live_spec.instrument_id,
                                        trade_date=engine.state.trading_day,
                                        bar_end=bar.end,
                                        side=side.value,
                                        leg=sig.leg,
                                        stop_price=stop,
                                        max_hold_bars=sig.max_hold_bars,
                                    )
                                    updated_auto = claims.record_intraday_decision(
                                        engine.state.automatic,
                                        decision,
                                        engine.state.trading_day,
                                        cal_days,
                                    )
                                    engine._persist('intraday_model_decision_saved', replace(engine.state, automatic=updated_auto))
                                    _entry_decision(
                                        engine,
                                        engine.strategy(f'{record.strategy_id}:{record.version}'),
                                        {},
                                        decision_key=key,
                                        as_of=bar.end,
                                        intraday_signal=decision,
                                    )
            except DomainError as error:
                if engine.storage_failed:
                    raise
                code = error.code
            result, order_id = _evaluation_result(engine, cursor)
            result = OrderStatus.UNKNOWN if result is None and code == 'outcome_unknown' else result
            if result is OrderStatus.SUBMITTING and not code and any(is_awaiting_submit(order, engine.clock.now()) for order in _cursor_orders(engine, cursor)):
                evals = tuple(
                    replace(row, order_result=OrderStatus.SUBMITTING, order_id=order_id) if row.cursor == cursor else row
                    for row in engine.state.automatic.evaluations
                )
                engine._persist('automatic_evaluation_submitting', replace(engine.state, automatic=replace(engine.state.automatic, evaluations=evals)))
                return True
            completed = claims.complete_evaluation(engine.state.automatic, cursor, result, order_id=order_id, code=code)
            if completed is not None and completed != engine.state.automatic:
                engine._persist('automatic_evaluation_completed', replace(engine.state, automatic=completed))
            if result in UNCERTAIN or (code and code not in NON_PAUSING_INTRADAY_CODES):
                pause_automatic(engine, code or 'order_result_unknown')
                return True
    return False
