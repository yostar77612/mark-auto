"""App-owned SIM capital and durable manual intent; never research authority."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from .manual_contracts import ManualPurpose, ManualScope
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.models import AccountSnapshot, Environment, HoldingKind, HoldingPolicy, Market, OrderPlan, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError

if TYPE_CHECKING:
    from .engine import TradingEngine

ZERO = Decimal('0')
MANUAL_PREFIX = 'manual-sim-'
CAPACITY_SOURCE = 'APP_VIRTUAL_SIMULATION'
# A marketable manual limit may not sit further than this fraction beyond the opposite quote.
MANUAL_MAX_PRICE_DEVIATION = Decimal('0.01')


@dataclass(frozen=True)
class ManualBook:
    book_id: str
    account_ref: str
    capital: Decimal
    opening_day: date
    halted: bool = False
    reasons: tuple[str, ...] = ()
    test_status: str = 'UNTESTED'
    test_reason: str = ''
    source: str = CAPACITY_SOURCE
    market: Market | None = None


@dataclass(frozen=True)
class ManualRequest:
    scope: ManualScope
    request_id: str
    operation: str
    form_hash: str
    purpose: ManualPurpose = ManualPurpose.MANUAL
    plan: OrderPlan | None = None
    policy: HoldingPolicy = HoldingPolicy(HoldingKind.CUSTOM, 0, 0)
    order_id: str = ''
    price: Decimal | None = None
    status: str = 'PENDING'
    outcome_known: bool = False
    reason: str = ''


@dataclass(frozen=True)
class ManualReceivable:
    account_ref: str
    event_id: str
    amount: Decimal
    available_on: date
    source: str = 'APP_VIRTUAL_STOCK_SALE_CONSERVATIVE_T_PLUS_2'


@dataclass(frozen=True)
class ManualAcquisition:
    lot_id: str
    event_id: str
    quantity: int
    available_on: date
    source: str = 'APP_OWNED_CASH_FILL_CONSERVATIVE_T_PLUS_2'


@dataclass(frozen=True)
class ManualRiskCapacity(AccountSnapshot):
    """Internal RiskService input; never a broker/account-view financial fact."""

    source: str = CAPACITY_SOURCE


def book_for(engine: 'TradingEngine', account_ref: str) -> ManualBook | None:
    return next((book for book in engine.state.manual_books if book.account_ref == account_ref), None)


def manual_market(engine: 'TradingEngine', account_ref: str) -> Market:
    book = book_for(engine, account_ref)
    if book is not None and book.market is not None:
        return book.market
    cached = getattr(engine, 'manual_markets', {})
    if account_ref in cached:
        return cached[account_ref]
    markets = engine.gateways[account_ref].inspect(account_ref).markets
    if len(markets) != 1 or next(iter(markets)) not in (Market.STOCK, Market.INDEX_FUTURE):
        raise DomainError('capability_missing', 'one explicit market per native account required')
    return next(iter(markets))


def manual_allocations_valid(engine: 'TradingEngine') -> bool:
    books = engine.state.manual_books
    stock = sum((book.capital for book in books if manual_market(engine, book.account_ref) is Market.STOCK), ZERO)
    futures = sum((book.capital for book in books if manual_market(engine, book.account_ref) is Market.INDEX_FUTURE), ZERO)
    return (
        stock <= engine.state.settings.stock_allocation
        and futures <= engine.state.settings.futures_allocation
        and stock + futures <= engine.risk().policy.total_budget
    )


def request_for(engine: 'TradingEngine', request_id: str) -> ManualRequest | None:
    return next((request for request in engine.state.manual_requests if request.request_id == request_id), None)


def manual_plan_request(engine: 'TradingEngine', plan: OrderPlan, key: str) -> ManualRequest | None:
    request = request_for(engine, key)
    if request is None or request.operation != 'SUBMIT' or request.plan is None:
        return None
    if request.plan != plan or request.scope.account_ref != plan.account_ref or request.scope.environment is not plan.environment:
        raise DomainError('state_conflict', 'durable manual intent economics changed')
    if plan.reduce_only and plan.exit_lot_id and not plan.strategy_id.startswith(MANUAL_PREFIX):
        lot = next((row for row in engine.state.positions if row.lot_id == plan.exit_lot_id), None)
        if (
            lot is None
            or lot.origin != 'MANAGED'
            or plan.environment is not Environment.BROKER_SIMULATION
            or (lot.account_ref, lot.instrument_id, lot.strategy_id, lot.strategy_version, lot.policy)
            != (plan.account_ref, plan.instrument_id, plan.strategy_id, plan.strategy_version, request.policy)
            or plan.side is lot.direction
            or plan.quantity != lot.quantity
            or not engine.state.automatic.auto_paused
        ):
            raise DomainError('state_conflict')
        return None
    return request


def manual_policy() -> HoldingPolicy:
    # A manual risk estimate is not an automatic stop or a deployed strategy.
    return HoldingPolicy(HoldingKind.CUSTOM, 0, 0)


def diagnostic_passed(engine: 'TradingEngine', generation: str) -> bool:
    for request in engine.state.manual_requests:
        if (
            request.operation == 'SUBMIT'
            and request.purpose is ManualPurpose.DIAGNOSTIC_TMF
            and request.scope.connection_generation == generation
            and request.outcome_known
            and request.status == 'CANCELED'
        ):
            order = next((row for row in engine.state.orders if row.order_id == request.order_id), None)
            if order is not None and order.broker_ref and order.status is OrderStatus.CANCELED and order.filled == 0:
                return True
    return False


def manual_net_pnl(engine: 'TradingEngine', book: ManualBook) -> Decimal:
    lots = tuple(lot for lot in engine.state.positions if lot.strategy_id == book.book_id)
    entry_costs = sum((order.costs for order in engine.state.orders if order.plan.strategy_id == book.book_id and not order.plan.reduce_only), ZERO)
    result = sum((lot.realized_pnl for lot in lots), ZERO) - entry_costs
    for lot in lots:
        if lot.quantity:
            quote = engine.quotes.get(lot.instrument_id)
            if (
                quote is None
                or quote.quality != 'VERIFIED'
                or not 0 <= (engine.clock.now() - quote.source_at).total_seconds() <= 30
                or not 0 <= (engine.clock.now() - quote.received_at).total_seconds() <= 30
            ):
                raise DomainError('stale_quote')
            spec = engine.catalog.resolve(lot.instrument_id)
            result += (quote.last - lot.entry_price) * lot.quantity * spec.multiplier * (1 if lot.direction is Side.BUY else -1)
    return result


def manual_day_ready(engine: 'TradingEngine', book: ManualBook) -> bool:
    """An old shared book needs committed exact closes, never a new opening seed."""
    if book.opening_day == engine.state.trading_day:
        return True
    if (
        engine.configuration.environment is not Environment.BROKER_SIMULATION
        or book.source != CAPACITY_SOURCE
        or not any(row.parameters is not None for row in engine.state.strategies)
    ):
        return False
    if getattr(engine, 'rollover_pending', False):
        return False
    from .rollover_witness import engine_ledger_id, engine_witnesses
    from .sessions import DailyBaselineEvidence, resolve_session, validate_baseline
    from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
    from quantlab.trading.domain.strategy import is_index_future_contract

    evidence = engine.state.automatic_daily_evidence
    if not isinstance(evidence, DailyBaselineEvidence):
        return False
    try:
        calendar = automatic_day_calendar(
            engine.calendar, tuple(spec for spec in engine.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
        )
        context = resolve_session(calendar, engine.clock.now())
        if context.trade_date != engine.state.trading_day:
            return False
        # This field is written only after trusted provider validation. Its
        # source must still agree with every committed per-account baseline.
        validate_baseline(
            evidence,
            environment=engine.configuration.environment,
            account_refs=tuple(engine.gateways),
            calendar=calendar,
            fees=engine.fees,
            now=engine.clock.now(),
            trade_date=context.trade_date,
            trusted_sources=frozenset((evidence.source_id,)),
            base_calendar=engine.calendar,
            catalog=engine.catalog,
            ledger_id=engine_ledger_id(engine),
            rollover_witnesses=engine_witnesses(engine),
            fee_timeline=getattr(engine, 'fee_timeline', None),
            mxf_fee_per_contract=getattr(engine, 'mxf_fee_per_contract', None),
        )
        splits = evidence.account_previous_close
        if not splits and len(evidence.account_refs) == 1:
            splits = ((evidence.account_refs[0], evidence.previous_close_total_pnl),)
        expected = {reference: (evidence.source_id, value) for reference, value in splits}
        if tuple(sorted(expected)) != tuple(sorted(engine.gateways)):
            return False
        actual = tuple(row for row in engine.state.account_daily_baselines if row.trade_date == context.trade_date and row.account_ref in expected)
        return len(actual) == len(expected) and {row.account_ref: (row.source_id, row.previous_close_pnl) for row in actual} == expected
    except DomainError:
        return False


@decimal_operation
def manual_daily_pnl(engine: 'TradingEngine', book: ManualBook) -> Decimal:
    """Shared accounts use their dated net mark; pure manual retains its history."""
    shared = book.source == CAPACITY_SOURCE and any(row.parameters is not None for row in engine.state.strategies)
    if not shared:
        return manual_net_pnl(engine, book)
    if not manual_day_ready(engine, book):
        raise DomainError('manual_day_baseline_required')
    baseline = tuple(row for row in engine.state.account_daily_baselines if row.account_ref == book.account_ref and row.trade_date == engine.state.trading_day)
    if len(baseline) != 1:
        raise DomainError('manual_day_baseline_required')
    from .account_risk import platform_account_net_mark

    return platform_account_net_mark(engine, book.account_ref) - baseline[0].previous_close_pnl


def manual_loss_hit(daily_marks, total_budget, loss_fraction):
    """The existing account-wide manual loss threshold; marks must cover every book."""
    return -sum(daily_marks, ZERO) >= total_budget * loss_fraction


def halt_manual_state(state, reason):
    """Pure side of the existing manual new-risk halt; no authorization is restored."""
    books = tuple(replace(book, halted=True, reasons=tuple(sorted(set((*book.reasons, reason))))) for book in state.manual_books)
    return replace(state, manual_books=books, stopped=True)


def manual_loss_after_correction(engine, total_budget):
    """Close the same latch as adopt, but only when every existing book has a known mark."""
    state = engine.state
    if not state.manual_books:
        return state
    try:
        marks = tuple(manual_daily_pnl(engine, book) for book in state.manual_books)
    except DomainError as exc:
        if exc.code not in ('manual_day_baseline_required', 'stale_quote'):
            raise
        return state  # Never synthesize a mark merely to decide a loss threshold.
    if not manual_loss_hit(marks, total_budget, state.settings.daily_loss_fraction):
        return state
    locks = state.daily_locks if state.trading_day in state.daily_locks else (*state.daily_locks, state.trading_day)
    return halt_manual_state(replace(state, daily_locks=locks), 'risk_rejected')


def release_manual_day_wait(engine: 'TradingEngine') -> None:
    """Writer-held transition: remove only a proved day wait, without resuming."""
    from dataclasses import replace

    state = engine.state
    books = tuple(
        replace(
            book,
            reasons=tuple(reason for reason in book.reasons if reason != 'manual_day_baseline_required'),
            halted=book.halted and any(reason != 'manual_day_baseline_required' for reason in book.reasons),
        )
        if 'manual_day_baseline_required' in book.reasons and manual_day_ready(engine, book)
        else book
        for book in state.manual_books
    )
    issues = state.issues
    if books and all(manual_day_ready(engine, book) for book in books):
        issues = tuple(reason for reason in issues if reason != 'manual_day_baseline_required')
    proposed = replace(state, manual_books=books, issues=issues)
    if proposed != state:
        engine._persist('manual_day_wait_proved', proposed)


def manual_capacity(engine: 'TradingEngine', book: ManualBook) -> ManualRiskCapacity:
    lots = tuple(lot for lot in engine.state.positions if lot.strategy_id == book.book_id)
    entry_costs = sum((order.costs for order in engine.state.orders if order.plan.strategy_id == book.book_id and not order.plan.reduce_only), ZERO)
    realized = sum((lot.realized_pnl for lot in lots), ZERO) - entry_costs
    owned = ZERO
    for lot in lots:
        if lot.quantity:
            spec = engine.catalog.resolve(lot.instrument_id)
            if spec.market is Market.STOCK:
                owned += lot.entry_price * lot.quantity
            else:
                if spec.margin is None:
                    raise DomainError('instrument_unresolved', 'verified futures margin required')
                owned += spec.margin * lot.quantity
    cash = max(ZERO, book.capital + realized)
    unsettled = sum(
        (row.amount for row in engine.state.manual_receivables if row.account_ref == book.account_ref and row.available_on > engine.state.trading_day), ZERO
    )
    return ManualRiskCapacity(
        book.account_ref,
        Environment.BROKER_SIMULATION,
        max(ZERO, book.capital + manual_net_pnl(engine, book)),
        book.capital,
        cash,
        cash,
        unsettled,
        owned,
        engine.clock.now(),
        engine.state.version,
    )


def stock_sellable_day(calendar, day):
    try:
        return calendar.advance(day, 2).isoformat()
    except DomainError:
        return ''


def lot_sellable_day(engine, state, lot):
    if engine.catalog.resolve(lot.instrument_id).market is not Market.STOCK:
        return ''
    if lot.policy.kind is HoldingKind.INTRADAY:
        record = next((row for row in state.strategies if (row.strategy_id, row.version) == (lot.strategy_id, lot.strategy_version)), None)
        params = record.parameters if record else None
        if params and params.stock_intraday_enabled and params.stock_intraday_confirmed and engine._strategy_capability(record).day_trade:
            return ''
    days = sorted(row.available_on for row in state.manual_acquisitions if row.lot_id == lot.lot_id)
    if days:
        return next((day for day in days if day > state.trading_day), days[-1]).isoformat()
    return stock_sellable_day(engine.calendar, lot.entry_trade_date)


def manual_stock_availability(engine: 'TradingEngine'):
    positions = []
    books = {book.book_id for book in engine.state.manual_books}
    shared_accounts = {book.account_ref for book in engine.state.manual_books}
    for lot in engine.state.positions:
        if (lot.strategy_id not in books and lot.account_ref not in shared_accounts) or engine.catalog.resolve(lot.instrument_id).market is not Market.STOCK:
            positions.append(lot)
            continue
        entry = next((order for order in engine.state.orders if order.order_id == lot.lot_id), None)
        matured = sum(row.quantity for row in engine.state.manual_acquisitions if row.lot_id == lot.lot_id and row.available_on <= engine.state.trading_day)
        eligible = min(lot.quantity, max(0, matured - entry.released_quantity)) if entry and lot.direction is Side.BUY else 0
        record = next((row for row in engine.state.strategies if (row.strategy_id, row.version) == (lot.strategy_id, lot.strategy_version)), None)
        if record is not None and record.parameters is not None and record.policy.kind is HoldingKind.INTRADAY:
            capability = engine._strategy_capability(record)
            if record.parameters.stock_intraday_enabled and record.parameters.stock_intraday_confirmed and capability.day_trade:
                eligible = lot.quantity
        # Pending owned exits are subtracted once by the existing ExitCoordinator.
        # This is a conservative app-owned availability, not a broker free-share
        # field or permission to sell external/pledged/same-day inventory.
        from dataclasses import replace

        positions.append(replace(lot, sellable_quantity=eligible))
    return tuple(positions)


def assert_manual_plan(engine: 'TradingEngine', request: ManualRequest, plan: OrderPlan) -> ManualBook:
    book = book_for(engine, plan.account_ref)
    if engine.configuration.environment is not Environment.BROKER_SIMULATION or book is None or plan.strategy_id != book.book_id:
        raise DomainError('capability_missing', 'confirmed simulation manual book required')
    validator = getattr(engine, 'manual_scope_validator', None)
    if not callable(validator):
        raise DomainError('capability_missing', 'accepted session scope required')
    validator(request.scope)
    observations = getattr(engine, 'manual_observations', {})
    if set(observations) != set(engine.gateways) or any(not 0 <= (engine.clock.now() - row.as_of).total_seconds() <= 30 for row in observations.values()):
        raise DomainError('manual_account_observation_required')
    if not plan.reduce_only:
        if not manual_allocations_valid(engine):
            raise DomainError('manual_allocation_exceeds_settings')
        if book.halted or engine.state.stopped or not engine.state.reconciled:
            raise DomainError('risk_rejected', 'manual new risk is stopped')
        if not manual_day_ready(engine, book):
            raise DomainError('manual_day_baseline_required')
        if not diagnostic_passed(engine, request.scope.connection_generation) and request.purpose is not ManualPurpose.DIAGNOSTIC_TMF:
            raise DomainError('manual_futures_test_required' if manual_market(engine, plan.account_ref) is Market.STOCK else 'manual_test_required')
    return book


def manual_risk_context(engine: 'TradingEngine', request: ManualRequest, plan: OrderPlan):
    assert_manual_plan(engine, request, plan)
    shared = any(row.parameters is not None for row in engine.state.strategies)
    if shared:
        from .automatic_capacity import automatic_daily_pnl, shared_sim_allocations

        accounts = shared_sim_allocations(engine)
    else:
        accounts = tuple(manual_capacity(engine, current) for current in engine.state.manual_books)
    account = next(row for row in accounts if row.account_ref == plan.account_ref)
    capability = engine.gateways[plan.account_ref].inspect(plan.account_ref)
    # This is the app's explicitly authorized SIM attempt policy. It is not a
    # claim that a signed account or login proves trading-key permission.
    if capability.environment is not Environment.BROKER_SIMULATION or not capability.can_trade:
        raise DomainError('capability_missing')
    pnl = automatic_daily_pnl(engine) if shared else sum((manual_net_pnl(engine, current) for current in engine.state.manual_books), ZERO)
    return account, accounts, capability, pnl
