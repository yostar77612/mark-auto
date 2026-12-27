"""Cache-only presentation of an already-read account; not a correction token or authorization."""

from datetime import timedelta

from quantlab.trading.application.notice_contracts import reduction_subject
from quantlab.trading.domain.models import Environment, Market, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.manual import ManualAccountObservation


def observed_reductions(state, rows, account, tag, catalog, now, *, accounts):
    """A cache-only projection of an already collected, complete broker account read. No calls to a broker."""
    if state.environment is not Environment.BROKER_SIMULATION or not tag:
        return ()
    markets = [item.market for item in accounts if item.alias == account and item.selected]
    if len(markets) != 1:
        return ()
    chosen = [row for row in rows if row.account_ref == account]
    if len(chosen) != 1 or not isinstance(chosen[0], ManualAccountObservation):
        return ()
    row = chosen[0]
    if (
        row.environment is not state.environment
        or row.source != 'SHIOAJI_SCOPED_REFRESH_HEALTHY'
        or not timedelta(0) <= now - row.as_of <= timedelta(seconds=30)
    ):
        return ()
    observed = {pos.instrument_id: pos for pos in row.positions}
    if len(observed) != len(row.positions):
        return ()
    groups = {}
    for lot in state.positions:
        if lot.account_ref == account and lot.quantity:
            groups.setdefault(lot.instrument_id, []).append(lot)
    found = []
    for instrument, lots in groups.items():
        if any(lot.origin != 'MANAGED' or lot.direction is not lots[0].direction for lot in lots):
            continue
        position = observed.get(instrument)
        try:
            spec = catalog.resolve(instrument)
        except DomainError:
            continue
        # Absence from a futures account cannot establish a zero stock position, or vice versa.
        if spec.market is not markets[0]:
            continue
        if position is not None and (
            position.unit is not spec.unit or (spec.market is Market.STOCK and position.source != 'SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG')
        ):
            continue
        if any(
            order.plan.account_ref == account
            and order.plan.instrument_id == instrument
            and order.status not in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED)
            for order in state.orders
        ):
            continue
        held = sum(lot.quantity for lot in lots) * (1 if lots[0].direction is Side.BUY else -1)
        subject = reduction_subject(instrument, tag, held, position.quantity if position else 0)
        if subject:
            found.append((subject, row.as_of))
    return tuple(found)
