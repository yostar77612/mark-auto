"""Read models assembled from application state, never writable projections."""

from bisect import bisect_right
from dataclasses import replace
from datetime import timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from .contracts import (
    AutomaticView,
    DailyIntentView,
    AccountRiskView,
    AccountView,
    MarketView,
    OrderView,
    OverviewMarketSummary,
    PerformanceView,
    PositionView,
    StrategyProductView,
    StrategyView,
    UiState,
)
from .errors import ERROR_TABLE
from .manual_book import lot_sellable_day, stock_sellable_day
from .daily_signal_data import daily_signal_views
from .state import ACTIVE
from quantlab.trading.domain.models import Environment, HoldingKind, Market, Side
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.policies import holding_window
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.freshness import Freshness, classify_freshness
from quantlab.trading.domain.quote_stats import unrealized_pnl
from quantlab.trading.domain.strategy import is_intraday_research_model, is_research_model_parameters

if TYPE_CHECKING:
    from .engine import TradingEngine

ZERO = Decimal('0')
_TAIPEI = timezone(timedelta(hours=8))


def _financial_facts_current(engine: 'TradingEngine') -> bool:
    from .events import validate_observation

    if engine.configuration.environment is Environment.LOCAL:
        return True
    state, confirmed = engine.state, engine.confirmed_observations
    if not state.reconciled or state.daily_baseline_required or state.daily_baseline_evidence is None or confirmed is None:
        return False
    if {account for account, _ in confirmed[0]} != set(engine.gateways):
        return False
    try:
        for account, remote in confirmed[0]:
            validate_observation(engine, account, remote)
    except DomainError:
        return False
    return True


def policy_name(policy) -> str:
    return f'{policy.kind.value}:{policy.min_days}-{policy.max_days}'


def _session_day(calendar, moment, starts):
    """First session containing `moment`, as the former linear scan returned it."""
    sessions = calendar.sessions
    if type(calendar) is not TradingCalendar:
        return next((session.trade_date for session in sessions if session.opens_at <= moment <= session.closes_at), None)
    # TradingCalendar guarantees opens_at < closes_at and opens_at >= the previous closes_at, so the sessions
    # containing `moment` are a contiguous run ending at the last session that opens at or before it.
    cached = starts.get(id(calendar))
    if cached is None or cached[0] is not calendar:
        cached = starts[id(calendar)] = (calendar, [session.opens_at for session in sessions])
    index = bisect_right(cached[1], moment) - 1
    found = None
    while index >= 0 and sessions[index].closes_at >= moment:
        found = index
        index -= 1
    return sessions[found].trade_date if found is not None else None


def _order_trading_days(engine: 'TradingEngine') -> dict:
    state = engine.state
    records: dict = {}
    for row in state.strategies:
        records.setdefault((row.strategy_id, row.version), row)  # the first match, as next() found it
    starts: dict = {}
    days = {}
    for order in state.orders:
        record = records.get((order.plan.strategy_id, order.plan.strategy_version))
        calendar = engine.calendar
        if record is not None and record.parameters is not None and engine.configuration.environment is Environment.BROKER_SIMULATION:
            try:
                calendar = engine._strategy_calendar(record, order.plan.instrument_id)
            except DomainError as error:
                if error.code != 'instrument_unresolved' or not is_research_model_parameters(record.parameters):
                    raise
                from .research_model_execution import research_model_evidence_materials

                _, calendar = research_model_evidence_materials(engine, record)
        days[order.order_id] = _session_day(calendar, order.plan.decision_at, starts)
    return days


def _by_strategy(rows, plan: bool) -> dict:
    """Rows grouped by (strategy_id, version) in their original order."""
    groups: dict = {}
    for row in rows:
        key = (row.plan.strategy_id, row.plan.strategy_version) if plan else (row.strategy_id, row.strategy_version)
        groups.setdefault(key, []).append(row)
    return groups


def _resolved_instruments(engine: 'TradingEngine', state):
    from quantlab.trading.domain.strategy import resolve_near, resolve_tmf_near

    resolved, blocked = {}, {}
    for record in state.strategies:
        reference = record.strategy_id, record.version
        resolved[reference] = record.form.instrument_id
        if record.parameters is not None and record.parameters.instrument_rule in ('TMF_NEAR', 'MXF_NEAR'):
            try:
                if record.parameters.instrument_rule == 'TMF_NEAR':
                    resolved[reference] = resolve_tmf_near(engine.catalog.instruments, engine.calendar, state.trading_day).instrument_id
                else:
                    resolved[reference] = resolve_near(engine.catalog.instruments, engine.calendar, state.trading_day, 'MXF').instrument_id
            except DomainError as error:
                resolved[reference], blocked[reference] = '', error.code
        if engine.expiry_conflict(resolved[reference]) is not None:
            blocked[reference] = 'contract_expiry_mismatch'
    return resolved, blocked


def _research_summary(record, is_model, stop_count=None) -> str:
    if not record.research_blob:
        return ''
    from .codec import loads
    from .research import DAILY_PRODUCER, ResearchResult

    result = loads(record.research_blob)
    if not isinstance(result, ResearchResult):
        return ''
    if not is_model:
        if result.producer != DAILY_PRODUCER:
            return ''
        if stop_count is not None:
            return str(stop_count)
        return 'RERUN' if record.state in ('RULE_VALID', 'RESEARCHED') else 'UNAVAILABLE'
    return f'{len(result.trades)}|{result.net_pnl:.0f}|{result.drawdown:.0f}|{result.data_period}'


def _intraday_model_projection(state, key, raw_block, order_days, orders) -> tuple[str, str]:
    """Derive today's DS18 notice/signal solely from current-day state so prior-day states never bleed over."""
    if raw_block == 'strategy_settlement_day':
        return 'strategy_settlement_day', 'strategy_settlement_day'
    today = state.trading_day
    has_open = _holds(state, key)
    has_pending = any(not o.plan.reduce_only and o.status in ACTIVE and order_days[o.order_id] == today for o in orders)
    has_today_exit = any(o.plan.reduce_only and o.filled > 0 and order_days[o.order_id] == today for o in orders)
    today_decision = next(
        (d for d in reversed(state.automatic.intraday_decisions) if (d.strategy_id, d.version) == key and d.trade_date == today),
        None,
    )
    today_notice = next(
        (
            ev
            for ev in reversed(state.automatic.evaluations)
            if (ev.cursor.strategy_id, ev.cursor.version) == key
            and ev.code in ('research_model_size_zero', 'research_model_session_incomplete', 'research_model_margin_insufficient')
            and ev.cursor.bar_end.astimezone(_TAIPEI).date() == today
        ),
        None,
    )
    if (has_open or has_pending) and today_decision is not None:
        return '', f'DS18:{today_decision.leg}:{today_decision.stop_price}'
    if not has_open and has_today_exit:
        if today_notice is not None and (today_decision is None or today_notice.evaluated_at > today_decision.bar_end):
            return today_notice.code, today_notice.code
        return '', 'DS18:EXITED'
    if today_notice is not None and (today_decision is None or today_notice.evaluated_at >= today_decision.bar_end):
        return today_notice.code, today_notice.code
    if today_decision is not None:
        return '', f'DS18:{today_decision.leg}:{today_decision.stop_price}'
    return '', ''


def _holds(state, key) -> bool:
    return any(lot.quantity and (lot.strategy_id, lot.strategy_version) == key for lot in state.positions)


def _strategy_view(engine: 'TradingEngine', state, s, verified, tracks, order_days, orders, resolved, blocked) -> StrategyView:
    key = (s.strategy_id, s.version)
    track = tracks.get(key)
    instrument = resolved[key]
    is_model = is_research_model_parameters(s.parameters)
    is_intraday_model = is_intraday_research_model(s.parameters)
    raw_block = blocked.get(key, '')
    block_code = '' if (is_model and raw_block == 'strategy_settlement_day') else raw_block
    model_notice_code = ''
    recent_signal = s.recent_signal
    if is_model and s.state == 'ACTIVE':
        if is_intraday_model:
            model_notice_code, recent_signal = _intraday_model_projection(state, key, raw_block, order_days, orders)
        elif raw_block == 'strategy_settlement_day':
            model_notice_code = 'strategy_settlement_day'
        elif s.recent_signal in ('research_model_data_missing', 'strategy_settlement_day', 'research_model_size_zero'):
            model_notice_code = s.recent_signal
        else:
            latest_intent = next(
                (row for row in reversed(state.automatic.daily.intents) if (row.cursor.strategy_id, row.cursor.version) == key),
                None,
            )
            if latest_intent is not None and latest_intent.code == 'research_model_size_zero' and latest_intent.target_trade_date >= state.trading_day:
                model_notice_code = 'research_model_size_zero'
    elif is_model and not is_intraday_model and recent_signal == 'research_model_data_missing' and _holds(state, key):
        model_notice_code = recent_signal  # its position still waits for the exit the rules decide
    return StrategyView(
        s.strategy_id,
        s.form.name,
        s.version,
        s.form.market,
        s.form.instrument_id,
        s.policy.kind,
        policy_name(s.policy),
        s.state,
        s.form.account_ref,
        s.form.environment,
        ERROR_TABLE['strategy_evidence_stale'].explanation if s.evidence == 'SOURCE_PROFILE_CHANGED' else s.evidence,
        s.form.allocation
        if is_model
        else min(s.form.allocation, state.settings.stock_allocation if s.form.market is Market.STOCK else state.settings.futures_allocation),
        s.form.risk_fraction if is_model else min(s.form.risk_fraction, state.settings.risk_fraction),
        s.form.expiry_action,
        s.form.roll_contract_id,
        today_order_count=None if any(order_days[o.order_id] is None for o in orders) else sum(order_days[o.order_id] == state.trading_day for o in orders),
        today_pnl=(
            track.equity - track.daily_baseline
            if verified and track is not None and track.trade_date == state.trading_day and track.daily_baseline is not None
            else None
        ),
        activity_state=(
            s.state
            if s.state != 'ACTIVE'
            else 'RISK_STOPPED'
            if (state.trading_day in state.automatic.research_model_daily_locks if is_model else state.trading_day in state.daily_locks)
            else 'PAUSED'
            if state.stopped
            or not state.reconciled
            or state.engine_closed
            or (s.parameters is not None and state.environment is Environment.BROKER_SIMULATION and state.automatic.auto_paused)
            or key in blocked
            else 'RUNNING'
        ),
        parameters=s.parameters,
        recent_signal=recent_signal,
        margin_source=(
            (
                'BROKER'
                if engine.catalog.resolve(instrument).margin is not None and instrument not in getattr(engine, 'unverified_automatic_margins', ())
                else 'BUILTIN_CONSERVATIVE'
            )
            if instrument
            else 'UNKNOWN'
        )
        if s.parameters is not None and s.form.market is not Market.STOCK
        else '',
        resolved_instrument_id=instrument,
        entry_block_code=block_code,
        research_summary=_research_summary(s, is_model, getattr(engine, 'research_stop_counts', {}).get((*key, s.evidence_hash))),
        max_days=s.policy.max_days,
        model_notice_code=model_notice_code,
        expiry_conflict=engine.expiry_conflict(instrument) if raw_block == 'contract_expiry_mismatch' else None,
    )


def _position_views(engine: 'TradingEngine', state, verified, health):
    positions = []
    gross_marks: dict[str, Decimal | None] = {}
    for lot in state.positions:
        if not lot.quantity:
            continue
        spec = engine.catalog.resolve(lot.instrument_id)
        quote = engine.quotes.get(lot.instrument_id)
        freshness = (
            Freshness(health[lot.instrument_id])
            if lot.instrument_id in health
            else classify_freshness(
                quote.received_at if quote else None,
                now=engine.clock.now(),
                connected=True,
                in_session=any(session.opens_at <= engine.clock.now() <= session.closes_at for session in engine.calendar.sessions),
            )
        )
        if quote is None or quote.quality != 'VERIFIED':
            freshness = Freshness.UNKNOWN
        signed_quantity = lot.quantity * (1 if lot.direction is Side.BUY else -1)
        # Preserve PerformanceView's existing 30-second coverage contract while
        # calculating each gross mark only once. Dashboard coverage is stricter:
        # its shared LIVE classification must also permit displaying that mark.
        performance_live = (
            verified
            and quote is not None
            and quote.quality == 'VERIFIED'
            and 0 <= (engine.clock.now() - quote.source_at).total_seconds() <= 30
            and 0 <= (engine.clock.now() - quote.received_at).total_seconds() <= 30
        )
        gross_marks[lot.lot_id] = (
            unrealized_pnl(
                quote.last,
                signed_quantity,
                spec,
                lot.entry_price * signed_quantity * spec.multiplier,
                freshness=Freshness.LIVE if performance_live else Freshness.UNKNOWN,
            )
            if quote is not None
            else None
        )
        pnl = gross_marks[lot.lot_id] if freshness is Freshness.LIVE else None
        try:
            window = holding_window(lot.policy, lot.holding_origin, engine.calendar)
            exit_window = f'{window.earliest_normal_exit} ~ {window.latest_exit}'
            held = engine.calendar.age(lot.holding_origin, state.trading_day)
        except DomainError:
            exit_window, held = 'CALENDAR_MISSING', 0
        protection = 'EXIT_BLOCKED' if not lot.sellable_quantity else 'LOCAL_DAY_ONLY'
        if engine.storage_failed or lot.strategy_id.startswith('manual-sim-'):
            protection = 'UNPROTECTED'
        positions.append(
            PositionView(
                lot.lot_id,
                lot.instrument_id,
                lot.strategy_id,
                lot.strategy_version,
                policy_name(lot.policy),
                lot.quantity,
                spec.unit,
                lot.sellable_quantity,
                lot.entry_trade_date.isoformat(),
                held,
                exit_window,
                protection,
                quote.source_at.isoformat() if quote else '',
                lot.origin,
                lot.account_ref,
                lot.direction,
                unrealized_pnl=pnl,
                quote_freshness=freshness.value,
                sellable_day=lot_sellable_day(engine, state, lot),
            )
        )
    return positions, gross_marks


def _market_views(engine: 'TradingEngine', state) -> list:
    markets = []
    for spec in engine.catalog.instruments:
        quote = engine.quotes.get(spec.instrument_id)
        fresh = quote is not None and 0 <= (engine.clock.now() - quote.source_at).total_seconds() <= 30
        markets.append(
            MarketView(
                spec.instrument_id,
                spec.market,
                spec.unit,
                quote.last if quote else None,
                quote.source_at.isoformat() if quote else '',
                'FRESH' if fresh else 'STALE' if quote else 'NO_DATA',
                quote.source if quote else 'LOCAL_SYNTHETIC' if state.environment is Environment.LOCAL else 'NO_DATA',
                spec.underlying,
                spec.delivery_month or '',
                spec.expiry.isoformat() if spec.expiry else '',
            )
        )
    return markets


def _performance_views(engine: 'TradingEngine', state, tracks, gross_marks, orders_by_strategy, lots_by_strategy) -> list:
    performance = []
    for strategy in state.strategies:
        key = (strategy.strategy_id, strategy.version)
        related = tuple(lots_by_strategy.get(key, ()))
        orders = tuple(orders_by_strategy.get(key, ()))
        costs = sum((o.costs for o in orders), ZERO)
        realized = sum((p.realized_pnl for p in related), ZERO) - sum((o.costs for o in orders if not o.plan.reduce_only), ZERO)
        unrealized: Decimal | None = ZERO
        for lot in related:
            if not lot.quantity:
                continue
            mark = gross_marks[lot.lot_id]
            if mark is None:
                unrealized = None
                break  # A partial version valuation is not its total unrealized PnL.
            unrealized += mark
        track = tracks.get(key)
        if track:
            realized += track.realized_adjustment
        performance.append(
            PerformanceView(
                strategy.strategy_id,
                strategy.version,
                strategy.form.market,
                policy_name(strategy.policy),
                state.environment,
                realized,
                unrealized,
                costs,
                track.max_drawdown if track else None,
                ','.join(str(engine.calendar.age(p.entry_trade_date, state.trading_day)) for p in related if p.quantity),
                'COMPLETE' if track and track.history_complete else 'LEGACY_UNKNOWN',
                track.last_at.isoformat() if track else '',
                attributed_pnl=track.equity if track and track.history_complete else None,
            )
        )
    return performance


def _account_risk_views(engine: 'TradingEngine', state) -> list:
    from quantlab.trading.domain.risk import AccountRiskLimits
    from .account_risk import account_position_count, m2_account_refs, platform_account_net_mark

    account_risks = []
    for reference in sorted(m2_account_refs(engine)):
        limits = next((row for row in state.account_risk_limits if row.account_ref == reference), AccountRiskLimits(reference))
        book = next((row for row in state.manual_books if row.account_ref == reference), None)
        allocation = (
            book.capital
            if book is not None
            else state.settings.stock_allocation
            if reference == engine.configuration.stock_account_ref
            else state.settings.futures_allocation
        )
        baseline = next((row for row in state.account_daily_baselines if row.account_ref == reference and row.trade_date == state.trading_day), None)
        reasons = []
        pnl = None
        if baseline is None:
            reasons.append('account_daily_baseline_required')
        else:
            try:
                pnl = platform_account_net_mark(engine, reference) - baseline.previous_close_pnl
            except DomainError as error:
                reasons.append(error.code)
        if (reference, state.trading_day) in state.account_daily_locks:
            reasons.append('account_daily_loss_limit')
        account_risks.append(
            AccountRiskView(
                reference,
                limits,
                pnl,
                allocation * limits.daily_loss_fraction,
                account_position_count(engine, reference),
                state.stopped or bool(reasons),
                tuple(reasons),
            )
        )
    return account_risks


def _automatic_view(engine: 'TradingEngine', state) -> AutomaticView:
    reasons = (
        (*state.automatic.reasons, 'daily_waiting_session')
        if state.automatic.daily.waiting_session and not state.automatic.auto_paused
        else state.automatic.reasons
    )
    transient = getattr(engine, 'transient_automatic_reason', '')
    if transient and not state.automatic.auto_paused and transient not in reasons:
        reasons = (*reasons, transient)
    return AutomaticView(
        'PAUSED_WAITING_RESUME' if state.automatic.auto_paused else 'WAITING_SESSION' if state.automatic.daily.waiting_session else 'RUNNING',
        reasons,
        state.automatic.evaluations,
        tuple(
            DailyIntentView(
                row.cursor.strategy_id,
                row.cursor.version,
                row.instrument_id,
                row.action,
                row.lot_id,
                row.cursor.bar_end,
                row.created_at,
                row.target_trade_date.isoformat(),
                row.not_before,
                row.deadline,
                row.phase,
                row.order_id,
                row.code,
                row.key,
                side=row.side,
                stop_points=row.stop_points,
                model_reason=row.model_reason,
            )
            for row in state.automatic.daily.intents
        ),
        min((row.not_before for row in state.automatic.daily.intents if row.phase == 'READY' and engine.clock.now() < row.deadline), default=None),
        daily_signal_data=daily_signal_views(engine),
    )


def _after_fault(state):
    """After a fault nothing is sent any more until a restart, not even an exit, whatever the last journaled state says.

    A fault of a thread never reached the journal, and none can be written now, so this is derived for the screen only.
    """
    automatic = replace(state.automatic, auto_paused=True, reasons=('engine_fault', *(code for code in state.automatic.reasons if code != 'engine_fault')))
    return replace(state, stopped=True, reconciled=False, automatic=automatic, issues=tuple(sorted({*state.issues, 'engine_fault'})))


def _ledger_days(engine: 'TradingEngine', order_days: dict) -> int | None:
    """Project average space per order at the last 20 completed sessions' order rate."""
    if engine.journal_nearly_full:
        return 0
    if not order_days:
        return None
    days = [day for day in engine.calendar.days if day < engine.state.trading_day]
    dated = [day for day in order_days.values() if day is not None]
    if len(days) < 20 or not dated or min(dated) > days[-20]:
        return None
    recent = sum(days[-20] <= day <= days[-1] for day in dated)
    if not recent:
        return None
    usage = engine.ledger_usage
    return int((Decimal('0.75') - usage) * len(order_days) * 20 / (usage * recent))


@decimal_operation
def snapshot(engine: 'TradingEngine') -> UiState:
    from quantlab.trading.domain.strategy import is_tmf

    from .auto_strategy_service import auto_strategy_views

    state = _after_fault(engine.state) if engine.storage_failed else engine.state
    verified = _financial_facts_current(engine)
    tracks = {(track.strategy_id, track.version): track for track in state.performance_tracks}
    market_watch = engine.live_market.views() if engine.live_market is not None else ()
    health = {view.instrument_id: view.health.freshness for view in market_watch}
    resolved, blocked = _resolved_instruments(engine, state)
    order_days = _order_trading_days(engine)
    orders_by_strategy = _by_strategy(state.orders, plan=True)
    strategies = tuple(
        _strategy_view(engine, state, s, verified, tracks, order_days, orders_by_strategy.get((s.strategy_id, s.version), ()), resolved, blocked)
        for s in state.strategies
        if s.state != 'DELETED'
    )
    positions, gross_marks = _position_views(engine, state, verified, health)
    markets = _market_views(engine, state)
    performance = _performance_views(engine, state, tracks, gross_marks, orders_by_strategy, _by_strategy(state.positions, plan=False))
    accounts = tuple(
        AccountView(
            ref,
            state.environment,
            Market.STOCK if ref == engine.configuration.stock_account_ref else Market.INDEX_FUTURE,
            state.settings.stock_allocation if ref == engine.configuration.stock_account_ref else state.settings.futures_allocation,
            'LOCAL_READY' if state.environment is Environment.LOCAL else 'EXTERNAL_REQUIRED',
        )
        for ref in engine.gateways
    )
    status = (
        'CLOSED'
        if state.engine_closed
        else 'STOPPED'
        if engine.storage_failed
        else 'WAITING_RECONCILIATION'
        if not state.reconciled
        else 'STOPPED'
        if state.stopped
        else 'RUNNING'
    )
    # Derived, never persisted: it disappears with its cause, so it cannot become an issue nobody can clear.
    codes = sorted({*state.issues, 'journal_failed'}) if engine.journal_nearly_full else state.issues
    issues = tuple(ERROR_TABLE.get(code, ERROR_TABLE['operation_failed']).explanation for code in codes)
    reserved = sum((r.risk for r in engine.reservations()), ZERO)
    daily_loss_room = max(ZERO, Decimal('100000') * state.settings.daily_loss_fraction - max(ZERO, -state.daily_pnl))
    remaining = max(ZERO, daily_loss_room - reserved)
    quote_status = (
        'NO_DATA'
        if not markets or all(m.availability == 'NO_DATA' for m in markets)
        else 'FRESH'
        if all(m.availability == 'FRESH' for m in markets)
        else 'STALE'
    )
    unpriced = {(p.strategy_id, p.strategy_version) for p in positions if p.unrealized_pnl is None}
    strategies = tuple(replace(s, today_pnl=None) if (s.strategy_id, s.version) in unpriced else s for s in strategies)
    unrealized_total = None if not verified or any(p.unrealized_pnl is None for p in positions) else sum((p.unrealized_pnl for p in positions), ZERO)
    fills = [o for o in state.orders if o.filled and (o.fill_count_day is None or o.fill_count_day == state.trading_day)]
    today_fills = None if any(o.daily_fill_count is None for o in fills) else sum(o.daily_fill_count for o in fills)
    account_risks = _account_risk_views(engine, state)
    return UiState(
        environment=state.environment,
        account_ref=state.account_ref,
        engine_state=status,
        policy_label=strategies[-1].policy_label if strategies else 'SWING:3-5',
        allocated_cash=state.settings.stock_allocation + state.settings.futures_allocation,
        daily_pnl=state.daily_pnl if verified else None,
        remaining_risk=remaining if verified else None,
        quote_status=quote_status,
        version=state.version,
        trading_day=state.trading_day.isoformat(),
        stock_sellable_day=stock_sellable_day(engine.calendar, state.trading_day),
        ledger_percent=int(engine.ledger_usage * 100),
        ledger_days=_ledger_days(engine, order_days),
        synthetic_data=state.environment is Environment.LOCAL,
        issues=issues,
        strategies=strategies,
        auto_strategies=auto_strategy_views(state),
        positions=tuple(positions),
        orders=tuple(
            OrderView(
                o.order_id, o.plan.instrument_id, o.plan.side, o.plan.quantity, o.filled, o.plan.unit, o.status.value, o.plan.reduce_only, o.plan.account_ref
            )
            for o in state.orders
        ),
        markets=tuple(markets),
        performance=tuple(performance),
        accounts=accounts,
        events=state.events,
        settings=state.settings,
        cost_version=engine.fees.version,
        risk_version=engine.risk().policy.version,
        quote_revision=engine.quote_count,
        broker_settings=state.broker_settings,
        broker_readiness=state.broker_readiness,
        reconciliation=state.reconciliation,
        reconciliation_verified=state.reconciled,
        financial_facts_verified=verified,
        market_revision=engine.live_market.market_revision if engine.live_market is not None else 0,
        market_watch=market_watch,
        market_health=engine.live_market.overview() if engine.live_market is not None else OverviewMarketSummary(),
        unrealized_pnl=unrealized_total,
        remaining_daily_loss=daily_loss_room if verified else None,
        today_fill_count=today_fills,
        account_risks=tuple(account_risks),
        preflight=state.preflight,
        automatic=_automatic_view(engine, state),
        strategy_products=tuple(
            StrategyProductView(
                spec.instrument_id,
                spec.market,
                (HoldingKind.SWING, HoldingKind.POSITION, HoldingKind.CUSTOM) if spec.market is Market.STOCK else (HoldingKind.INTRADAY, HoldingKind.CUSTOM),
                stock_intraday_optional=spec.market is Market.STOCK,
            )
            for spec in engine.catalog.instruments
            if spec.market is Market.STOCK or is_tmf(spec)
        ),
    )
