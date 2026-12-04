"""Pure domain rules for Taiwan single-stock futures intraday research.

Uses TAIFEX official price-band schedules (including the 2026-07-06 tick reform)
and App domain primitives (InstrumentSpec, PriceBand, FeeSchedule, LiveBar).
No I/O, storage, broker or network dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from .arithmetic import decimal_operation
from .costs import FeeSchedule
from .live_bars import LiveBar
from .models import InstrumentSpec, Market, PriceBand, QuantityUnit, Side
from .validation import DomainError, aware, decimal_value, identity, integer, trading_date

TAIPEI = ZoneInfo('Asia/Taipei')
STOCK_FUTURE_TICK_REFORM_DATE = date(2026, 7, 6)

# TAIFEX single-stock futures tick bands before 2026-07-06.
STOCK_FUTURE_BANDS_PRE_20260706: tuple[PriceBand, ...] = tuple(
    PriceBand(Decimal(low), None if high is None else Decimal(high), Decimal(tick))
    for low, high, tick in (
        ('0', '10', '0.01'),
        ('10', '50', '0.05'),
        ('50', '100', '0.1'),
        ('100', '500', '0.5'),
        ('500', '1000', '1'),
        ('1000', None, '5'),
    )
)

# TAIFEX single-stock futures tick bands effective 2026-07-06 (1 TWD tick extended to 2,500).
STOCK_FUTURE_BANDS_20260706: tuple[PriceBand, ...] = tuple(
    PriceBand(Decimal(low), None if high is None else Decimal(high), Decimal(tick))
    for low, high, tick in (
        ('0', '10', '0.01'),
        ('10', '50', '0.05'),
        ('50', '100', '0.1'),
        ('100', '500', '0.5'),
        ('500', '2500', '1'),
        ('2500', None, '5'),
    )
)

# Regular TAIFEX stock-futures day session: 08:45-13:45 Taipei (last 1m bar starts 13:44).
DAY_OPEN_MINUTE = 8 * 60 + 45
DAY_CLOSE_MINUTE = 13 * 60 + 45


def stock_future_price_bands(trade_date: date) -> tuple[PriceBand, ...]:
    """Return the official TAIFEX stock-future tick bands effective on ``trade_date``."""
    trading_date(trade_date)
    if trade_date >= STOCK_FUTURE_TICK_REFORM_DATE:
        return STOCK_FUTURE_BANDS_20260706
    return STOCK_FUTURE_BANDS_PRE_20260706


def stock_future_tick_rule_id(trade_date: date) -> str:
    trading_date(trade_date)
    return 'taifex-stkf-20260706-v1' if trade_date >= STOCK_FUTURE_TICK_REFORM_DATE else 'taifex-stkf-pre-20260706-v1'


@dataclass(frozen=True)
class StockFutureSpecRecord:
    """Standard TAIFEX stock-future specification row (continuous front-month research metadata)."""

    instrument_id: str
    product: str
    underlying_code: str
    underlying_name: str
    multiplier_shares: int
    day_session: str = '8:45~13:45'
    night_session: str = '-'

    def __post_init__(self) -> None:
        identity(self.instrument_id, 'instrument_id')
        identity(self.product, 'product')
        identity(self.underlying_code, 'underlying_code')
        identity(self.underlying_name, 'underlying_name')
        integer(self.multiplier_shares, 'multiplier_shares', 1)
        if not self.instrument_id.startswith('TAIFEX:'):
            raise DomainError('validation_failed', 'stock future instrument_id must start with TAIFEX:')
        if not isinstance(self.day_session, str) or not isinstance(self.night_session, str):
            raise DomainError('validation_failed', 'session strings required')

    @property
    def is_mini(self) -> bool:
        return self.multiplier_shares < 2000

    def instrument_spec(
        self,
        trade_date: date,
        *,
        effective_at: datetime,
        delivery_month: str = '209912',
        expiry: date = date(2099, 12, 31),
        margin: Decimal | None = None,
    ) -> InstrumentSpec:
        """Build a date-accurate App InstrumentSpec with official TAIFEX tick bands."""
        aware(effective_at, 'effective_at')
        bands = stock_future_price_bands(trade_date)
        return InstrumentSpec(
            instrument_id=self.instrument_id,
            market=Market.STOCK_FUTURE,
            currency='TWD',
            unit=QuantityUnit.CONTRACT,
            lot_size=1,
            multiplier=Decimal(self.multiplier_shares),
            tick_size=bands[0].tick,
            underlying=self.underlying_code,
            version=stock_future_tick_rule_id(trade_date),
            source='TAIFEX_STOCK_LISTS',
            effective_at=effective_at,
            expiry=expiry,
            margin=margin,
            exchange='TAIFEX',
            delivery_month=delivery_month,
            tick_rule_id=stock_future_tick_rule_id(trade_date),
            calendar_id='taifex-day-session-v1',
            settlement_rule_id='taifex-intraday-flat-v1',
            corporate_action_version='standard-contract-r1-v1',
            price_bands=bands,
        )


def parse_stock_future_specs(payload: Mapping[str, object]) -> dict[str, StockFutureSpecRecord]:
    """Parse ``stock_futures_specs.json`` into validated ``StockFutureSpecRecord`` entries."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get('contracts'), list):
        raise DomainError('validation_failed', 'stock_futures_specs payload requires contracts list')
    result: dict[str, StockFutureSpecRecord] = {}
    for row in payload['contracts']:
        if not isinstance(row, Mapping):
            raise DomainError('validation_failed', 'each contract spec must be an object')
        record = StockFutureSpecRecord(
            instrument_id=row['instrument_id'],  # type: ignore[arg-type]
            product=row['product'],  # type: ignore[arg-type]
            underlying_code=row['underlying_code'],  # type: ignore[arg-type]
            underlying_name=row['underlying_name'],  # type: ignore[arg-type]
            multiplier_shares=row['multiplier_shares'],  # type: ignore[arg-type]
            day_session=row.get('day_session', '8:45~13:45'),  # type: ignore[arg-type]
            night_session=row.get('night_session', '-'),  # type: ignore[arg-type]
        )
        if record.instrument_id in result:
            raise DomainError('validation_failed', f'duplicate stock future spec {record.instrument_id}')
        result[record.instrument_id] = record
    if not result:
        raise DomainError('validation_failed', 'empty stock_futures_specs payload')
    return result


def third_wednesday(year: int, month: int) -> date:
    """Return TAIFEX's standard monthly final settlement date (third Wednesday)."""
    integer(year, 'year', 1990)
    integer(month, 'month', 1)
    if month > 12:
        raise DomainError('validation_failed', 'month must be in 1..12')
    first = date(year, month, 1)
    # Wednesday is weekday 2 (Mon=0, Tue=1, Wed=2)
    days_until_wed = (2 - first.weekday()) % 7
    return first + timedelta(days=days_until_wed + 14)


def is_stock_future_expiry_date(
    trade_date: date,
    *,
    expiry_dates: frozenset[date] = frozenset(),
    expiry_overrides: tuple[tuple[str, date], ...] = (),
    use_third_wednesday_default: bool = True,
) -> bool:
    """Return True if ``trade_date`` is a TAIFEX stock-future final settlement day.

    When ``use_third_wednesday_default`` is True (the default), every month's
    third Wednesday is treated as an expiry day unless that ``YYYY-MM`` month
    appears in ``expiry_overrides`` (for example, holiday postponements such as
    ``('2026-02', date(2026, 2, 23))``). Any date in ``expiry_dates`` is always
    treated as an expiry day.
    """
    trading_date(trade_date)
    if trade_date in expiry_dates:
        return True
    month_key = f'{trade_date.year:04d}-{trade_date.month:02d}'
    override_map = dict(expiry_overrides)
    if month_key in override_map:
        return trade_date == override_map[month_key]
    if use_third_wednesday_default:
        return trade_date == third_wednesday(trade_date.year, trade_date.month)
    return False


@decimal_operation
def stock_future_fee_schedule(
    spec_record: StockFutureSpecRecord,
    *,
    standard_fee: Decimal = Decimal('50'),
    mini_fee: Decimal = Decimal('30'),
    slippage_ticks: int = 1,
) -> FeeSchedule:
    """Build an immutable FeeSchedule bound to standard (2,000-share) vs mini (100-share) contract type."""
    if not isinstance(spec_record, StockFutureSpecRecord):
        raise DomainError('validation_failed', 'StockFutureSpecRecord required')
    decimal_value(standard_fee, 'standard_fee', nonnegative=True)
    decimal_value(mini_fee, 'mini_fee', nonnegative=True)
    integer(slippage_ticks, 'slippage_ticks', 0)
    per_contract = mini_fee if spec_record.is_mini else standard_fee
    return FeeSchedule.taiwan(futures_fee_per_contract=per_contract, slippage_ticks=slippage_ticks)


@dataclass(frozen=True)
class StockFutureIntradaySettings:
    """Explicit intraday research parameters for single-stock futures."""

    interval: str = '1m'
    initial_cash: Decimal = Decimal('1000000')
    risk_fraction: Decimal = Decimal('0.01')
    max_margin_fraction: Decimal = Decimal('0.50')
    margin_rate: Decimal = Decimal('0.2025')
    cutoff_minute: int = 13 * 60 + 35
    expiry_cutoff_minute: int = 13 * 60 + 20
    expiry_dates: frozenset[date] = frozenset()
    expiry_overrides: tuple[tuple[str, date], ...] = ()
    use_third_wednesday_default: bool = True
    min_holding_bars: int = 1
    max_holding_bars: int = 240
    protective_stop_pct: Decimal | None = None
    fixed_contracts: int | None = None
    lookback_bars: int = 21
    same_day_history_only: bool = True

    def __post_init__(self) -> None:
        if self.interval not in ('1m', '5m'):
            raise DomainError('validation_failed', 'stock future interval must be 1m or 5m')
        decimal_value(self.initial_cash, 'initial_cash', positive=True)
        decimal_value(self.risk_fraction, 'risk_fraction', positive=True)
        decimal_value(self.max_margin_fraction, 'max_margin_fraction', positive=True)
        decimal_value(self.margin_rate, 'margin_rate', positive=True)
        if self.risk_fraction > Decimal('1') or self.max_margin_fraction > Decimal('1') or self.margin_rate > Decimal('1'):
            raise DomainError('validation_failed', 'fractions must not exceed 1')
        integer(self.cutoff_minute, 'cutoff_minute', DAY_OPEN_MINUTE + 1)
        integer(self.expiry_cutoff_minute, 'expiry_cutoff_minute', DAY_OPEN_MINUTE + 1)
        if self.cutoff_minute >= DAY_CLOSE_MINUTE or self.expiry_cutoff_minute >= DAY_CLOSE_MINUTE:
            raise DomainError('validation_failed', 'intraday cutoff must precede 13:45 day close')
        if not isinstance(self.expiry_dates, frozenset) or any(type(d) is not date for d in self.expiry_dates):
            raise DomainError('validation_failed', 'expiry_dates must be frozenset of date')
        if type(self.expiry_overrides) is not tuple:
            raise DomainError('validation_failed', 'expiry_overrides must be tuple of (YYYY-MM, date)')
        seen_months: set[str] = set()
        for item in self.expiry_overrides:
            if (
                type(item) is not tuple
                or len(item) != 2
                or type(item[0]) is not str
                or not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])', item[0])
                or type(item[1]) is not date
            ):
                raise DomainError('validation_failed', 'expiry_overrides entries must be (YYYY-MM, date)')
            if item[0] in seen_months:
                raise DomainError('validation_failed', f'duplicate expiry override month {item[0]}')
            seen_months.add(item[0])
        if type(self.use_third_wednesday_default) is not bool:
            raise DomainError('validation_failed', 'use_third_wednesday_default must be boolean')
        integer(self.min_holding_bars, 'min_holding_bars', 0)
        integer(self.max_holding_bars, 'max_holding_bars', 1)
        if self.min_holding_bars > self.max_holding_bars:
            raise DomainError('validation_failed', 'min_holding_bars cannot exceed max_holding_bars')
        if self.protective_stop_pct is not None:
            decimal_value(self.protective_stop_pct, 'protective_stop_pct', positive=True)
            if self.protective_stop_pct >= Decimal('1'):
                raise DomainError('validation_failed', 'protective_stop_pct must be below 1')
        if self.fixed_contracts is not None:
            integer(self.fixed_contracts, 'fixed_contracts', 1)
        integer(self.lookback_bars, 'lookback_bars', 6)
        if type(self.same_day_history_only) is not bool:
            raise DomainError('validation_failed', 'same_day_history_only must be boolean')


@decimal_operation
def adverse_fill_price(spec: InstrumentSpec, reference: Decimal, side_sign: int, slippage_ticks: int) -> Decimal:
    """Shift ``reference`` adversely by ``slippage_ticks`` along ``spec`` price bands.

    If ``reference`` lies off-grid (for example a stop trigger or historical
    adjusted quote), round outward in the adverse direction before shifting so
    execution friction is never understated.
    """
    decimal_value(reference, 'reference', positive=True)
    if side_sign not in (-1, 1):
        raise DomainError('validation_failed', 'side_sign must be -1 or 1')
    integer(slippage_ticks, 'slippage_ticks', 0)
    if slippage_ticks == 0:
        return reference
    upwards = side_sign > 0
    tick = spec.tick_for(reference)
    if reference % tick == 0:
        return spec.shift_ticks(reference, side_sign * slippage_ticks)
    aligned = spec.round_price(reference, up=upwards)
    return spec.shift_ticks(aligned, side_sign * slippage_ticks)


@decimal_operation
def risk_sized_contracts(
    spec: InstrumentSpec,
    fees: FeeSchedule,
    *,
    entry_price: Decimal,
    stop_price: Decimal,
    side: Side,
    equity: Decimal,
    risk_fraction: Decimal,
    margin_rate: Decimal,
    max_margin_fraction: Decimal,
) -> int:
    """Floor contract count so planned stop loss <= equity*risk_fraction and margin <= cap.

    Uses ``FeeSchedule.loss_at_stop`` (stop distance + round-trip fees/taxes +
    price-band slippage) so sizing is 100% consistent with App cost authority.
    """
    decimal_value(entry_price, 'entry_price', positive=True)
    decimal_value(stop_price, 'stop_price', positive=True)
    decimal_value(equity, 'equity')
    if equity <= 0 or entry_price == stop_price:
        return 0
    risk_budget = equity * risk_fraction
    margin_budget = equity * max_margin_fraction
    unit_margin = entry_price * spec.multiplier * margin_rate
    if unit_margin <= 0:
        return 0

    # Upper bound from margin alone, then binary search for exact all-in feasibility.
    upper = int(margin_budget // unit_margin)
    if upper <= 0:
        return 0

    def feasible(qty: int) -> bool:
        if qty <= 0:
            return True
        if fees.loss_at_stop(spec, entry_price, stop_price, qty, side) > risk_budget:
            return False
        required_margin = unit_margin * qty + fees.transaction(spec, side, entry_price, qty)
        return required_margin <= margin_budget

    low, high = 0, upper
    while low < high:
        mid = (low + high + 1) // 2
        if feasible(mid):
            low = mid
        else:
            high = mid - 1
    return low


def aggregate_day_minutes(bars: tuple[LiveBar, ...], interval: str = '1m') -> tuple[LiveBar, ...]:
    """Filter to valid regular DAY-session bars and optionally bucket into sparse 5m bars.

    Excludes NIGHT sessions and post-13:45 boundary rows. Never fabricates bars
    for minutes with zero trades.
    """
    if interval not in ('1m', '5m'):
        raise DomainError('validation_failed', 'interval must be 1m or 5m')
    if type(bars) is not tuple:
        raise DomainError('validation_failed', 'bars must be a tuple of LiveBar')

    day_bars: list[LiveBar] = []
    previous_start: datetime | None = None
    expected_instrument: str | None = None

    for bar in bars:
        if not isinstance(bar, LiveBar):
            raise DomainError('validation_failed', 'LiveBar required')
        if expected_instrument is None:
            expected_instrument = bar.instrument_id
        elif bar.instrument_id != expected_instrument:
            raise DomainError('validation_failed', 'single instrument required')
        if bar.session != 'DAY':
            continue
        aware(bar.start, 'bar.start')
        aware(bar.end, 'bar.end')
        if bar.end <= bar.start:
            raise DomainError('validation_failed', 'bar end must follow start')
        local_start = bar.start.astimezone(TAIPEI)
        hm = local_start.hour * 60 + local_start.minute
        if not (DAY_OPEN_MINUTE <= hm < DAY_CLOSE_MINUTE):
            continue
        if previous_start is not None and bar.start <= previous_start:
            raise DomainError('validation_failed', 'bars must be strictly chronological')
        previous_start = bar.start
        for val in (bar.open, bar.high, bar.low, bar.close):
            decimal_value(val, 'bar price', positive=True)
        if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close) or bar.low > bar.high:
            raise DomainError('validation_failed', 'inconsistent bar OHLC')
        integer(bar.volume, 'bar volume', 0)
        day_bars.append(bar)

    if interval == '1m' or not day_bars:
        return tuple(day_bars)

    width = timedelta(minutes=5)
    buckets: list[LiveBar] = []
    group: list[LiveBar] = []
    current_key: tuple[date, int] | None = None

    def flush(items: list[LiveBar], bucket_index: int) -> None:
        first = items[0]
        day_open = datetime(first.trade_date.year, first.trade_date.month, first.trade_date.day, 8, 45, tzinfo=TAIPEI).astimezone(first.start.tzinfo)
        bucket_start = day_open + bucket_index * width
        bucket_end = bucket_start + width
        buckets.append(
            LiveBar(
                instrument_id=first.instrument_id,
                start=bucket_start,
                end=bucket_end,
                trade_date=first.trade_date,
                session='DAY',
                open=first.open,
                high=max(item.high for item in items),
                low=min(item.low for item in items),
                close=items[-1].close,
                volume=sum(item.volume for item in items),
                final=all(item.final for item in items),
                incomplete=any(item.incomplete for item in items),
            )
        )

    for bar in day_bars:
        local = bar.start.astimezone(TAIPEI)
        offset = (local.hour * 60 + local.minute) - DAY_OPEN_MINUTE
        bucket_idx = offset // 5
        key = (bar.trade_date, bucket_idx)
        if current_key is not None and key != current_key:
            flush(group, current_key[1])
            group = []
        current_key = key
        group.append(bar)
    if group and current_key is not None:
        flush(group, current_key[1])

    return tuple(buckets)
