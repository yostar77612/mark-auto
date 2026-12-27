"""Read-only M13-B evidence algebra. Nothing here authorizes or performs a write.

Inputs are server observations, not client-supplied external trades. The current
manual gateway returns only unmapped IDs: those alone cannot prove Case A.
This module addresses a single selected instrument; the caller must separately
reconcile *the entire account*, check pending operations and lock/recheck state.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.calendar import TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, OrderStatus, PositionLot, QuantityUnit, Side
from quantlab.trading.domain.validation import DomainError, aware, decimal_value, identity, integer
from quantlab.trading.ports.contracts import FillEvent
from quantlab.trading.ports.manual import ManualAccountObservation


def _refuse(reason: str) -> None:
    raise DomainError('reconciliation_required', reason)


class PriceSource(str, Enum):
    OBSERVED = 'observed'
    DECLARED = 'declared'
    ESTIMATED = 'estimated'


@dataclass(frozen=True)
class ExternalTerminalOrder:
    """Broker-sourced details from the same refresh, retaining individual deals."""

    broker_ref: str
    account_ref: str
    instrument_id: str
    side: Side
    unit: QuantityUnit
    quantity: int
    filled: int
    status: OrderStatus
    order_price: Decimal
    deals: tuple[FillEvent, ...]
    submitted_at: datetime | None = None


@dataclass(frozen=True)
class LotReduction:
    lot_id: str
    quantity: int


@dataclass(frozen=True)
class ObservedClaim:
    lot_id: str
    order: ExternalTerminalOrder
    limit_price: Decimal
    average_price: Decimal


@dataclass(frozen=True)
class ReductionEvidence:
    instrument: InstrumentSpec
    reductions: tuple[LotReduction, ...]
    observed: tuple[ObservedClaim, ...]


@dataclass(frozen=True)
class OwnerPrice:
    price: Decimal
    source: PriceSource
    quote_warning: bool


@decimal_operation
def owner_price(evidence: ReductionEvidence, price: Decimal, source: PriceSource, recent_quote: Decimal | None = None) -> OwnerPrice:
    """Case B only. No default price or substitute broker reference is supplied."""
    if evidence.observed or not isinstance(source, PriceSource) or source not in (PriceSource.DECLARED, PriceSource.ESTIMATED):
        _refuse('owner cannot override broker evidence or omit price classification')
    evidence.instrument.validate_price(price)
    if recent_quote is not None:
        decimal_value(recent_quote, 'recent quote', positive=True)
    return OwnerPrice(price, source, recent_quote is not None and abs(price - recent_quote) > recent_quote * Decimal('0.10'))


@decimal_operation
def _observed_prices(order: ExternalTerminalOrder, spec: InstrumentSpec, at: datetime, seen_deals: set[str]) -> tuple[Decimal, Decimal]:
    integer(order.quantity, 'external order quantity', 1)
    integer(order.filled, 'external order filled')
    decimal_value(order.order_price, 'observed order price', nonnegative=True)
    if (
        not isinstance(order.status, OrderStatus)
        or order.status not in (OrderStatus.FILLED, OrderStatus.CANCELED)
        or order.filled > order.quantity
        or (order.status is OrderStatus.FILLED) != (order.filled == order.quantity)
        or type(order.deals) is not tuple
    ):
        _refuse('external order is not a consistent terminal order')
    if order.order_price:
        spec.validate_price(order.order_price)
    filled = 0
    total = Decimal(0)
    for deal in order.deals:
        if (
            not isinstance(deal, FillEvent)
            or deal.execution_ref in seen_deals
            or deal.account_ref != order.account_ref
            or deal.instrument_id != order.instrument_id
            or deal.side is not order.side
            or deal.unit is not order.unit
            or deal.occurred_at > at
        ):
            _refuse('external deal scope, timestamp or identity')
        spec.validate_price(deal.price)
        seen_deals.add(deal.execution_ref)
        filled += deal.quantity
        total += deal.quantity * deal.price
    if filled != order.filled:
        _refuse('incomplete external deal evidence')
    average = total / filled if filled else Decimal(0)
    limit = order.order_price or average
    if not limit:
        _refuse('zero-price canceled order has no broker fill price')
    return limit, average


def _instant(stamp: datetime) -> datetime:
    """Require unambiguous physical time, not naive or ambiguous civil timestamps."""
    aware(stamp)
    if stamp.replace(fold=0).utcoffset() != stamp.replace(fold=1).utcoffset():
        _refuse('ambiguous local timestamp')
    return stamp.astimezone(timezone.utc)


def _trade_day(stamp: datetime, sessions: tuple[TradingSession, ...]) -> date:
    moment = _instant(stamp)
    matches = [session.trade_date for session in sessions if _instant(session.opens_at) <= moment <= _instant(session.closes_at)]
    if len(matches) != 1:
        _refuse('external timestamp has no unique verified trading session')
    return matches[0]


def _eligible_lots(
    row: ExternalTerminalOrder,
    lots: tuple[PositionLot, ...],
    entries: dict[str, datetime],
    sessions: tuple[TradingSession, ...],
    observed_at: datetime,
) -> tuple[int, ...]:
    """Every timestamp on a claim must be attributable to an already-existing lot."""
    # A zero-deal cancellation needs the actual order submission timestamp.
    # A deal timestamp never comes from the observation clock or lot date.
    moments = tuple(deal.occurred_at for deal in row.deals)
    if row.submitted_at is not None:
        submitted = _instant(row.submitted_at)
        if any(submitted > _instant(stamp) for stamp in moments):
            _refuse('external order submission follows its own fill')
        moments = (row.submitted_at, *moments)
    if not moments:
        _refuse('zero-fill external order has no verified submission time')
    stamps = tuple((_instant(stamp), _trade_day(stamp, sessions)) for stamp in moments)
    if any(stamp > _instant(observed_at) for stamp, _ in stamps):
        _refuse('external timestamp follows account observation')
    return tuple(
        i
        for i, lot in enumerate(lots)
        if row.quantity <= lot.quantity and all(stamp > _instant(entries[lot.lot_id]) and day >= lot.entry_trade_date for stamp, day in stamps)
    )


def _unique_assignment(rows: tuple[ExternalTerminalOrder, ...], targets: tuple[int, ...], options: tuple[tuple[int, ...], ...]) -> tuple[int, ...]:
    """Never split an order. Accept exactly one full assignment; fail closed on excessive ambiguity."""
    if len(rows) > 64:
        _refuse('external attribution exceeds bounded search')
    if any(not matches for matches in options) or sum(row.filled for row in rows) != sum(targets):
        _refuse('external orders do not account for the complete reduction')
    solutions: list[tuple[int, ...]] = []
    selected: list[int] = []
    remaining = list(targets)
    budget = 8192

    def visit(n: int) -> None:
        nonlocal budget
        budget -= 1
        if budget < 0:
            _refuse('external attribution exceeds bounded search')
        if n == len(rows):
            if not any(remaining):
                solutions.append(tuple(selected))
            return
        row = rows[n]
        for i in options[n]:
            if row.filled <= remaining[i]:
                remaining[i] -= row.filled
                selected.append(i)
                visit(n + 1)
                selected.pop()
                remaining[i] += row.filled
                if len(solutions) > 1:
                    return

    visit(0)
    if len(solutions) != 1:
        _refuse('external order attribution is missing or ambiguous')
    return solutions[0]


def reduction_evidence(
    observation: ManualAccountObservation,
    account_lots: tuple[PositionLot, ...],
    instrument: InstrumentSpec,
    external_orders: tuple[ExternalTerminalOrder, ...],
    *,
    entry_decisions: tuple[tuple[str, datetime], ...] = (),
    sessions: tuple[TradingSession, ...] = (),
) -> ReductionEvidence:
    """Plan a strict reduction from complete account inputs and verified entry/session evidence."""
    if observation.environment is not Environment.BROKER_SIMULATION or observation.source != 'SHIOAJI_SCOPED_REFRESH_HEALTHY':
        _refuse('healthy broker simulation refresh required')
    if type(account_lots) is not tuple or type(external_orders) is not tuple:
        _refuse('complete immutable evidence required')
    if any(not isinstance(lot, PositionLot) or lot.account_ref != observation.account_ref for lot in account_lots):
        _refuse('lot account scope')
    if len({lot.lot_id for lot in account_lots}) != len(account_lots):
        _refuse('duplicate local lot')
    lots = tuple(sorted((lot for lot in account_lots if lot.instrument_id == instrument.instrument_id and lot.quantity), key=lambda lot: lot.lot_id))
    if not lots or any(lot.direction is not lots[0].direction for lot in lots):
        _refuse('no unambiguous directional book position')
    positions = [position for position in observation.positions if position.instrument_id == instrument.instrument_id]
    if len(positions) > 1 or any(position.unit is not instrument.unit for position in positions):
        _refuse('ambiguous broker position or unit mismatch')
    if instrument.market is Market.STOCK and (
        lots[0].direction is not Side.BUY or any(position.source != 'SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG' for position in positions)
    ):
        _refuse('only unfunded-credit-free cash long stock is supported')
    quantity = positions[0].quantity if positions else 0
    remaining = quantity if lots[0].direction is Side.BUY else -quantity
    local_quantity = sum(lot.quantity for lot in lots)
    if not 0 <= remaining < local_quantity or remaining and len(lots) > 1:
        _refuse('broker position must be strictly smaller without a reversal or ambiguous partial reduction')
    targets = tuple(lot.quantity - remaining for lot in lots)
    reductions = tuple(LotReduction(lot.lot_id, target) for lot, target in zip(lots, targets, strict=True))
    refs = tuple(row.broker_order_ref for row in observation.unmapped)
    if len(set(refs)) != len(refs) or any(row.candidate_order_ids for row in observation.unmapped):
        _refuse('duplicate or potentially local unmapped order')
    if any(not isinstance(row, ExternalTerminalOrder) for row in external_orders):
        _refuse('typed external order details required')
    if len(refs) != len(external_orders) or set(refs) != {row.broker_ref for row in external_orders}:
        _refuse('full fresh details required for every unmapped order')
    if set(refs).intersection(order.broker_order_ref for order in observation.orders):
        _refuse('mapped and unmapped broker identities overlap')
    close_side = Side.SELL if lots[0].direction is Side.BUY else Side.BUY
    seen: set[str] = set()
    prices = []
    rows = tuple(sorted(external_orders, key=lambda row: row.broker_ref))
    for row in rows:
        identity(row.broker_ref)
        if (
            row.account_ref != observation.account_ref
            or row.instrument_id != instrument.instrument_id
            or row.side is not close_side
            or row.unit is not instrument.unit
        ):
            _refuse('unrelated or non-closing external order')
        prices.append(_observed_prices(row, instrument, observation.as_of, seen))
    if not rows:
        return ReductionEvidence(instrument, reductions, ())
    if (
        type(entry_decisions) is not tuple
        or len(entry_decisions) != len(lots)
        or type(sessions) is not tuple
        or not sessions
        or any(not isinstance(session, TradingSession) for session in sessions)
    ):
        _refuse('observed attribution requires every original entry decision and verified session')
    entries = dict(entry_decisions)
    if set(entries) != {lot.lot_id for lot in lots} or any(_instant(stamp) >= _instant(observation.as_of) for stamp in entries.values()):
        _refuse('invalid original entry decision evidence')
    options = tuple(_eligible_lots(row, lots, entries, sessions, observation.as_of) for row in rows)
    assignment = _unique_assignment(rows, targets, options)
    claims = tuple(ObservedClaim(lots[i].lot_id, row, *price) for i, row, price in zip(assignment, rows, prices, strict=True))
    return ReductionEvidence(instrument, reductions, claims)
