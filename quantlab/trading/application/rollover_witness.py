"""Immutable in-memory rollover witness and shared calendar-seal judge.

Runtime computes rollover evidence off-lock using the frozen comparators and
publishes RolloverWitness values here. Nothing in this module is persisted or
imports runtime/storage/SDK layers.
"""

from dataclasses import dataclass
from datetime import date
from enum import Enum
from hashlib import sha256

from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.models import Market
from quantlab.trading.domain.strategy import index_future_product, is_index_future_contract
from quantlab.trading.domain.validation import DomainError, identity, trading_date

from .context import Catalog


class RolloverKind(str, Enum):
    PREVIOUS_DAY = 'PREVIOUS_DAY'
    SAME_DAY = 'SAME_DAY'


@dataclass(frozen=True)
class RolloverWitness:
    """In-memory attestation that only newly listed index-future months joined."""

    ledger_id: str
    account_ref: str | None  # None means the ledger-wide DAY envelope.
    sealed_calendar_id: str
    sealed_calendar_version: str
    sealed_day: date
    target_day: date
    kind: RolloverKind
    added_instrument_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        identity(self.ledger_id, 'ledger_id')
        if self.account_ref is not None:
            identity(self.account_ref, 'account_ref')
        identity(self.sealed_calendar_id, 'sealed_calendar_id')
        identity(self.sealed_calendar_version, 'sealed_calendar_version')
        trading_date(self.sealed_day)
        trading_date(self.target_day)
        if not isinstance(self.kind, RolloverKind):
            raise DomainError('validation_failed', 'rollover witness kind')
        if self.kind is RolloverKind.PREVIOUS_DAY and self.sealed_day >= self.target_day:
            raise DomainError('validation_failed', 'previous-day witness must precede target day')
        if self.kind is RolloverKind.SAME_DAY and (self.sealed_day != self.target_day or self.account_ref is not None):
            raise DomainError('validation_failed', 'same-day witness applies to ledger-wide current day only')
        if type(self.added_instrument_ids) is not tuple or not 1 <= len(self.added_instrument_ids) <= 100:
            raise DomainError('validation_failed', 'bounded added instrument ids required')
        for item in self.added_instrument_ids:
            identity(item, 'added instrument_id')
        if self.added_instrument_ids != tuple(sorted(set(self.added_instrument_ids))):
            raise DomainError('validation_failed', 'added instrument ids must be uniquely sorted')


def engine_ledger_id(engine) -> str:
    """In-memory identity for one open ledger session; never persisted."""
    explicit = getattr(engine, 'rollover_ledger_id', '')
    if type(explicit) is str and explicit.strip():
        return explicit
    journal = getattr(engine, 'journal', None)
    if journal is None:
        return ''
    fence = getattr(journal, 'fence', None)
    path = getattr(journal, 'path', None)
    if fence is not None:
        raw = f'{fence.scope}\0{fence.owner}\0{fence.generation}\0{path or ""}'
        return sha256(raw.encode('utf-8')).hexdigest()
    return f'journal-{id(journal)}'


def engine_witnesses(engine) -> tuple[RolloverWitness, ...]:
    raw = getattr(engine, 'rollover_witnesses', ())
    return raw if type(raw) is tuple else ()


def _account_market_cached(engine, reference: str) -> Market | None:
    state = getattr(engine, 'state', None)
    if state is not None:
        for book in getattr(state, 'manual_books', ()):
            if book.account_ref == reference and book.market is not None:
                return book.market
    cached = getattr(engine, 'manual_markets', None)
    if isinstance(cached, dict) or hasattr(cached, 'get'):
        market = cached.get(reference)
        if isinstance(market, Market):
            return market
    return None


def judging_calendar(
    *,
    base_calendar: TradingCalendar,
    catalog: Catalog,
    current_calendar: TradingCalendar,
    sealed_calendar_id: str,
    sealed_calendar_version: str,
    sealed_day: date,
    target_day: date,
    ledger_id: str,
    account_ref: str | None,
    market: Market | None,
    allowed_kinds: frozenset[RolloverKind],
    witnesses: tuple[RolloverWitness, ...],
) -> TradingCalendar | None:
    """Return the calendar that judges a seal, or None if refused.

    Checks exact identity first, unchanged. Only on mismatch with a matching
    witness does it recompute the calendar from the CURRENT catalog minus the
    witness's added ids and require exact identity equality with the seal.
    """
    if (sealed_calendar_id, sealed_calendar_version) == (current_calendar.calendar_id, current_calendar.version):
        return current_calendar
    if (account_ref is None) != (market is None):
        return None
    if market is Market.STOCK or not ledger_id or type(witnesses) is not tuple or not witnesses:
        return None
    if not isinstance(base_calendar, TradingCalendar) or not isinstance(catalog, Catalog):
        return None
    matches = tuple(
        row
        for row in witnesses
        if isinstance(row, RolloverWitness)
        and row.ledger_id == ledger_id
        and row.account_ref == account_ref
        and row.sealed_calendar_id == sealed_calendar_id
        and row.sealed_calendar_version == sealed_calendar_version
        and row.target_day == target_day
        and row.kind in allowed_kinds
        and (
            (row.kind is RolloverKind.PREVIOUS_DAY and row.sealed_day == sealed_day)
            or (row.kind is RolloverKind.SAME_DAY and row.sealed_day == target_day and account_ref is None and market is None)
        )
    )
    if not matches:
        return None
    if len({row.added_instrument_ids for row in matches}) != 1:
        return None
    witness = matches[0]
    by_id = {spec.instrument_id: spec for spec in catalog.instruments}
    added_specs = []
    for instrument_id in witness.added_instrument_ids:
        spec = by_id.get(instrument_id)
        if spec is None or not is_index_future_contract(spec) or spec.expiry is None or spec.expiry <= target_day:
            return None
        added_specs.append(spec)
    added = frozenset(witness.added_instrument_ids)
    reduced_specs = tuple(
        spec
        for spec in catalog.instruments
        if spec.instrument_id not in added
        and (spec.market is Market.STOCK or is_index_future_contract(spec))
        and (market is None or spec.market is market)
    )
    if not reduced_specs:
        return None
    old_futures = [
        (product, spec.delivery_month)
        for spec in reduced_specs
        if spec.market is Market.INDEX_FUTURE
        and (product := index_future_product(spec)) is not None
        and spec.delivery_month is not None
    ]
    for spec in added_specs:
        product = index_future_product(spec)
        if product is None or spec.delivery_month is None:
            return None
        same_root = [month for prod, month in old_futures if (prod.exchange, prod.root) == (product.exchange, product.root)]
        if not same_root or spec.delivery_month <= max(*same_root, witness.sealed_day.strftime('%Y%m')):
            return None
    try:
        reduced = automatic_day_calendar(base_calendar, reduced_specs)
    except DomainError:
        return None
    if (reduced.calendar_id, reduced.version) != (sealed_calendar_id, sealed_calendar_version):
        return None
    if reduced.days != current_calendar.days or target_day not in reduced.days:
        return None
    try:
        if witness.kind is RolloverKind.PREVIOUS_DAY:
            if reduced.advance(sealed_day, 1) != target_day or current_calendar.advance(sealed_day, 1) != target_day:
                return None
        else:
            if reduced.day_session(target_day) != current_calendar.day_session(target_day):
                return None
    except DomainError:
        return None
    return reduced


def judge_envelope_rollover(
    *,
    base_calendar: TradingCalendar,
    catalog: Catalog,
    current_calendar: TradingCalendar,
    sealed_day: date,
    target_day: date,
    ledger_id: str,
    witnesses: tuple[RolloverWitness, ...],
    expected_added: frozenset[str],
) -> TradingCalendar | None:
    """Resolve the ledger-wide envelope calendar for a previous-day rollover."""
    if not ledger_id or not expected_added or type(witnesses) is not tuple:
        return None
    candidates = tuple(
        row
        for row in witnesses
        if isinstance(row, RolloverWitness)
        and row.ledger_id == ledger_id
        and row.account_ref is None
        and row.kind is RolloverKind.PREVIOUS_DAY
        and row.sealed_day == sealed_day
        and row.target_day == target_day
        and frozenset(row.added_instrument_ids) == expected_added
    )
    if not candidates or len({(row.sealed_calendar_id, row.sealed_calendar_version) for row in candidates}) != 1:
        return None
    chosen = candidates[0]
    return judging_calendar(
        base_calendar=base_calendar,
        catalog=catalog,
        current_calendar=current_calendar,
        sealed_calendar_id=chosen.sealed_calendar_id,
        sealed_calendar_version=chosen.sealed_calendar_version,
        sealed_day=sealed_day,
        target_day=target_day,
        ledger_id=ledger_id,
        account_ref=None,
        market=None,
        allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY,)),
        witnesses=witnesses,
    )


def rollover_accepted_for_day(engine) -> bool:
    """True only when a live witness on engine genuinely verifies a current mismatch."""
    witnesses = engine_witnesses(engine)
    ledger_id = engine_ledger_id(engine)
    if not witnesses or not ledger_id:
        return False
    state = engine.state
    day = state.trading_day
    supported = tuple(spec for spec in engine.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
    if not supported:
        return False
    try:
        envelope = automatic_day_calendar(engine.calendar, supported)
    except DomainError:
        return False
    evidence = state.automatic_daily_evidence
    if evidence is not None and evidence.trade_date == day and (evidence.calendar_id, evidence.calendar_version) != (envelope.calendar_id, envelope.version):
        judged = judging_calendar(
            base_calendar=engine.calendar,
            catalog=engine.catalog,
            current_calendar=envelope,
            sealed_calendar_id=evidence.calendar_id,
            sealed_calendar_version=evidence.calendar_version,
            sealed_day=evidence.previous_trade_date,
            target_day=day,
            ledger_id=ledger_id,
            account_ref=None,
            market=None,
            allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY, RolloverKind.SAME_DAY)),
            witnesses=witnesses,
        )
        if judged is not None:
            return True
    if day not in envelope.days:
        return False
    index = envelope.index(day)
    if index == 0:
        return False
    previous = envelope.days[index - 1]
    for close in state.daily_account_closes:
        if close.trade_date != previous or close.invalidated:
            continue
        market = _account_market_cached(engine, close.account_ref)
        if market is not Market.INDEX_FUTURE:
            continue
        fut_specs = tuple(spec for spec in supported if spec.market is Market.INDEX_FUTURE)
        if not fut_specs:
            continue
        try:
            account_cal = automatic_day_calendar(engine.calendar, fut_specs)
        except DomainError:
            continue
        if (close.calendar_id, close.calendar_version) == (account_cal.calendar_id, account_cal.version):
            continue
        judged = judging_calendar(
            base_calendar=engine.calendar,
            catalog=engine.catalog,
            current_calendar=account_cal,
            sealed_calendar_id=close.calendar_id,
            sealed_calendar_version=close.calendar_version,
            sealed_day=previous,
            target_day=day,
            ledger_id=ledger_id,
            account_ref=close.account_ref,
            market=market,
            allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY,)),
            witnesses=witnesses,
        )
        if judged is not None:
            return True
    return False
