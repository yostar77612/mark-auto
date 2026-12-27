"""Separate account observations for owner corrections. Never use cached positions."""

from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from time import monotonic_ns
from uuid import uuid4

from quantlab.trading.adapters.shioaji.mapping import STATUS_MAP, position_from_sdk, stock_sdk_quantity
from quantlab.trading.adapters.shioaji.sdk import query_error, sdk_decimal, sdk_text, sdk_time, sdk_value
from quantlab.trading.application.codec import dumps
from quantlab.trading.application.ledger_correction_evidence import ExternalTerminalOrder
from quantlab.trading.application.ledger_correction_projection import EntryExecutionProof
from quantlab.trading.application.ledger_correction_survey import ReadReceipt, require_distinct_ledger_ids
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.models import Environment, Market, OrderStatus, QuantityUnit, Side
from quantlab.trading.domain.validation import DomainError, integer
from quantlab.trading.ports.contracts import BrokerOrder, FillEvent
from quantlab.trading.ports.manual import ManualAccountObservation, UnmappedBrokerOrder


def _require(value, reason):
    if not value:
        raise DomainError('reconciliation_required', reason)


@dataclass(frozen=True)
class AccountRead:
    receipt: ReadReceipt
    entries: tuple[EntryExecutionProof, ...]
    client: object = field(repr=False, compare=False)
    bindings: tuple = field(repr=False)


def _text(raw, field):
    return sdk_text(sdk_value(raw, field))


def _quantity(raw, field, scale):
    value = sdk_value(raw, field)
    integer(value, field)
    return value * scale


def _scale(spec, raw):
    if spec.market is Market.STOCK:
        _require(
            _text(raw, 'order_cond') == 'Cash' and _text(raw, 'order_lot') == 'Common' and getattr(raw, 'daytrade_short', None) is False,
            'only unfinanced whole-lot stock',
        )
        return 1000
    _require(spec.market is Market.INDEX_FUTURE, 'unknown contract type')
    return 1


def _fills(status, account, binding, side, scale):
    spec = binding.spec
    return tuple(
        FillEvent(
            account,
            _text(deal, 'seq'),
            spec.instrument_id,
            side,
            _quantity(deal, 'quantity', scale),
            spec.unit,
            sdk_decimal(sdk_value(deal, 'price'), 'deal price'),
            None,
            sdk_time(sdk_value(deal, 'datetime')),
        )
        for deal in tuple(sdk_value(status, 'deals'))
    )


@dataclass(frozen=True)
class _OrderFacts:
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
    submitted_at: datetime

    def external(self):
        _require(self.status in (OrderStatus.FILLED, OrderStatus.CANCELED), 'external order not final')
        return ExternalTerminalOrder(
            self.broker_ref,
            self.account_ref,
            self.instrument_id,
            self.side,
            self.unit,
            self.quantity,
            self.filled,
            self.status,
            self.order_price,
            self.deals,
            self.submitted_at,
        )


def _order_facts(raw, status, account, binding, price, *, allow_working):
    spec = binding.spec
    scale = _scale(spec, raw)
    side = {'Buy': Side.BUY, 'Sell': Side.SELL}.get(_text(raw, 'action'))
    state = STATUS_MAP.get(_text(status, 'status'))
    working = allow_working and state in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED)
    _require(side is not None and (working or state in (OrderStatus.FILLED, OrderStatus.CANCELED)), 'unproved order status')
    requested = _quantity(raw, 'quantity', scale)
    filled = _quantity(status, 'deal_quantity', scale)
    canceled = _quantity(status, 'cancel_quantity', scale)
    _require(requested > 0 and requested == _quantity(status, 'order_quantity', scale), 'unproved original quantity')
    if working:
        _require(filled < requested and canceled == 0 and (filled > 0) == (state is OrderStatus.PARTIALLY_FILLED), 'unproved working remainder')
    else:
        _require(requested == filled + canceled and (filled == requested) == (state is OrderStatus.FILLED), 'unproved terminal remainder')
    _require(_text(status, 'id') == _text(raw, 'id'), 'order and report identities differ')
    _require(price > 0 or _text(raw, 'price_type') in ('MKT', 'MKP'), 'missing limit price')
    return _OrderFacts(
        _text(raw, 'id'),
        account,
        spec.instrument_id,
        side,
        spec.unit,
        requested,
        filled,
        state,
        price,
        _fills(status, account, binding, side, scale),
        sdk_time(sdk_value(status, 'order_datetime')),
    )


def _matching(bindings, code):
    matches = [item for item in bindings if item.sdk_code == code]
    _require(len(matches) == 1, 'unknown or ambiguous contract')
    return matches[0]


def _native_positions(client, account, account_ref, share_unit, bindings, market, reserve_position):
    # One native call. Checking the magnitude before adding a direction sign is
    # essential: a bogus Sell/-2 must never become a valid long position of 2.
    _require(sdk_text(share_unit) == 'Share', 'explicit Share position unit required')
    reserve_position()
    try:
        rows = tuple(client.list_positions(account=account, unit=share_unit))
    except Exception as exc:
        raise query_error(exc, 'position query unavailable') from None
    positions, sides = [], []
    for raw in rows:
        code = _text(raw, 'code')
        binding = _matching(bindings, code)
        _require(binding.spec.market is market, 'wrong position market for account')
        integer(sdk_value(raw, 'quantity'), 'unsigned SDK position magnitude')
        direction = _text(raw, 'direction')
        stock = market is Market.STOCK
        if stock:
            _require(
                _text(raw, 'cond') == 'Cash'
                and direction == 'Buy'
                and all(sdk_decimal(sdk_value(raw, name), name) == 0 for name in ('margin_purchase_amount', 'collateral', 'short_sale_margin')),
                'only observed unfinanced cash-long stock inventory',
            )
        position = position_from_sdk(raw, account_ref, binding, 0 if stock else None)
        positions.append(replace(position, source='SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG') if stock else position)
        sides.append((code, direction))
    return tuple(positions), tuple(sorted(sides))


def _events(adapter, state, account_ref):
    # The adapter's event_log has no account field: never guess which account
    # owns an event when different local rows have the same routing key.
    require_distinct_ledger_ids(state)
    cursor = next((c.sequence for c in state.cursors if c.account_ref == account_ref), 0)
    local = {order.order_id: order.plan.account_ref for order in state.orders}
    events = []
    for event in tuple(adapter.event_log):
        owner = local.get(event.local_order_id)
        mapped = adapter.orders.get(event.local_order_id)
        _require(owner is not None or mapped is not None, 'event account unknown')
        _require(mapped is None or owner in (None, mapped.plan.account_ref), 'event account changed')
        if (owner if owner is not None else mapped.plan.account_ref) == account_ref and event.sequence > cursor:
            events.append(event)
    return tuple(events)


def _optional_text(raw, field):
    value = getattr(raw, field, None)
    return sdk_text(value) if value is not None else None


def validate_read_binding(adapter, state, account_ref, read):
    """Recheck after a potentially slow backup, without refreshing or mutating the adapter."""
    obs = read.receipt.observation
    _require(
        adapter.environment is state.environment is obs.environment is Environment.BROKER_SIMULATION
        and state.account_ref == account_ref == obs.account_ref
        and adapter.client is read.client
        and tuple(adapter.bindings.values()) == read.bindings
        and sdk_text(adapter.share_unit) == 'Share',
        'connection, market or account changed after read',
    )
    physical = adapter._account_identity(adapter._account(account_ref))
    _require(
        sha256(dumps(physical).encode()).hexdigest() == read.receipt.order_details[0] and _events(adapter, state, account_ref) == obs.events,
        'physical account or pending events changed after read',
    )


@decimal_operation
def _mapped(detail, row, now):
    # The 1.7.9 DealsView is live, even when local commands are serialized.
    # Derive both entry proofs and the mapped order from ONE frozen iteration.
    average = sum((fill.quantity * fill.price for fill in detail.deals), Decimal(0)) / detail.filled if detail.filled else Decimal(0)
    return BrokerOrder(row.order_id, row.plan, detail.filled, average, detail.status, detail.broker_ref, now)


def read_account(adapter, state, account_ref, selected, *, reserve_position):
    """One completed refresh and one newly budgeted native position read; no cached fallback."""
    _require(adapter.environment is state.environment is Environment.BROKER_SIMULATION and state.account_ref == account_ref, 'simulation account only')
    _require(callable(reserve_position), 'account query budget unavailable')
    account = adapter._account(account_ref)
    expected = adapter._account_identity(account)
    bindings = tuple(adapter.bindings.values())
    specs = [item.spec for item in bindings if item.spec.instrument_id == selected]
    _require(len(specs) == 1 and specs[0].market in (Market.INDEX_FUTURE, Market.STOCK), 'unknown selected contract')
    market = specs[0].market
    _require(
        type(expected) is tuple
        and len(expected) == 3
        and all(type(part) is str and part for part in expected)
        and expected[0] == ('F' if market is Market.INDEX_FUTURE else 'S'),
        'wrong physical account type or identity',
    )
    account_tag = sha256(dumps(expected).encode()).hexdigest()
    client = adapter.client
    clock = adapter.clock.now
    started_ns, started = monotonic_ns(), clock()
    events = _events(adapter, state, account_ref)
    _require(client.update_status(account=account) is None, 'incomplete refresh')
    trades = tuple(client.list_trades())
    orders_at = clock()
    health = client.trade_cache_health(account=account)
    reasons = sdk_value(health, 'reasons')
    _require(_text(health, 'state') == 'Healthy' and type(reasons) in (tuple, list) and not reasons, 'unhealthy trade cache')
    owned = {row.broker_ref: row for row in state.orders if row.plan.account_ref == account_ref and row.broker_ref}
    observed, external, amended, entry_trades = [], [], [], []
    details = []
    seen, executions = set(), set()
    for native in trades:
        # The pinned SDK's public Trade.copy() detaches its mutable row. Plain
        # immutable/test records can be inspected directly; DealsView is always
        # consumed exactly once so metadata and mapped economics use one fill set.
        copy = getattr(native, 'copy', None)
        trade = copy() if callable(copy) else native
        raw, status = sdk_value(trade, 'order'), sdk_value(trade, 'status')
        if adapter._account_identity(sdk_value(raw, 'account')) != expected:
            continue
        ref = _text(raw, 'id')
        _require(ref and ref not in seen, 'ambiguous order identity')
        seen.add(ref)
        contract = sdk_value(trade, 'contract')
        code = _text(contract, 'code')
        binding = _matching(bindings, code)
        _require(
            binding.spec.market is market and _text(contract, 'security_type') == ('STK' if market is Market.STOCK else 'FUT'),
            'wrong contract type for account',
        )
        modified = sdk_value(status, 'modified_price')
        price = sdk_decimal(modified, 'amended price') if modified is not None else 0
        price = price or sdk_decimal(sdk_value(raw, 'price'), 'observed price')
        _require(price >= 0, 'negative order price')
        row = owned.get(ref)
        detail = _order_facts(raw, status, account_ref, binding, price, allow_working=row is not None and binding.spec.instrument_id != selected)
        kind = _text(raw, 'price_type')
        original = sdk_decimal(sdk_value(raw, 'price'), 'original price')
        _require(kind in ('MKT', 'MKP', 'LMT') and original >= 0 and (kind != 'LMT' or original > 0), 'invalid order price')
        opening = _text(raw, 'octype') if binding.spec.market is Market.INDEX_FUTURE else ''
        if opening or binding.spec.market is Market.INDEX_FUTURE:
            _require(opening == ('Cover' if row is None or row.plan.reduce_only else 'New'), 'unproven open or close')
        refs = {fill.execution_ref for fill in detail.deals}
        _require(
            sum(fill.quantity for fill in detail.deals) == detail.filled
            and len(refs) == len(detail.deals)
            and executions.isdisjoint(refs)
            and detail.submitted_at <= orders_at
            and all(detail.submitted_at <= fill.occurred_at <= orders_at for fill in detail.deals),
            'inconsistent execution identity, quantity or chronology',
        )
        executions.update(refs)
        tif = _optional_text(raw, 'time_in_force')
        legacy = _optional_text(raw, 'order_type')
        _require(tif is None or legacy is None or tif == legacy, 'inconsistent order type')
        changed_at = getattr(status, 'modified_time', None)
        details.append(
            (
                ref,
                code,
                _text(status, 'status'),
                kind,
                original,
                None if modified is None else sdk_decimal(modified, 'amended price'),
                opening,
                tif,
                legacy,
                _optional_text(raw, 'seqno'),
                _optional_text(raw, 'ordno'),
                _optional_text(raw, 'custom_field'),
                sdk_time(changed_at) if changed_at is not None else None,
                detail,
            )
        )
        if row is None:
            external.append(detail.external())
            continue
        plan = row.plan
        mapped = _mapped(detail, row, orders_at)
        owned_market_exit = (
            kind in ('MKT', 'MKP')
            and plan.reduce_only
            and row.key.startswith('owner-correction:observed:')
            and detail.status in (OrderStatus.FILLED, OrderStatus.CANCELED)
            and (price or mapped.average_price) == plan.limit_price
        )
        _require((kind == 'LMT' and price > 0) or owned_market_exit, 'unknown owned order price type')
        quantity, lot = stock_sdk_quantity(plan, binding, odd_lot=adapter.capabilities[account_ref].odd_lot)
        _require(
            plan.instrument_id == binding.spec.instrument_id
            and _quantity(raw, 'quantity', 1) == quantity
            and (not lot or _text(raw, 'order_lot') == lot)
            and _text(raw, 'action') == ('Buy' if plan.side is Side.BUY else 'Sell'),
            'changed owned order',
        )
        observed.append(mapped)
        if price:
            amended.append((row.order_id, price))
        if plan.instrument_id == selected and not plan.reduce_only and any(p.lot_id == row.order_id and p.quantity for p in state.positions):
            entry_trades.append(EntryExecutionProof(row.order_id, ref, detail.deals))
    entries = tuple(entry_trades) if external else ()
    positions, directions = _native_positions(client, account, account_ref, adapter.share_unit, bindings, market, reserve_position)
    positions_at = clock()
    obs = ManualAccountObservation(
        account_ref,
        state.environment,
        tuple(observed),
        positions,
        events,
        positions_at,
        amended_prices=tuple(amended),
        unmapped=tuple(UnmappedBrokerOrder(item.broker_ref) for item in external),
    )
    receipt = ReadReceipt(
        obs,
        tuple(external),
        uuid4().hex,
        started,
        clock(),
        orders_at,
        positions_at,
        started_ns,
        monotonic_ns(),
        (account_tag, id(client), tuple(sorted(details)), directions),
    )
    read = AccountRead(receipt, entries, client, bindings)
    validate_read_binding(adapter, state, account_ref, read)
    return read
