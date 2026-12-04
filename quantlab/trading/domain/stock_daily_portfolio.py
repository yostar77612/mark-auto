"""Pure domain primitives for Taiwan cash-equity daily portfolio research (Categories A & B).

Provides:
- Authoritative TWSE/TPEX common-stock 6-band tick schedule (matching ``stock_grid.COMMON_STOCK_BANDS``)
- Official ``InstrumentSpec`` and ``FeeSchedule`` builders (0.1425% min 20 TWD, 0.3% sell tax, 1-tick slippage)
- Explicit economic entitlement DTOs (cash dividends, stock dividends/bonus shares)
- Whole-lot (1,000-share) risk-sized stock position sizer enforcing:
  1% single-trade risk, 8% portfolio heat, 20% single-stock cap, and 100% cash ceiling (no leverage).

No I/O, storage, broker, or network dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_FLOOR
import re

from .arithmetic import decimal_operation
from .costs import FeeSchedule
from .models import InstrumentSpec, Market, PriceBand, QuantityUnit, Side
from .stock_history import CorporateAction, DailyStockBar
from .validation import DomainError, aware, decimal_value, identity, integer, trading_date

COMMON_STOCK_TICK_RULE = 'twse-tpex-common-stock-20260924-v1'

# Authoritative TWSE / TPEX ordinary-share 6-band price tick grid.
COMMON_STOCK_PRICE_BANDS: tuple[PriceBand, ...] = tuple(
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


def parse_stock_instrument_id(instrument_id: str) -> tuple[str, str]:
    """Validate and split a TWSE/TPEX stock instrument_id into (exchange, code)."""
    identity(instrument_id, 'instrument_id')
    matched = re.fullmatch(r'(TWSE|TPEX):([0-9]{4,6})', instrument_id)
    if matched is None:
        raise DomainError('validation_failed', 'explicit TWSE/TPEX stock instrument_id required')
    return matched.group(1), matched.group(2)


def common_stock_spec(instrument_id: str, *, effective_at: datetime) -> InstrumentSpec:
    """Build an authoritative App InstrumentSpec for a TWSE/TPEX common stock."""
    exchange, code = parse_stock_instrument_id(instrument_id)
    aware(effective_at, 'effective_at')
    return InstrumentSpec(
        instrument_id=instrument_id,
        market=Market.STOCK,
        currency='TWD',
        unit=QuantityUnit.SHARE,
        lot_size=1000,
        multiplier=Decimal('1'),
        tick_size=COMMON_STOCK_PRICE_BANDS[0].tick,
        underlying=code,
        version=COMMON_STOCK_TICK_RULE,
        source='OFFICIAL_EXCHANGE_COMMON_STOCK',
        effective_at=effective_at,
        exchange=exchange,
        tick_rule_id=COMMON_STOCK_TICK_RULE,
        calendar_id='twse-tpex-day-v1',
        settlement_rule_id='cash-funded-v1',
        corporate_action_version='official-exright-v1',
        price_bands=COMMON_STOCK_PRICE_BANDS,
    )


@decimal_operation
def common_stock_fee_schedule(
    *,
    discount: Decimal = Decimal('1'),
    minimum_fee: Decimal = Decimal('20'),
    slippage_ticks: int = 1,
    stock_kind: str = 'STOCK',
) -> FeeSchedule:
    """Build an immutable non-day-trade Taiwan stock FeeSchedule (0.1425% min 20 TWD, 0.3% sell tax)."""
    return FeeSchedule.taiwan(
        discount=discount,
        minimum_fee=minimum_fee,
        slippage_ticks=slippage_ticks,
        stock_kind=stock_kind,
        day_trade=False,
    )


@dataclass(frozen=True)
class StockEntitlementFacts:
    """Explicit economic entitlement facts for a held stock crossing ``ex_date``.

    - ``cash_dividend_per_share``: gross TWD cash dividend per held share (>= 0).
    - ``stock_dividend_ratio``: bonus shares per held share (>= 0); e.g. ``Decimal('0.10')``
      means 100 bonus shares per 1,000 held shares (new shares = floor(shares * (1 + ratio))).
    - ``payment_date``: optional scheduled cash payout date; if provided and after ``ex_date``,
      cash accrues into receivables on ``ex_date`` (preserving NAV continuity) and becomes
      spendable cash on ``payment_date``.
    """

    instrument_id: str
    ex_date: date
    cash_dividend_per_share: Decimal = Decimal('0')
    stock_dividend_ratio: Decimal = Decimal('0')
    payment_date: date | None = None
    source: str = 'OFFICIAL_EXRIGHT'

    def __post_init__(self) -> None:
        parse_stock_instrument_id(self.instrument_id)
        trading_date(self.ex_date)
        decimal_value(self.cash_dividend_per_share, 'cash_dividend_per_share', nonnegative=True)
        decimal_value(self.stock_dividend_ratio, 'stock_dividend_ratio', nonnegative=True)
        if self.payment_date is not None:
            trading_date(self.payment_date)
            if self.payment_date < self.ex_date:
                raise DomainError('validation_failed', 'cash dividend payment_date cannot precede ex_date')
        identity(self.source, 'source')


@dataclass(frozen=True)
class StockDailySeries:
    """Validated official daily history bundle for one TWSE/TPEX stock."""

    instrument_id: str
    bars: tuple[DailyStockBar, ...]
    events: tuple[CorporateAction, ...] = ()
    entitlements: tuple[StockEntitlementFacts, ...] = ()

    def __post_init__(self) -> None:
        parse_stock_instrument_id(self.instrument_id)
        if type(self.bars) is not tuple or not self.bars:
            raise DomainError('validation_failed', 'nonempty DailyStockBar tuple required')
        if any(not isinstance(b, DailyStockBar) or b.instrument_id != self.instrument_id for b in self.bars):
            raise DomainError('validation_failed', 'all bars must belong to instrument_id')
        dates = tuple(b.trade_date for b in self.bars)
        if dates != tuple(sorted(set(dates))):
            raise DomainError('validation_failed', 'daily bars must be strictly chronological and unique')
        if type(self.events) is not tuple or any(not isinstance(e, CorporateAction) or e.instrument_id != self.instrument_id for e in self.events):
            raise DomainError('validation_failed', 'corporate actions must match instrument_id')
        if len({e.ex_date for e in self.events}) != len(self.events):
            raise DomainError('validation_failed', 'duplicate corporate action ex_date')
        if type(self.entitlements) is not tuple or any(
            not isinstance(f, StockEntitlementFacts) or f.instrument_id != self.instrument_id for f in self.entitlements
        ):
            raise DomainError('validation_failed', 'entitlement facts must match instrument_id')
        if len({f.ex_date for f in self.entitlements}) != len(self.entitlements):
            raise DomainError('validation_failed', 'duplicate entitlement ex_date')


@dataclass(frozen=True)
class StockDailyPortfolioSettings:
    """Explicit multi-stock daily portfolio research parameters (Categories A & B)."""

    initial_cash: Decimal = Decimal('1000000')
    risk_fraction: Decimal = Decimal('0.01')
    max_position_fraction: Decimal = Decimal('0.20')
    max_portfolio_heat: Decimal = Decimal('0.08')
    max_cash_utilization: Decimal = Decimal('1.00')
    min_holding_days: int = 3
    max_holding_days: int = 10
    protective_stop_pct: Decimal | None = Decimal('0.05')
    lookback_bars: int = 20
    entitlement_mode: str = 'EXACT_OR_RATIO'  # 'EXACT_OR_RATIO' or 'STRICT_EXPLICIT_ONLY'
    holding_category: str | None = None  # optional 'A' (3..10d) or 'B' (20..65d)
    close_open_at_end: bool = True
    respect_price_limits: bool = True

    def __post_init__(self) -> None:
        decimal_value(self.initial_cash, 'initial_cash', positive=True)
        decimal_value(self.risk_fraction, 'risk_fraction', positive=True)
        decimal_value(self.max_position_fraction, 'max_position_fraction', positive=True)
        decimal_value(self.max_portfolio_heat, 'max_portfolio_heat', positive=True)
        decimal_value(self.max_cash_utilization, 'max_cash_utilization', positive=True)
        if (
            self.risk_fraction > Decimal('1')
            or self.max_position_fraction > Decimal('1')
            or self.max_portfolio_heat > Decimal('1')
            or self.max_cash_utilization > Decimal('1')
        ):
            raise DomainError('validation_failed', 'portfolio fractions must not exceed 1')
        integer(self.min_holding_days, 'min_holding_days', 0)
        integer(self.max_holding_days, 'max_holding_days', 1)
        if self.min_holding_days > self.max_holding_days or self.max_holding_days > 10000:
            raise DomainError('validation_failed', 'invalid holding day bounds')
        if self.holding_category is not None:
            if self.holding_category == 'A':
                if not (3 <= self.min_holding_days <= self.max_holding_days <= 10):
                    raise DomainError('validation_failed', 'Category A holding days must lie within 3..10')
            elif self.holding_category == 'B':
                if not (20 <= self.min_holding_days <= self.max_holding_days <= 65):
                    raise DomainError('validation_failed', 'Category B holding days must lie within 20..65')
            else:
                raise DomainError('validation_failed', 'holding_category must be None, A, or B')
        if self.protective_stop_pct is not None:
            decimal_value(self.protective_stop_pct, 'protective_stop_pct', positive=True)
            if self.protective_stop_pct >= Decimal('1'):
                raise DomainError('validation_failed', 'protective_stop_pct must be below 1')
        integer(self.lookback_bars, 'lookback_bars', 6)
        if self.entitlement_mode not in ('EXACT_OR_RATIO', 'STRICT_EXPLICIT_ONLY'):
            raise DomainError('validation_failed', 'unsupported entitlement_mode')
        if type(self.close_open_at_end) is not bool:
            raise DomainError('validation_failed', 'close_open_at_end must be boolean')
        if type(self.respect_price_limits) is not bool:
            raise DomainError('validation_failed', 'respect_price_limits must be boolean')


@decimal_operation
def stock_limit_prices(spec: InstrumentSpec, reference_price: Decimal) -> tuple[Decimal, Decimal]:
    """Compute TWSE/TPEX +/-10% daily price limits rounded inward to valid tick boundaries.

    Returns ``(limit_up, limit_down)`` where:
    - ``limit_up`` is ``reference_price * 1.10`` floored to a legal tick (never exceeding +10%)
    - ``limit_down`` is ``reference_price * 0.90`` ceiled to a legal tick (never exceeding -10%)
    """
    decimal_value(reference_price, 'reference_price', positive=True)
    limit_up = spec.round_price(reference_price * Decimal('1.10'), up=False)
    limit_down = spec.round_price(reference_price * Decimal('0.90'), up=True)
    return limit_up, limit_down


def is_locked_limit_down(bar: DailyStockBar, limit_down: Decimal) -> bool:
    """Return True when a stock stays locked at limit-down for the entire session (one-price bar)."""
    decimal_value(limit_down, 'limit_down', positive=True)
    return bar.open == bar.high == bar.low == bar.close and bar.close <= limit_down


@decimal_operation
def adverse_stock_fill_price(spec: InstrumentSpec, reference: Decimal, side_sign: int, slippage_ticks: int) -> Decimal:
    """Shift ``reference`` adversely by ``slippage_ticks`` along TWSE/TPEX price bands.

    If ``reference`` lies off-grid (for example a stop trigger), round outward in the
    adverse direction before shifting so execution friction is never understated.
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
def risk_sized_stock_lots(
    spec: InstrumentSpec,
    fees: FeeSchedule,
    *,
    entry_price: Decimal,
    stop_price: Decimal,
    equity: Decimal,
    available_cash: Decimal,
    current_open_heat: Decimal,
    risk_fraction: Decimal,
    max_position_fraction: Decimal,
    max_portfolio_heat: Decimal,
    max_cash_utilization: Decimal = Decimal('1'),
    invested_notional: Decimal = Decimal('0'),
) -> tuple[int, Decimal]:
    """Floor whole-lot (1,000-share) stock quantity satisfying all portfolio risk & cash caps.

    Returns ``(shares, planned_risk_twd)`` where ``shares`` is a non-negative multiple of
    ``spec.lot_size`` (1,000 shares). Enforces simultaneously:
    - Single-trade all-in stop loss (``fees.loss_at_stop``) <= ``equity * risk_fraction``
    - Open portfolio heat + planned loss <= ``equity * max_portfolio_heat``
    - Single-stock entry cost (principal + entry fee) <= ``equity * max_position_fraction``
    - Entry cost <= ``available_cash`` and total invested <= ``equity * max_cash_utilization``
    """
    decimal_value(entry_price, 'entry_price', positive=True)
    decimal_value(stop_price, 'stop_price', positive=True)
    decimal_value(equity, 'equity')
    decimal_value(available_cash, 'available_cash', nonnegative=True)
    decimal_value(current_open_heat, 'current_open_heat', nonnegative=True)
    decimal_value(invested_notional, 'invested_notional', nonnegative=True)
    if equity <= 0 or stop_price >= entry_price:
        return 0, Decimal('0')

    lot = spec.lot_size
    single_risk_cap = equity * risk_fraction
    remaining_heat_cap = equity * max_portfolio_heat - current_open_heat
    effective_risk_cap = min(single_risk_cap, remaining_heat_cap)
    if effective_risk_cap <= 0:
        return 0, Decimal('0')

    pos_cash_cap = equity * max_position_fraction
    total_cash_cap = equity * max_cash_utilization - invested_notional
    effective_cash_cap = min(available_cash, pos_cash_cap, total_cash_cap)
    if effective_cash_cap <= 0:
        return 0, Decimal('0')

    lot_principal = entry_price * Decimal(lot)
    upper_lots = int((effective_cash_cap / lot_principal).to_integral_value(rounding=ROUND_FLOOR))
    if upper_lots <= 0:
        return 0, Decimal('0')

    def feasible(lots: int) -> bool:
        if lots <= 0:
            return True
        shares = lots * lot
        entry_cost = entry_price * Decimal(shares) + fees.transaction(spec, Side.BUY, entry_price, shares)
        if entry_cost > effective_cash_cap:
            return False
        planned_loss = fees.loss_at_stop(spec, entry_price, stop_price, shares, Side.BUY)
        return planned_loss <= effective_risk_cap

    low, high = 0, upper_lots
    while low < high:
        mid = (low + high + 1) // 2
        if feasible(mid):
            low = mid
        else:
            high = mid - 1

    if low == 0:
        return 0, Decimal('0')
    final_shares = low * lot
    return final_shares, fees.loss_at_stop(spec, entry_price, stop_price, final_shares, Side.BUY)
