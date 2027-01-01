"""Explicit non-local trading-day synchronization and attested daily baselines.

No SDK, credential discovery or inferred weekdays. A closing-value provider must
normalize every configured account to the same v2 net-mark basis and attest its
source identity. Until that external evidence exists, new risk remains stopped.
"""

from dataclasses import dataclass, fields, replace
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from typing import TYPE_CHECKING

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.risk import AccountDailyBaseline
from quantlab.trading.domain.validation import DomainError, aware, decimal_value, identity, trading_date

if TYPE_CHECKING:
    from .engine import TradingEngine

BASELINE_ISSUE = 'daily_baseline_required'
PNL_BASIS = 'MARKAUTO_V2_LEDGER_NET_MARK_1'


@dataclass(frozen=True)
class SessionContext:
    trade_date: date
    kind: str
    active: bool
    opens_at: datetime
    closes_at: datetime
    calendar_id: str
    calendar_version: str


@dataclass(frozen=True)
class DailyBaselineEvidence:
    environment: Environment
    account_refs: tuple[str, ...]
    previous_trade_date: date
    trade_date: date
    calendar_id: str
    calendar_version: str
    fee_version: str
    fee_fingerprint: str
    previous_close_total_pnl: Decimal
    as_of: datetime
    source_id: str
    pnl_basis: str = PNL_BASIS
    account_previous_close: tuple[tuple[str, Decimal], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.environment, Environment) or type(self.account_refs) is not tuple or not 1 <= len(self.account_refs) <= 64:
            raise DomainError('validation_failed', 'daily baseline environment/accounts')
        for account in self.account_refs:
            identity(account, 'account reference')
        if self.account_refs != tuple(sorted(set(self.account_refs))):
            raise DomainError('validation_failed', 'baseline accounts must be uniquely sorted')
        for name in ('calendar_id', 'calendar_version', 'fee_version', 'source_id'):
            identity(getattr(self, name), name)
        for day in (self.previous_trade_date, self.trade_date):
            trading_date(day)
        if self.previous_trade_date >= self.trade_date or self.pnl_basis != PNL_BASIS:
            raise DomainError('validation_failed', 'baseline valuation basis/dates')
        if type(self.fee_fingerprint) is not str or len(self.fee_fingerprint) != 64 or any(c not in '0123456789abcdef' for c in self.fee_fingerprint):
            raise DomainError('validation_failed', 'baseline cost fingerprint')
        decimal_value(self.previous_close_total_pnl, 'previous close net mark')
        aware(self.as_of)
        _validate_account_close(self.account_previous_close, self.account_refs, self.previous_close_total_pnl)


@decimal_operation
def _validate_account_close(values: tuple[tuple[str, Decimal], ...], accounts: tuple[str, ...], total: Decimal) -> None:
    """The optional split is one exact, sorted attestation at the wire boundary."""
    if type(values) is not tuple or len(values) > 64:
        raise DomainError('validation_failed', 'account closing marks must be a bounded tuple')
    if not values:
        return  # Legacy aggregate evidence does not invent account splits.
    for row in values:
        if type(row) is not tuple or len(row) != 2:
            raise DomainError('validation_failed', 'account closing mark pair')
        decimal_value(row[1], 'account closing mark')
    if tuple(account for account, _ in values) != accounts:
        raise DomainError('validation_failed', 'closing marks must cover the exact sorted accounts')
    if sum((mark for _, mark in values), Decimal('0')) != total:
        raise DomainError('validation_failed', 'account closing marks do not sum to total')


def fee_fingerprint(fees: FeeSchedule) -> str:
    if not isinstance(fees, FeeSchedule):
        raise DomainError('validation_failed', 'typed cost schedule required')
    values = tuple((field.name, str(getattr(fees, field.name))) for field in fields(fees))
    return sha256(json.dumps(values, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def resolve_session(calendar: TradingCalendar, now: datetime, *, night_enabled: bool = False) -> SessionContext:
    aware(now)
    if not isinstance(calendar, TradingCalendar) or type(night_enabled) is not bool:
        raise DomainError('validation_failed', 'calendar/session policy')
    eligible = tuple(s for s in calendar.sessions if s.kind == 'DAY' or night_enabled)
    active = next((s for s in eligible if s.opens_at <= now <= s.closes_at), None)
    previous_days = tuple(s for s in calendar.sessions if s.kind == 'DAY' and s.opens_at <= now)
    session = active or (previous_days[-1] if previous_days else None)
    if session is None:
        raise DomainError('calendar_missing', 'no verified already-open day session')
    return SessionContext(session.trade_date, session.kind, active is not None, session.opens_at, session.closes_at, calendar.calendar_id, calendar.version)


def validate_baseline(
    evidence: DailyBaselineEvidence,
    *,
    environment: Environment,
    account_refs: tuple[str, ...],
    calendar: TradingCalendar,
    fees: FeeSchedule,
    now: datetime,
    trade_date: date,
    trusted_sources: frozenset[str],
    base_calendar: TradingCalendar | None = None,
    catalog=None,
    ledger_id: str = '',
    rollover_witnesses: tuple = (),
    rollover_kinds=None,
    fee_timeline=None,
    mxf_fee_per_contract: Decimal | None = None,
) -> None:
    from .rollover_witness import RolloverKind, judging_calendar

    aware(now)
    trading_date(trade_date)
    if not isinstance(calendar, TradingCalendar) or not isinstance(fees, FeeSchedule) or type(account_refs) is not tuple or not account_refs:
        raise DomainError('validation_failed', 'typed baseline validation context required')
    if not isinstance(evidence, DailyBaselineEvidence) or environment is Environment.LOCAL:
        raise DomainError(BASELINE_ISSUE, 'non-local typed baseline evidence required')
    if type(trusted_sources) is not frozenset or evidence.source_id not in trusted_sources:
        raise DomainError(BASELINE_ISSUE, 'closing source is not attested by the trusted provider')
    if evidence.environment is not environment or evidence.account_refs != tuple(sorted(account_refs)):
        raise DomainError(BASELINE_ISSUE, 'every configured account and environment must match')
    if evidence.trade_date != trade_date:
        raise DomainError(BASELINE_ISSUE, 'baseline date/calendar identity mismatch')
    kinds = frozenset((RolloverKind.PREVIOUS_DAY, RolloverKind.SAME_DAY)) if rollover_kinds is None else rollover_kinds
    judged = judging_calendar(
        base_calendar=base_calendar,
        catalog=catalog,
        current_calendar=calendar,
        sealed_calendar_id=evidence.calendar_id,
        sealed_calendar_version=evidence.calendar_version,
        sealed_day=evidence.previous_trade_date,
        target_day=trade_date,
        ledger_id=ledger_id,
        account_ref=None,
        market=None,
        allowed_kinds=kinds,
        witnesses=rollover_witnesses,
    )
    if judged is None:
        raise DomainError(BASELINE_ISSUE, 'baseline date/calendar identity mismatch')
    index = judged.index(trade_date)
    if index == 0 or evidence.previous_trade_date != judged.days[index - 1]:
        raise DomainError(BASELINE_ISSUE, 'baseline does not cover the previous verified trading day')
    close = judged.day_session(evidence.previous_trade_date).closes_at
    if evidence.as_of != close or evidence.as_of > aware(now):
        raise DomainError(BASELINE_ISSUE, 'baseline must value the exact prior day close')
    expected_fees = fees
    if fee_timeline is not None:
        from .fee_timeline import TAIPEI, timeline_consistent_with

        clock_day = now.astimezone(TAIPEI).date()
        if timeline_consistent_with(fee_timeline, fees, clock_day=max(clock_day, trade_date), state_day=trade_date, mxf_fee_per_contract=mxf_fee_per_contract):
            prior_fees = fee_timeline.fees_for(evidence.previous_trade_date)
            if prior_fees is not None:
                expected_fees = prior_fees
    if evidence.fee_version != expected_fees.version or evidence.fee_fingerprint != fee_fingerprint(expected_fees):
        raise DomainError(BASELINE_ISSUE, 'baseline cost values changed, including same-version changes')


def _matches_committed_baseline(engine: 'TradingEngine', context: SessionContext) -> bool:
    from .rollover_witness import engine_ledger_id, engine_witnesses

    evidence = engine.state.daily_baseline_evidence
    if evidence is None or not isinstance(engine.state.daily_baseline_pnl, Decimal) or engine.state.daily_baseline_pnl != evidence.previous_close_total_pnl:
        return False
    try:
        # Only confirm_daily_baseline writes this durable attestation. Public IPC
        # has no command that can provide evidence or clear the required latch.
        validate_baseline(
            evidence,
            environment=engine.configuration.environment,
            account_refs=tuple(engine.gateways),
            calendar=engine.calendar,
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
        return True
    except DomainError:
        return False


def synchronize_session(engine: 'TradingEngine') -> bool:
    with engine.lock:
        return _synchronize_session(engine)


def _synchronize_session(engine: 'TradingEngine') -> bool:
    if engine.configuration.environment is Environment.LOCAL:
        return False  # Local lab dates advance only through their explicit control.
    calendar = engine.calendar
    if engine.state.manual_books and any(row.parameters is not None for row in engine.state.strategies):
        from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
        from quantlab.trading.domain.strategy import is_index_future_contract
        from quantlab.trading.domain.models import Market

        calendar = automatic_day_calendar(
            calendar, tuple(spec for spec in engine.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
        )
    context = resolve_session(calendar, engine.clock.now(), night_enabled=engine.state.settings.night_enabled)
    state = engine.state
    # A new ledger starts with the date of the clock, which is no trading day yet before the opening or on a holiday.
    # Until a session was synchronized once there is no day the clock could have gone back from.
    unsynchronized = set(state.events) == {'startup_reconciliation_required'} and len(state.events) == state.version
    rollback = context.trade_date < state.trading_day and not unsynchronized
    required = rollback or state.daily_baseline_required or not _matches_committed_baseline(engine, context)
    changed = context.trade_date != state.trading_day
    if not changed and required == state.daily_baseline_required:
        return False
    issues = tuple(sorted(set((*state.issues, BASELINE_ISSUE, *(('state_conflict',) if rollback else ())))))
    if rollback and state.daily_baseline_required and state.stopped and issues == state.issues:
        return False
    engine._persist(
        'broker_session_baseline_required',
        replace(
            state,
            trading_day=state.trading_day if rollback else context.trade_date,
            daily_baseline_required=True,
            stopped=True,
            reconciled=False,
            issues=issues,
        ),
    )
    # Previous baseline/PnL and every dated daily lock intentionally remain intact.
    return True


def assert_daily_baseline(engine: 'TradingEngine') -> None:
    if engine.configuration.environment is Environment.LOCAL:
        return
    synchronize_session(engine)
    context = resolve_session(engine.calendar, engine.clock.now(), night_enabled=engine.state.settings.night_enabled)
    if engine.state.daily_baseline_required or engine.state.trading_day != context.trade_date or not _matches_committed_baseline(engine, context):
        raise DomainError(BASELINE_ISSUE, 'new risk waits for an attested previous-close baseline')


@decimal_operation
def confirm_daily_baseline(engine: 'TradingEngine', evidence: DailyBaselineEvidence, *, trusted_sources: frozenset[str]) -> None:
    with engine.lock:
        _confirm_daily_baseline(engine, evidence, trusted_sources=trusted_sources)


def _confirm_daily_baseline(engine: 'TradingEngine', evidence: DailyBaselineEvidence, *, trusted_sources: frozenset[str]) -> None:
    from .events import reconcile
    from .rollover_witness import engine_ledger_id, engine_witnesses
    from .workflows import total_mark
    from .account_risk import m2_account_refs

    synchronize_session(engine)
    context = resolve_session(engine.calendar, engine.clock.now(), night_enabled=engine.state.settings.night_enabled)
    if engine.state.trading_day != context.trade_date:
        raise DomainError(BASELINE_ISSUE, 'clock/calendar rollback requires investigation')
    validate_baseline(
        evidence,
        environment=engine.configuration.environment,
        account_refs=tuple(engine.gateways),
        calendar=engine.calendar,
        fees=engine.fees,
        now=engine.clock.now(),
        trade_date=context.trade_date,
        trusted_sources=trusted_sources,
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
    account_baselines = engine.state.account_daily_baselines
    for account, previous_close in splits:
        previous = next((row for row in account_baselines if row.account_ref == account and row.trade_date == context.trade_date), None)
        if previous is not None:
            if previous.previous_close_pnl != previous_close:
                raise DomainError('state_conflict', 'an account closing baseline is immutable within its trading day')
            continue
        account_baselines = (
            *tuple(row for row in account_baselines if row.account_ref != account),
            AccountDailyBaseline(account, context.trade_date, previous_close, evidence.source_id),
        )
    # Reconcile only account facts; a required baseline remains a separate issue.
    reconcile(engine)
    if not engine.state.reconciled:
        raise DomainError('reconciliation_required', 'fresh account reconciliation required')
    current = total_mark(engine)  # Unknown/stale open-position marks cannot become 0.
    pnl = current - evidence.previous_close_total_pnl
    locks = engine.state.daily_locks
    if -pnl >= Decimal('100000') * engine.state.settings.daily_loss_fraction and context.trade_date not in locks:
        locks = (*locks, context.trade_date)
    issues = tuple(code for code in engine.state.issues if code != BASELINE_ISSUE)
    proven = {row.account_ref for row in account_baselines if row.trade_date == context.trade_date}
    if m2_account_refs(engine) <= proven:
        issues = tuple(code for code in issues if code != 'account_daily_baseline_required')
    else:
        issues = tuple(sorted(set((*issues, 'account_daily_baseline_required'))))
    engine._persist(
        'daily_baseline_attested',
        replace(
            engine.state,
            daily_baseline_required=False,
            daily_baseline_evidence=evidence,
            daily_baseline_pnl=evidence.previous_close_total_pnl,
            daily_pnl=pnl,
            daily_locks=locks,
            stopped=True,
            issues=issues,
            account_daily_baselines=account_baselines,
        ),
    )
