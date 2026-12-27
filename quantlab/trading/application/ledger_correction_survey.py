"""Ephemeral, server-owned ledger correction surveys. No broker or storage calls.

An adapter must attest separate *actual*, complete order and position queries in
each receipt; a timestamp placed on reused cache output is not such a receipt.
The command owner serializes this object under the engine lock. A successful
decision is not persistence: verified backup, pre-correction daily baseline,
existing fill arithmetic and the single atomic event remain separate gates.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError, aware, identity, integer
from quantlab.trading.ports.manual import ManualAccountObservation

from .codec import dumps
from .ledger_correction_evidence import ExternalTerminalOrder, OwnerPrice, PriceSource, ReductionEvidence, owner_price, reduction_evidence
from .manual_contracts import ManualScope
from .state import ACTIVE, AppState

_WINDOW = timedelta(seconds=30)
_GAP = timedelta(seconds=10)


def _require(ok: bool, why: str) -> None:
    if not ok:
        raise DomainError('reconciliation_required', why)


@dataclass(frozen=True)
class ReadReceipt:
    """Internal observation metadata. Never accept this object from UI/RPC input."""

    observation: ManualAccountObservation
    external: tuple[ExternalTerminalOrder, ...]
    read_id: str
    started: datetime
    finished: datetime
    orders_at: datetime
    positions_at: datetime
    started_ns: int
    finished_ns: int
    order_details: tuple = ()

    def __post_init__(self) -> None:
        identity(self.read_id)
        _require(type(self.started_ns) is int and type(self.finished_ns) is int and 0 <= self.started_ns <= self.finished_ns, 'invalid monotonic read window')
        for stamp in (self.started, self.finished, self.orders_at, self.positions_at):
            aware(stamp)
        _require(
            self.started <= self.orders_at <= self.finished
            and self.started <= self.positions_at <= self.finished
            and self.started <= self.observation.as_of <= self.finished,
            'cached or inconsistent account refresh',
        )


@dataclass(frozen=True)
class ServerContext:
    """From the active engine/session, not from the submitted confirmation."""

    state: AppState
    scope: ManualScope
    session: TradingSession
    instruments: tuple[InstrumentSpec, ...]
    connected: bool
    writable: bool
    calendar: TradingCalendar | None = None


@dataclass(frozen=True)
class CorrectionDecision:
    evidence: ReductionEvidence
    account_ref: str
    version: int
    decision_at: datetime
    owner_price: OwnerPrice | None


@dataclass(frozen=True)
class _Preview:
    token: str
    scope: ManualScope
    version: int
    first: ReadReceipt
    evidence: ReductionEvidence
    shown_at: datetime
    book: tuple


def _selected_book(ctx: ServerContext, selected: str) -> tuple:
    """Bind complete immutable lot and original-entry provenance, not just quantity/version."""
    lots = tuple(row for row in ctx.state.positions if row.account_ref == ctx.scope.account_ref and row.instrument_id == selected and row.quantity)
    ids = {lot.lot_id for lot in lots}
    return lots, tuple(row for row in ctx.state.orders if row.order_id in ids)


def require_distinct_ledger_ids(state: AppState) -> None:
    """Local order/event routing and lot projection use global, not account-local, keys."""
    _require(
        len({row.order_id for row in state.orders}) == len(state.orders) and len({row.lot_id for row in state.positions}) == len(state.positions),
        'ambiguous journal order or lot identity across accounts',
    )


def _semantics(receipt: ReadReceipt) -> tuple:
    obs = receipt.observation
    # updated_at is produced on refresh for mapped rows; economic/status/deal
    # changes (including true deal timestamps) must still invalidate the token.
    return (
        obs.account_ref,
        obs.environment,
        obs.source,
        receipt.order_details,
        tuple(sorted((row.local_order_id, row.plan, row.cumulative_quantity, row.average_price, row.status, row.broker_order_ref) for row in obs.orders)),
        tuple(sorted(obs.positions, key=lambda row: row.instrument_id)),
        tuple(sorted(obs.events, key=lambda row: row.event_id)),
        tuple(sorted(obs.amended_prices)),
        tuple(sorted(obs.unmapped, key=lambda row: row.broker_order_ref)),
        tuple(sorted(receipt.external, key=lambda row: row.broker_ref)),
    )


def _finite_account(ctx: ServerContext, receipt: ReadReceipt, selected: str, now: datetime) -> ReductionEvidence:
    state, scope, obs = ctx.state, ctx.scope, receipt.observation
    require_distinct_ledger_ids(state)
    _require(
        ctx.connected is True
        and ctx.writable is True
        and state.engine_closed is False
        and state.automatic.auto_paused is True
        and scope.environment is state.environment is obs.environment is Environment.BROKER_SIMULATION
        and scope.account_ref == state.account_ref == obs.account_ref
        and 'state_conflict' not in state.issues,
        'connected writable paused broker-simulation account required',
    )
    _require(
        ctx.session.kind == 'DAY'
        and state.trading_day == ctx.session.trade_date == now.astimezone(ctx.session.closes_at.tzinfo).date()
        and now < ctx.session.closes_at,
        'wait for the next ledger trading day',
    )
    _require(receipt.finished <= now <= receipt.started + _WINDOW, 'account evidence expired or from the future')
    specs = {spec.instrument_id: spec for spec in ctx.instruments}
    _require(len(specs) == len(ctx.instruments) and selected in specs, 'unknown or duplicated instrument')
    local = {row.order_id: row for row in state.orders if row.plan.account_ref == scope.account_ref}
    _require(len(local) == sum(row.plan.account_ref == scope.account_ref for row in state.orders), 'duplicate local order identity')
    lots = tuple(lot for lot in state.positions if lot.account_ref == scope.account_ref)
    _require(
        not any(req.scope.account_ref == scope.account_ref and not req.outcome_known for req in state.manual_requests)
        and not any(row.status in (OrderStatus.SUBMITTING, OrderStatus.UNKNOWN, OrderStatus.CANCEL_PENDING) for row in state.automatic.forced_attempts)
        and not any(row.phase in ('CLAIMED', 'INTERRUPTED') or row.order_result is OrderStatus.UNKNOWN for row in state.automatic.evaluations)
        and not any(row.account_ref == scope.account_ref and row.phase in ('CLAIMED', 'UNKNOWN') for row in state.automatic.daily.intents),
        'unresolved manual, automatic or forced operation',
    )
    mapped_ids = {row.local_order_id for row in obs.orders}
    mapped_refs = {row.broker_order_ref for row in obs.orders}
    local_refs = [row.broker_ref for row in local.values() if row.broker_ref]
    _require(
        len(mapped_ids) == len(mapped_refs) == len(obs.orders)
        and len(local_refs) == len(set(local_refs))
        and set(local_refs).isdisjoint(row.broker_order_ref for row in obs.unmapped),
        'duplicate or overlapping broker/local order identity',
    )
    # No reconciliation mutation before preview: an unprocessed account event
    # must first use the normal adoption route. Already journaled events must
    # not be mistaken for new permission to change a fill.
    recorded = dict(state.event_hashes)
    for event in obs.events:
        key = f'{scope.account_ref}:{event.event_id}'
        _require(
            event.local_order_id in local and key in state.event_ids and recorded.get(key) == sha256(dumps(event).encode()).hexdigest(),
            'account events need normal reconciliation first',
        )
    for row in local.values():
        _require(row.plan.instrument_id in specs and row.plan.environment is scope.environment, 'unrecognized order contract or environment')
        preterminal = row.status in (
            OrderStatus.CREATED,
            OrderStatus.VALIDATED,
            OrderStatus.RESERVED,
            OrderStatus.SUBMITTING,
            OrderStatus.CANCEL_PENDING,
            OrderStatus.UNKNOWN,
        )
        _require(
            not preterminal and not (row.status in ACTIVE and (row.plan.instrument_id == selected or row.order_id not in mapped_ids)), 'pending local order'
        )
    for row in obs.orders:
        owned = local.get(row.local_order_id)
        _require(
            owned is not None
            and owned.plan == row.plan
            and owned.broker_ref == row.broker_order_ref
            and owned.filled == row.cumulative_quantity
            and owned.average_price == row.average_price
            and owned.status is row.status,
            'mapped broker order differs from local record',
        )
    _require(len({order_id for order_id, _ in obs.amended_prices}) == len(obs.amended_prices), 'duplicate order price observation')
    for order_id, price in obs.amended_prices:
        owned = local.get(order_id)
        _require(
            order_id in mapped_ids
            and owned is not None
            and (
                price == owned.plan.limit_price
                or any(
                    req.scope.account_ref == scope.account_ref
                    and req.operation == 'AMEND'
                    and req.outcome_known
                    and req.status == 'AMENDED'
                    and req.order_id == order_id
                    and req.price == price
                    for req in state.manual_requests
                )
            ),
            'unowned price modification',
        )
    expected: dict[str, int] = {}
    for lot in lots:
        _require(lot.instrument_id in specs, 'unknown lot contract')
        if lot.instrument_id != selected and lot.quantity:
            expected[lot.instrument_id] = expected.get(lot.instrument_id, 0) + lot.quantity * (1 if lot.direction is Side.BUY else -1)
    actual: dict[str, int] = {}
    seen: set[str] = set()
    for position in obs.positions:
        spec = specs.get(position.instrument_id)
        _require(
            spec is not None
            and position.instrument_id not in seen
            and spec.unit is position.unit
            and (spec.market is not Market.STOCK or (position.quantity >= 0 and position.source == 'SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG')),
            'unrecognized, duplicated or non-cash-long position',
        )
        seen.add(position.instrument_id)
        if position.instrument_id != selected and position.quantity:
            actual[position.instrument_id] = position.quantity
    entry_decisions: list[tuple[str, datetime]] = []
    for lot in lots:
        if lot.instrument_id == selected and lot.quantity:
            entry = local.get(lot.lot_id)
            if entry is not None:
                integer(entry.filled, 'original entry fills', 1)
                integer(entry.released_quantity, 'original released quantity')
            _require(
                lot.origin == 'MANAGED'
                and entry is not None
                and not entry.plan.reduce_only
                and entry.plan.side is lot.direction
                and entry.plan.instrument_id == selected
                and entry.plan.strategy_id == lot.strategy_id
                and entry.plan.strategy_version == lot.strategy_version
                and entry.policy == lot.policy
                and entry.plan.unit is specs[selected].unit
                and entry.reservation.account_ref == scope.account_ref
                and entry.reservation.instrument_id == selected
                and bool(entry.broker_ref)
                and entry.status in (OrderStatus.FILLED, OrderStatus.CANCELED)
                and entry.filled <= entry.plan.quantity
                and (entry.status is OrderStatus.FILLED) == (entry.filled == entry.plan.quantity)
                and entry.filled == lot.quantity + entry.released_quantity
                and entry.average_price == lot.entry_price
                and entry.reservation.quantity >= lot.quantity,
                'selected lot has no matching owned entry and reservation',
            )
            assert entry is not None
            entry_decisions.append((lot.lot_id, entry.plan.decision_at))
    _require(expected == actual, 'unrelated position mismatch')
    # Without a verified historical calendar only the current explicit session
    # can establish the trading date of a broker timestamp. Never guess by
    # civil date (UTC and futures night-session dates are not trading dates).
    sessions = (ctx.session,)
    if ctx.calendar is not None:
        _require(ctx.calendar.day_session(ctx.session.trade_date) == ctx.session, 'account trading calendar changed')
        sessions = ctx.calendar.sessions
    return reduction_evidence(obs, lots, specs[selected], receipt.external, entry_decisions=tuple(entry_decisions), sessions=sessions)


class CorrectionSurveys:
    """One active server-side dialog token; replacement or attempted use invalidates it."""

    def __init__(self) -> None:
        self._pending: _Preview | None = None

    def survey(self, ctx: ServerContext, receipt: ReadReceipt, instrument_id: str, *, now: datetime) -> tuple[str, ReductionEvidence]:
        self._pending = None
        aware(now)
        integer(ctx.state.version, 'ledger version')
        evidence = _finite_account(ctx, receipt, instrument_id, now)
        token = uuid4().hex
        self._pending = _Preview(token, ctx.scope, ctx.state.version, receipt, evidence, now, _selected_book(ctx, instrument_id))
        return token, evidence

    def confirm(
        self,
        ctx: ServerContext,
        receipt: ReadReceipt,
        *,
        token: str,
        lot_ids: tuple[str, ...],
        confirmed: bool,
        clicked_at: datetime,
        now: datetime,
        price: Decimal | None = None,
        source: PriceSource | None = None,
        recent_quote: Decimal | None = None,
    ) -> CorrectionDecision:
        """clicked_at and now are sampled server-side, before and after the second read."""
        preview, self._pending = self._pending, None
        aware(now)
        aware(clicked_at)
        _require(preview is not None, 'fresh survey required')
        assert preview is not None
        first = preview.first
        _require(
            confirmed is True
            and token == preview.token
            and ctx.scope == preview.scope
            and ctx.state.version == preview.version
            and _selected_book(ctx, preview.evidence.instrument.instrument_id) == preview.book
            and lot_ids == tuple(row.lot_id for row in preview.evidence.reductions),
            'owner confirmation, selected lots, account, connection or ledger changed',
        )
        _require(
            preview.shown_at <= clicked_at <= receipt.started
            and first.read_id != receipt.read_id
            and first.finished + _GAP <= receipt.started
            and first.started <= now <= first.started + _WINDOW
            and receipt.started_ns - first.finished_ns >= 10_000_000_000
            and receipt.finished_ns - first.started_ns <= 30_000_000_000,
            'two new complete reads separated by 10 seconds and within 30 seconds required',
        )
        evidence = _finite_account(ctx, receipt, preview.evidence.instrument.instrument_id, now)
        _require(evidence == preview.evidence and _semantics(first) == _semantics(receipt), 'evidence changed; survey again')
        if evidence.observed:
            _require(price is None and source is None, 'observed fills are not owner editable')
            declared = None
        else:
            _require(price is not None and source is not None, 'explicit owner price and classification required')
            declared = owner_price(evidence, price, source, recent_quote)
        return CorrectionDecision(evidence, ctx.scope.account_ref, ctx.state.version, now, declared)
