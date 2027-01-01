"""In-memory ledger amendment. No gateway, journal or order execution calls."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar, calendar_for_instrument
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.models import Environment, Market, OrderPlan, OrderStatus, Quote, Reservation, Side
from quantlab.trading.domain.risk import AccountDailyBaseline
from quantlab.trading.domain.validation import DomainError

from .account_risk import account_limit_state
from .automatic_state import pause
from .codec import dumps
from .daily_closes import SOURCE_ID, _supported, sealed_close_evidence
from .events import fill_state
from .manual_book import CAPACITY_SOURCE, manual_loss_after_correction
from .ledger_correction_evidence import PriceSource
from .ledger_correction_projection import _prior_closes, require_correction_projection
from .rollover_witness import engine_ledger_id, engine_witnesses
from .state import LocalOrder

GAP = 'account_daily_baseline_required'
ZERO = Decimal(0)


@dataclass(frozen=True)
class _CorrectionFill:
    event_id: str
    broker_order_ref: str
    status: OrderStatus
    cumulative_quantity: int
    last_fill_quantity: int
    last_fill_price: Decimal
    occurred_at: datetime
    sequence: int = 0


def _correction_markets(engine, refs):
    markets = {}
    cached = getattr(engine, 'manual_markets', {})
    for ref in refs:
        books = tuple(row for row in engine.state.manual_books if row.account_ref == ref)
        market = books[0].market if len(books) == 1 and books[0].market is not None else cached.get(ref)
        if market in (Market.STOCK, Market.INDEX_FUTURE):
            markets[ref] = market
    return markets


def _prepare(engine, before, calendar, calendars, now):
    prior = _prior_closes(
        before,
        engine.catalog,
        engine.fees,
        calendar,
        calendars,
        now,
        base_calendar=engine.calendar,
        account_markets=_correction_markets(engine, calendars),
        ledger_id=engine_ledger_id(engine),
        rollover_witnesses=engine_witnesses(engine),
        fee_timeline=getattr(engine, 'fee_timeline', None),
        mxf_fee_per_contract=getattr(engine, 'mxf_fee_per_contract', None),
    )
    if not prior:
        return before, False
    evidence = sealed_close_evidence(engine, before.trading_day, calendar, tuple(calendars), calendars.__getitem__)
    rows = {row.account_ref: row for row in before.account_daily_baselines}
    for ref, pnl in evidence.account_previous_close:
        rows[ref] = AccountDailyBaseline(ref, before.trading_day, pnl, SOURCE_ID)
    return replace(
        before,
        account_daily_baselines=tuple(rows.values()),
        automatic_daily_evidence=evidence,
        daily_account_closes=tuple(replace(row, consumed_on=before.trading_day) if row in prior else row for row in before.daily_account_closes),
        issues=tuple(code for code in before.issues if code != GAP),
    ), True


def _rows(decision):
    if decision.evidence.observed:
        for claim in decision.evidence.observed:
            raw = claim.order
            yield claim.lot_id, raw.quantity, raw.filled, raw.status, raw.broker_ref, claim.limit_price, claim.average_price, PriceSource.OBSERVED
    else:
        price = decision.owner_price
        if price is None:
            raise DomainError('reconciliation_required', 'explicit price required')
        for row in decision.evidence.reductions:
            yield row.lot_id, row.quantity, row.quantity, OrderStatus.FILLED, '', price.price, price.price, price.source


@decimal_operation
def reduce_correction(engine, state, decision, account_calendar):
    now = decision.decision_at
    settles_on = account_calendar.advance(state.trading_day, 2) if decision.evidence.instrument.market is Market.STOCK else None
    for lot_id, quantity, filled, status, broker_ref, limit, average, source in _rows(decision):
        lot = next(row for row in state.positions if row.lot_id == lot_id)
        entry = next(row for row in state.orders if row.order_id == lot_id)
        uid = uuid4().hex
        plan = OrderPlan(
            uid,
            lot.account_ref,
            state.environment,
            lot.instrument_id,
            lot.strategy_id,
            lot.strategy_version,
            Side.SELL if lot.direction is Side.BUY else Side.BUY,
            quantity,
            entry.plan.unit,
            limit,
            dict(state.protection_stops).get(lot_id, entry.plan.stop_price),
            True,
            now,
            now + timedelta(seconds=1),
            state.version,
            lot_id,
        )
        reservation = Reservation(uid, lot.account_ref, lot.instrument_id, entry.reservation.group, ZERO, ZERO, 0, status)
        key = f'owner-correction:{source.value}:{uid}'
        order = LocalOrder(uid, key, sha256(dumps(plan).encode()).hexdigest(), plan, lot.policy, reservation, status)
        event = _CorrectionFill(uid, broker_ref, status, filled, filled, average, now)
        state = fill_state(
            engine, replace(state, orders=(*state.orders, order)), order, event, reconciled=True, previous=None, correction_settles_on=settles_on
        )
    return replace(state, automatic=pause(state.automatic, 'owner_ledger_correction'), stopped=True, reconciled=False)


def _correction_calendar(engine, ref):
    # Old books may have no persisted market. Use only an already-observed
    # capability; manual_market's gateway fallback is forbidden in this reducer.
    books = tuple(row for row in engine.state.manual_books if row.account_ref == ref)
    if len(books) != 1 or books[0].source != CAPACITY_SOURCE:
        raise DomainError('manual_book_not_enabled')
    market = books[0].market or getattr(engine, 'manual_markets', {}).get(ref)
    if market not in (Market.STOCK, Market.INDEX_FUTURE):
        raise DomainError('capability_missing', 'verified account market missing from ledger or capability cache')
    return automatic_day_calendar(engine.calendar, _supported(engine, market))


@lru_cache(maxsize=64)
def correction_evidence_calendar(base, spec):
    """Only verified product DAY hours and explicitly supplied futures NIGHT sessions.

    A generic ledger DAY may start at 09:00 or close later than an expiring
    contract. Neither the generic hours nor the civil date proves attribution.
    A stock must never inherit the futures NIGHT of a shared deployment.
    """
    day = calendar_for_instrument(base, spec)
    if spec.market is not Market.INDEX_FUTURE:
        return day
    verified_days = frozenset(day.days)
    nights = tuple(row for row in base.sessions if row.kind == 'NIGHT' and row.trade_date in verified_days)
    if not nights:
        return day
    # Include the exact verified NIGHT ranges in this transient identity.
    digest = sha256(dumps((day.version, base.calendar_id, base.version, base.source)).encode())
    for row in nights:
        digest.update(dumps((row.trade_date, row.opens_at, row.closes_at)).encode())
    sessions = tuple(sorted((*day.sessions, *nights), key=lambda row: row.opens_at))
    return TradingCalendar(day.calendar_id, 'correction:' + digest.hexdigest(), 'VERIFIED_PRODUCT_DAY_AND_EXPLICIT_BASE_NIGHT', sessions)


@decimal_operation
def propose_correction(engine, decision, read):
    """Return a fully checked value. Only the controller may publish it."""
    from .research_model_execution import research_model_limit_state
    from .workflows import _risk_mark

    before = engine.state
    calendar = automatic_day_calendar(engine.calendar, _supported(engine))
    refs = tuple(sorted(engine.gateways))
    calendars = {ref: _correction_calendar(engine, ref) for ref in refs}
    if decision.account_ref not in calendars:
        raise DomainError('reconciliation_required', 'correction account missing')
    # This valuation view deliberately has no gateway, authority, storage,
    # journal or lock. Every operation below is local to this candidate.
    markets = _correction_markets(engine, refs)
    ledger_id = engine_ledger_id(engine)
    witnesses = engine_witnesses(engine)
    view = SimpleNamespace(
        state=before,
        configuration=engine.configuration,
        calendar=engine.calendar,
        catalog=engine.catalog,
        manual_markets=markets,
        rollover_ledger_id=ledger_id,
        rollover_witnesses=witnesses,
        clock=SimpleNamespace(now=lambda: decision.decision_at),
        # A recent timestamp alone cannot turn a delayed/unverified price into
        # today's PnL. Missing valuations retain the prior mark and stop.
        quotes={
            key: quote
            for key, quote in engine.quotes.items()
            if isinstance(quote, Quote)
            and quote.instrument_id == key
            and quote.quality == 'VERIFIED'
            and timedelta(0) <= decision.decision_at - quote.source_at <= timedelta(seconds=30)
            and timedelta(0) <= decision.decision_at - quote.received_at <= timedelta(seconds=30)
        },
        fees=engine.fees,
        mxf_fee_per_contract=engine.mxf_fee_per_contract,
        fee_timeline=getattr(engine, 'fee_timeline', None),
    )
    prepared, baseline = _prepare(view, before, calendar, calendars, decision.decision_at)
    state = reduce_correction(view, prepared, decision, calendars[decision.account_ref])
    if not baseline:
        state = replace(state, issues=tuple(sorted(set((*state.issues, GAP)))))
    view.state = state
    view.state = account_limit_state(view)
    try:
        marker = _risk_mark(view)
    except DomainError as exc:
        if exc.code != 'stale_quote':
            raise
        view.state = replace(view.state, issues=tuple(sorted(set((*view.state.issues, exc.code)))))
    else:
        if marker is not None:
            marked, _ = marker
            view.state = replace(view.state, daily_pnl=marked.daily_pnl, daily_locks=marked.daily_locks)
    # Manual marks iterate configured account IDs only (the ledger view
    # supplies no gateway objects or broker capability).
    budget = engine.risk().policy.total_budget
    manual = SimpleNamespace(**vars(view), gateways=refs)
    view.state = manual_loss_after_correction(manual, budget)
    _, proposed = research_model_limit_state(view)
    require_correction_projection(
        before,
        prepared,
        proposed,
        decision,
        catalog=engine.catalog,
        fees=engine.fees,
        calendar=calendar,
        account_refs=refs,
        account_calendars=tuple(calendars.items()),
        entry_proofs=read.entries,
        entry_calendar=correction_evidence_calendar(engine.calendar, decision.evidence.instrument),
        entry_observed_at=read.receipt.orders_at,
        risk_quotes=view.quotes,
        manual_budget=budget,
        valuation_calendar=engine.calendar,
        mxf_fee_per_contract=engine.mxf_fee_per_contract,
        base_calendar=engine.calendar,
        account_markets=markets,
        ledger_id=ledger_id,
        rollover_witnesses=witnesses,
        fee_timeline=getattr(engine, 'fee_timeline', None),
    )
    return proposed


def propose_scoped_correction(engine, selected_state, decision, read, *, context):
    """Recheck the authenticated reader scope without changing the journal's primary account.

    The controller supplies its actual, lock-proved ServerContext, not a scope
    inferred from a lot or a caller-supplied account. The ordinary projection
    still verifies its strict single-account identity on this ephemeral view.
    """
    from .ledger_correction_survey import CorrectionDecision, ReadReceipt, ServerContext, _finite_account, require_distinct_ledger_ids

    original = engine.state
    if not isinstance(context, ServerContext) or not isinstance(decision, CorrectionDecision) or not isinstance(read.receipt, ReadReceipt):
        raise DomainError('reconciliation_required', 'authenticated correction context and complete read required')
    ref = decision.account_ref
    spec = decision.evidence.instrument
    require_distinct_ledger_ids(original)
    if (
        type(selected_state) is not type(original)
        or context.state is not selected_state
        or selected_state.account_ref != ref
        or selected_state != replace(original, account_ref=ref)
        or original.version != decision.version
        or ref != context.scope.account_ref
        or ref not in engine.gateways
        or original.environment is not engine.configuration.environment
        or original.environment is not Environment.BROKER_SIMULATION
        or context.instruments != engine.catalog.instruments
        or engine.catalog.resolve(spec.instrument_id) != spec
    ):
        raise DomainError('reconciliation_required', 'selected journal view or target account changed')
    calendar = correction_evidence_calendar(engine.calendar, spec)
    books = tuple(row for row in original.manual_books if row.account_ref == ref)
    if (
        len(books) != 1
        or books[0].source != CAPACITY_SOURCE
        or (books[0].market or getattr(engine, 'manual_markets', {}).get(ref)) is not spec.market
        or context.calendar != calendar
        or context.session != calendar.day_session(original.trading_day)
        or _finite_account(context, read.receipt, spec.instrument_id, decision.decision_at) != decision.evidence
    ):
        raise DomainError('reconciliation_required', 'immutable target, calendar or scoped observation changed')
    # Pass only verified account names and previously observed market metadata;
    # this object cannot obtain credentials, query a gateway, persist, or trade.
    policy = engine.risk().policy
    view = SimpleNamespace(
        state=selected_state,
        gateways=tuple(engine.gateways),
        manual_markets=dict(getattr(engine, 'manual_markets', {})),
        rollover_ledger_id=engine_ledger_id(engine),
        rollover_witnesses=engine_witnesses(engine),
        risk=lambda: SimpleNamespace(policy=policy),
        calendar=engine.calendar,
        configuration=engine.configuration,
        clock=engine.clock,
        catalog=engine.catalog,
        quotes=engine.quotes,
        fees=engine.fees,
        mxf_fee_per_contract=engine.mxf_fee_per_contract,
        fee_timeline=getattr(engine, 'fee_timeline', None),
    )
    candidate = propose_correction(view, decision, read)
    restored = replace(candidate, account_ref=original.account_ref)

    # Known shared baselines and loss latches are independently verified by
    # the projection. They do not confer any ownership of another account's
    # lots, orders, proceeds or acquisitions.
    def others(state):
        return (
            tuple(row for row in state.positions if row.account_ref != ref),
            tuple(row for row in state.orders if row.plan.account_ref != ref),
            tuple(row for row in state.manual_receivables if row.account_ref != ref),
            state.manual_acquisitions,
        )

    if candidate.account_ref != ref or others(restored) != others(original):
        raise DomainError('reconciliation_required', 'correction crossed economic account scope')
    return restored
