"""Immutable application-layer fee timeline for date-scoped close verification."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.validation import DomainError, decimal_value, identity, integer, trading_date
from .sessions import fee_fingerprint

TAIPEI = ZoneInfo('Asia/Taipei')
_HEX = frozenset('0123456789abcdef')


@dataclass(frozen=True)
class FeeTimelineEntry:
    seq: int
    action: str
    effective_day: date
    recorded_day: date
    discount: Decimal | None = None
    minimum_fee: Decimal | None = None
    tmf_fee_per_contract: Decimal | None = None
    slippage_ticks: int | None = None
    mxf_fee_per_contract: Decimal | None = None
    fee_version: str = ''
    fee_fingerprint: str = ''
    cancels_seq: int | None = None

    def __post_init__(self) -> None:
        integer(self.seq, 'fee timeline sequence', 1)
        trading_date(self.effective_day)
        trading_date(self.recorded_day)
        if self.action == 'SET':
            if self.cancels_seq is not None:
                raise DomainError('fee_schedule_invalid', 'SET row cannot cancel another row')
            decimal_value(self.discount, 'fee discount', positive=True)
            if self.discount > 1:
                raise DomainError('fee_schedule_invalid', 'fee discount out of range')
            decimal_value(self.minimum_fee, 'minimum fee', nonnegative=True)
            decimal_value(self.tmf_fee_per_contract, 'TMF fee', nonnegative=True)
            decimal_value(self.mxf_fee_per_contract, 'MXF fee', nonnegative=True)
            integer(self.slippage_ticks, 'slippage ticks', 0)
            identity(self.fee_version, 'fee version')
            if type(self.fee_fingerprint) is not str or len(self.fee_fingerprint) != 64 or any(c not in _HEX for c in self.fee_fingerprint):
                raise DomainError('fee_schedule_invalid', 'invalid fee fingerprint')
            schedule = self.fees()
            if self.fee_version != schedule.version or self.fee_fingerprint != fee_fingerprint(schedule):
                raise DomainError('fee_schedule_invalid', 'fee schedule identity mismatch')
        elif self.action == 'CANCEL':
            integer(self.cancels_seq, 'cancelled sequence', 1)
            if self.cancels_seq >= self.seq:
                raise DomainError('fee_schedule_invalid', 'cancel target must precede cancel row')
            if (
                any(
                    value is not None
                    for value in (
                        self.discount,
                        self.minimum_fee,
                        self.tmf_fee_per_contract,
                        self.slippage_ticks,
                        self.mxf_fee_per_contract,
                    )
                )
                or self.fee_version
                or self.fee_fingerprint
            ):
                raise DomainError('fee_schedule_invalid', 'CANCEL row cannot carry fee values')
        else:
            raise DomainError('fee_schedule_invalid', 'unknown fee timeline action')

    def fees(self, *, stock_kind: str = 'STOCK', day_trade: bool = False) -> FeeSchedule:
        if self.action != 'SET':
            raise DomainError('fee_schedule_invalid', 'CANCEL row has no fee schedule')
        return FeeSchedule.taiwan(
            discount=self.discount,
            minimum_fee=self.minimum_fee,
            futures_fee_per_contract=self.tmf_fee_per_contract,
            slippage_ticks=self.slippage_ticks,
            stock_kind=stock_kind,
            day_trade=day_trade,
        )


@dataclass(frozen=True)
class FeeTimeline:
    """Append-only validated schedule resolving which fees were in force on any trading day."""

    entries: tuple[FeeTimelineEntry, ...]

    def __post_init__(self) -> None:
        if type(self.entries) is not tuple or not self.entries or any(not isinstance(row, FeeTimelineEntry) for row in self.entries):
            raise DomainError('fee_schedule_invalid', 'non-empty typed fee timeline entries required')
        settled: list[FeeTimelineEntry] = []
        pending: FeeTimelineEntry | None = None
        last_recorded: date | None = None
        for index, entry in enumerate(self.entries, 1):
            if entry.seq != index:
                raise DomainError('fee_schedule_invalid', 'non-contiguous fee timeline sequence')
            if last_recorded is not None and entry.recorded_day < last_recorded:
                raise DomainError('fee_schedule_invalid', 'reordered fee timeline recorded dates')
            last_recorded = entry.recorded_day
            if pending is not None and pending.effective_day <= entry.recorded_day:
                settled.append(pending)
                pending = None
            if entry.action == 'SET':
                if index == 1:
                    if entry.effective_day > entry.recorded_day:
                        raise DomainError('fee_schedule_invalid', 'initial fee row cannot be future-dated')
                    settled.append(entry)
                elif entry.effective_day < entry.recorded_day:
                    raise DomainError('fee_schedule_invalid', 'backdated fee schedule row')
                elif entry.effective_day == entry.recorded_day:
                    if pending is not None or (settled and entry.effective_day < settled[-1].effective_day):
                        raise DomainError('fee_schedule_invalid', 'conflicting immediate fee schedule row')
                    settled.append(entry)
                else:
                    if settled and entry.effective_day <= settled[-1].effective_day:
                        raise DomainError('fee_schedule_invalid', 'non-monotonic fee effective day')
                    if pending is not None and entry.effective_day < pending.effective_day:
                        raise DomainError('fee_schedule_invalid', 'pending fee effective day moved backward')
                    pending = entry
            else:
                if (
                    pending is None
                    or entry.cancels_seq != pending.seq
                    or entry.effective_day != pending.effective_day
                    or entry.recorded_day >= pending.effective_day
                ):
                    raise DomainError('fee_schedule_invalid', 'invalid fee cancellation row')
                pending = None
        effective = tuple(settled) + ((pending,) if pending is not None else ())
        object.__setattr__(self, '_effective', effective)

    @property
    def effective_entries(self) -> tuple[FeeTimelineEntry, ...]:
        return self._effective

    def entry_for(self, day: date) -> FeeTimelineEntry | None:
        trading_date(day)
        chosen: FeeTimelineEntry | None = None
        for entry in self._effective:
            if entry.effective_day <= day:
                chosen = entry
            else:
                break
        return chosen

    def fees_for(self, day: date, *, stock_kind: str = 'STOCK', day_trade: bool = False) -> FeeSchedule | None:
        entry = self.entry_for(day)
        return entry.fees(stock_kind=stock_kind, day_trade=day_trade) if entry is not None else None

    def mxf_fee_for(self, day: date) -> Decimal | None:
        entry = self.entry_for(day)
        return entry.mxf_fee_per_contract if entry is not None else None

    def pending_after(self, day: date) -> FeeTimelineEntry | None:
        trading_date(day)
        future = tuple(entry for entry in self._effective if entry.effective_day > day)
        return future[-1] if future else None

    def rate_changed_on(self, day: date) -> bool:
        """True when a new rate took effect on `day` that differs from the immediately prior rate."""
        trading_date(day)
        current = self.entry_for(day)
        if current is None or current.effective_day != day:
            return False
        previous = self.entry_for(day - timedelta(days=1))
        if previous is None:
            return False
        return (previous.fee_fingerprint, previous.mxf_fee_per_contract) != (current.fee_fingerprint, current.mxf_fee_per_contract)


def entry_matches_costs(entry: FeeTimelineEntry | None, fees: FeeSchedule, *, mxf_fee_per_contract: Decimal | None = None) -> bool:
    if entry is None:
        return False
    if entry.fee_version != fees.version or entry.fee_fingerprint != fee_fingerprint(fees):
        return False
    if mxf_fee_per_contract is not None and entry.mxf_fee_per_contract != mxf_fee_per_contract:
        return False
    return True


def timeline_consistent_with(
    timeline: FeeTimeline | None,
    fees: FeeSchedule,
    *,
    clock_day: date | None = None,
    state_day: date | None = None,
    mxf_fee_per_contract: Decimal | None = None,
) -> bool:
    """Confirm the engine's current in-memory fees match the proved timeline; otherwise treat as unproven."""
    if timeline is None:
        return False
    anchors: list[date] = []
    if clock_day is not None:
        anchors.append(clock_day)
    if state_day is not None and (clock_day is None or state_day <= clock_day):
        anchors.append(state_day)
    if not anchors:
        return False
    return any(entry_matches_costs(timeline.entry_for(day), fees, mxf_fee_per_contract=mxf_fee_per_contract) for day in anchors)


def _engine_clock_day(engine) -> date | None:
    clock = getattr(engine, 'clock', None)
    if clock is None or not callable(getattr(clock, 'now', None)):
        return None
    return clock.now().astimezone(TAIPEI).date()


def effective_costs_for_day(engine, trade_date: date | None) -> tuple[FeeSchedule, Decimal]:
    """Return the proved fees and MXF fee for `trade_date`, or fall back to current engine fees."""
    current_fees = engine.fees
    current_mxf = getattr(engine, 'mxf_fee_per_contract', DEFAULT_MXF_FEE_PER_CONTRACT)
    timeline = getattr(engine, 'fee_timeline', None)
    if timeline is None or trade_date is None:
        return current_fees, current_mxf
    state = getattr(engine, 'state', None)
    state_day = getattr(state, 'trading_day', None)
    clock_day = _engine_clock_day(engine)
    mxf_check = getattr(engine, 'mxf_fee_per_contract', None)
    if not timeline_consistent_with(timeline, current_fees, clock_day=clock_day, state_day=state_day, mxf_fee_per_contract=mxf_check):
        return current_fees, current_mxf
    entry = timeline.entry_for(trade_date)
    if entry is None:
        return current_fees, current_mxf
    return entry.fees(), entry.mxf_fee_per_contract


def effective_fees_for_day(engine, trade_date: date | None) -> FeeSchedule:
    return effective_costs_for_day(engine, trade_date)[0]
