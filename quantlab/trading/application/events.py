"""Monotone broker event reduction and explicit reconciliation of unknown work."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from hashlib import sha256

from .codec import dumps

from .execution import check_event, unknown_submissions
from .state import ACTIVE, EventCursor, replace_order
from .reconciliation_views import differences
from .reconciliation_state import confirmed_availability
from quantlab.trading.domain.models import Environment, Market, OrderStatus, PositionLot, Side
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.validation import DomainError, aware
from quantlab.trading.ports.contracts import OrderEvent, RemoteSnapshot

if TYPE_CHECKING:
    from .engine import TradingEngine

ZERO = Decimal('0')


def cursor(engine: 'TradingEngine', account: str) -> int:
    return next((c.sequence for c in engine.state.cursors if c.account_ref == account), 0)


def with_cursor(state, account: str, sequence: int):
    cursors = tuple(c for c in state.cursors if c.account_ref != account) + (EventCursor(account, sequence),)
    return replace(state, cursors=cursors)


@decimal_operation
def apply_event(engine: 'TradingEngine', event: OrderEvent, *, reconciled: bool = False) -> None:
    order = check_event(engine.state, event)
    if order is None:
        return
    account = order.plan.account_ref
    previous = cursor(engine, account)
    if not reconciled and event.sequence != previous + 1:
        raise DomainError('reconciliation_required', 'broker sequence gap')
    state = fill_state(engine, engine.state, order, event, reconciled=reconciled, previous=previous)
    if order.status is OrderStatus.SUBMITTING and event.status is OrderStatus.UNKNOWN:
        state = unknown_submissions(state, (order,))
    engine._persist('broker_event_' + event.status.value.lower(), state)


@decimal_operation
def fill_state(engine, state, order, event, *, reconciled, previous, correction_settles_on=None):
    """Compute economics without persistence. Owner evidence never advances a broker cursor."""
    account = order.plan.account_ref
    delta = event.cumulative_quantity - order.filled
    if delta and (event.last_fill_quantity != delta or event.last_fill_price <= 0):
        raise DomainError('reconciliation_required', 'fill economics incomplete')
    positions = list(state.positions)
    spec = engine.catalog.resolve(order.plan.instrument_id)
    record = next((s for s in state.strategies if (s.strategy_id, s.version) == (order.plan.strategy_id, order.plan.strategy_version)), None)
    if record is not None and record.parameters is not None:
        from quantlab.trading.domain.strategy import effective_strategy_spec

        spec = effective_strategy_spec(spec)
    cumulative_average = (order.average_price * order.filled + event.last_fill_price * delta) / event.cumulative_quantity if event.cumulative_quantity else ZERO
    mxf_fee = engine.mxf_fee_per_contract
    fee = (
        engine.fees.incremental_transaction(spec, order.plan.side, cumulative_average, event.cumulative_quantity, order.costs, mxf_fee_per_contract=mxf_fee)
        if delta
        else ZERO
    )
    realized = ZERO
    if delta:
        if order.plan.reduce_only:
            index = next((i for i, p in enumerate(positions) if p.lot_id == order.plan.exit_lot_id), None)
            if index is None or delta > positions[index].quantity:
                raise DomainError('reconciliation_required', 'exit fill exceeds owned lot')
            lot = positions[index]
            realized = (event.last_fill_price - lot.entry_price) * delta * spec.multiplier * (1 if lot.direction is Side.BUY else -1)
            positions[index] = replace(
                lot, quantity=lot.quantity - delta, sellable_quantity=max(0, lot.sellable_quantity - delta), realized_pnl=lot.realized_pnl + realized - fee
            )
            entry = next(o for o in state.orders if o.order_id == lot.lot_id)
            remaining = max(0, entry.reservation.quantity - delta)
            stop = dict(state.protection_stops).get(lot.lot_id, entry.plan.stop_price)
            risk = engine.fees.loss_at_stop(spec, lot.entry_price, stop, remaining, lot.direction, mxf_fee_per_contract=mxf_fee) if remaining else ZERO
            entry = replace(entry, released_quantity=entry.released_quantity + delta, reservation=replace(entry.reservation, quantity=remaining, risk=risk))
            state = replace_order(state, entry)
        else:
            index = next((i for i, p in enumerate(positions) if p.lot_id == order.order_id), None)
            capability = engine.gateways[account].inspect(account)
            sellable = delta if spec.market is not Market.STOCK or capability.day_trade else 0
            if index is None:
                positions.append(
                    PositionLot(
                        order.order_id,
                        account,
                        spec.instrument_id,
                        order.plan.strategy_id,
                        order.plan.strategy_version,
                        order.policy,
                        delta,
                        event.last_fill_price,
                        state.trading_day,
                        sellable,
                        direction=order.plan.side,
                    )
                )
            else:
                lot = positions[index]
                average = (lot.entry_price * lot.quantity + event.last_fill_price * delta) / (lot.quantity + delta)
                positions[index] = replace(lot, quantity=lot.quantity + delta, entry_price=average, sellable_quantity=lot.sellable_quantity + sellable)
    average = (order.average_price * order.filled + event.last_fill_price * delta) / event.cumulative_quantity if event.cumulative_quantity else ZERO
    reservation = order.reservation
    # Broker cash/margin already accounts for filled quantity. Pending cash and
    # owned risk have different lifetimes; do not double reserve filled cash.
    terminal_ack = delta == 0 and event.status is order.status and order.status.value in ('FILLED', 'CANCELED', 'REJECTED')
    if not order.plan.reduce_only and not terminal_ack:
        pending = order.plan.quantity - event.cumulative_quantity if event.status in ACTIVE else 0
        total_open = event.cumulative_quantity + pending
        closed = order.released_quantity
        total_open = max(0, total_open - closed)
        required_risk = (
            engine.fees.loss_at_stop(spec, order.plan.limit_price, order.plan.stop_price, total_open, mxf_fee_per_contract=mxf_fee) if total_open else ZERO
        )
        pending_cash = engine.fees.entry_cash(spec, order.plan.limit_price, pending, order.plan.side, mxf_fee_per_contract=mxf_fee) if pending else ZERO
        reservation = replace(reservation, quantity=total_open, cash=pending_cash, risk=required_risk, status=event.status)
    fill_day, fill_count = order.fill_count_day, order.daily_fill_count
    if delta:
        fill_day = next((s.trade_date for s in engine.calendar.sessions if s.opens_at <= event.occurred_at <= s.closes_at), None)
        # Reconciled cumulative deltas do not prove how many executions occurred.
        if reconciled or fill_day is None:
            fill_count = None
        elif order.fill_count_day == fill_day:
            fill_count = None if fill_count is None else fill_count + 1
        else:
            fill_count = 1 if not order.filled or order.fill_count_day is not None else None
    order = replace(
        order,
        status=event.status,
        filled=event.cumulative_quantity,
        average_price=average,
        broker_ref=event.broker_order_ref,
        event_sequence=event.sequence,
        reservation=reservation,
        costs=order.costs + fee,
        fill_count_day=fill_day,
        daily_fill_count=fill_count,
    )
    state = replace_order(state, order)
    event_key = f'{account}:{event.event_id}'
    state = replace(
        state,
        positions=tuple(positions),
        costs=state.costs + fee,
        realized_pnl=state.realized_pnl + realized - fee,
    )
    if previous is not None:
        state = replace(
            state,
            event_ids=(*state.event_ids, event_key),
            event_hashes=(*state.event_hashes, (event_key, sha256(dumps(event).encode()).hexdigest())),
        )
        state = with_cursor(state, account, max(previous, event.sequence))
    if delta and spec.market is Market.STOCK and any(book.account_ref == order.plan.account_ref for book in state.manual_books):
        from .manual_book import ManualAcquisition, ManualReceivable
        from .sessions import resolve_session

        # A cumulative query can report older fills. T+2 from the latest possible
        # observed session is conservative and is not broker cash evidence.
        if previous is None:
            if not order.plan.reduce_only or correction_settles_on is None:
                raise DomainError('reconciliation_required', 'correction needs verified stock settlement day')
            available_on = correction_settles_on
        else:
            day = resolve_session(engine.calendar, engine.clock.now()).trade_date
            available_on = engine.calendar.advance(day, 2)
        if order.plan.reduce_only:
            receivable = ManualReceivable(account, event.event_id, max(ZERO, event.last_fill_price * delta - fee), available_on)
            state = replace(state, manual_receivables=(*state.manual_receivables, receivable))
        else:
            acquisition = ManualAcquisition(order.order_id, event.event_id, delta, available_on)
            state = replace(state, manual_acquisitions=(*state.manual_acquisitions, acquisition))
    return state


def poll_events(engine: 'TradingEngine') -> None:
    try:
        for account, gateway in engine.gateways.items():
            for event in gateway.events(account, cursor(engine, account)):
                apply_event(engine, event)
    except DomainError as exc:
        quarantined = replace(engine.state, stopped=True, reconciled=False, issues=tuple(sorted(set((*engine.state.issues, exc.code)))))
        if quarantined != engine.state:
            engine._persist('event_quarantine', quarantined)
        raise


def validate_account_observation(account: str, environment: Environment, now: datetime, remote: RemoteSnapshot) -> None:
    """One freshness/identity authority for queried and supplied broker facts."""
    aware(now)
    if (
        not isinstance(remote, RemoteSnapshot)
        or remote.account.account_ref != account
        or remote.account.environment is not environment
        or not 0 <= (now - remote.as_of).total_seconds() <= 30
        or not 0 <= (now - remote.account.as_of).total_seconds() <= 30
    ):
        raise DomainError('reconciliation_required', 'stale or mismatched account observation')


def validate_observation(engine: 'TradingEngine', account: str, remote: RemoteSnapshot) -> None:
    validate_account_observation(account, engine.configuration.environment, engine.clock.now(), remote)


@decimal_operation
def reconcile(engine: 'TradingEngine', *, snapshots: dict[str, RemoteSnapshot] | None = None) -> None:
    """Query-only reconciliation. Missing/ambiguous/external work stays visible."""
    from .sessions import synchronize_session, BASELINE_ISSUE

    if snapshots is not None:
        if not engine.configuration.read_only:
            raise DomainError('capability_missing', 'precollected observations are read-only')
        if type(snapshots) is not dict or set(snapshots) != set(engine.gateways):
            raise DomainError('reconciliation_required', 'complete account observations required')
        for account, remote in snapshots.items():
            validate_observation(engine, account, remote)
    synchronize_session(engine)
    engine._persist('reconciliation_started', replace(engine.state, stopped=True, reconciled=False))
    from .lifecycle import recover_corporate_actions

    recover_corporate_actions(engine)
    unresolved: list[str] = []
    observed: list[tuple[str, RemoteSnapshot]] = []
    for account, gateway in engine.gateways.items():
        try:
            remote = snapshots[account] if snapshots is not None else gateway.refresh(account)
            validate_observation(engine, account, remote)
            observed.append((account, remote))
        except Exception:
            engine._persist(
                'reconciliation_query_failed',
                replace(engine.state, stopped=True, reconciled=False, issues=tuple(sorted(set((*engine.state.issues, 'reconciliation_required'))))),
            )
            raise DomainError('reconciliation_required', 'account query did not complete') from None
        local_orders = tuple(o for o in engine.state.orders if o.plan.account_ref == account)
        local_ids = {o.order_id for o in local_orders}
        if any(r.local_order_id not in local_ids and r.status in ACTIVE for r in remote.orders):
            unresolved.append('external_order_difference')
        for order in local_orders:
            match = next((r for r in remote.orders if r.local_order_id == order.order_id and r.plan == order.plan), None)
            if match is None:
                if order.status in ACTIVE:
                    unresolved.append('outcome_unknown')
                continue
            if match.cumulative_quantity < order.filled:
                unresolved.append('reconciliation_required')
                continue
            if match.cumulative_quantity != order.filled or match.status is not order.status:
                delta = match.cumulative_quantity - order.filled
                price = (match.average_price * match.cumulative_quantity - order.average_price * order.filled) / delta if delta else ZERO
                sequence = max(remote.sequence, order.event_sequence + 1)
                event = OrderEvent(
                    f'query:{account}:{order.order_id}:{sequence}:{match.cumulative_quantity}:{match.status.value}',
                    order.order_id,
                    match.broker_order_ref,
                    match.status,
                    match.cumulative_quantity,
                    delta,
                    price,
                    remote.as_of,
                    sequence,
                    'RECONCILED_QUERY',
                )
                apply_event(engine, event, reconciled=True)
        expected: dict[str, int] = {}
        for lot in engine.state.positions:
            if lot.account_ref == account and lot.origin == 'MANAGED':
                expected[lot.instrument_id] = expected.get(lot.instrument_id, 0) + lot.quantity * (1 if lot.direction is Side.BUY else -1)
        actual = {p.instrument_id: p.quantity for p in remote.positions if p.quantity}
        if {k: v for k, v in expected.items() if v} != actual:
            unresolved.append('external_position_difference')
        positions = confirmed_availability(engine.state, remote)
        retained = tuple(row for row in engine.state.reconciliation if row.account_ref != account)
        rows = differences(engine.state, remote)
        if rows:
            unresolved.extend('external_position_difference' if row.kind == 'POSITION' else 'external_order_difference' for row in rows)
        engine._persist(
            'account_reconciled', with_cursor(replace(engine.state, positions=tuple(positions), reconciliation=(*retained, *rows)), account, remote.sequence)
        )
    if any(job.status != 'APPLIED' for job in engine.state.corporate_actions):
        unresolved.append('reconciliation_required')
    issues = (*unresolved, BASELINE_ISSUE) if engine.state.daily_baseline_required else tuple(unresolved)
    if engine.configuration.environment is not Environment.LOCAL and 'state_conflict' in engine.state.issues:
        issues = (*issues, 'state_conflict')  # agreeing accounts say nothing about the date; only the owner removes it
    state = replace(engine.state, reconciled=not unresolved, stopped=True, issues=tuple(sorted(set(issues))))
    engine._persist('reconciliation_complete' if not unresolved else 'reconciliation_unresolved', state)
    if unresolved:
        raise DomainError('reconciliation_required', 'unresolved account differences')
    engine.confirmed_observations = (tuple(observed), engine.state.version, engine.quote_count)
