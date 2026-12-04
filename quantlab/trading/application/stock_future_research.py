"""Single-stock futures intraday research engine reusing App typed strategy semantics.

Strictly training/research-only: no broker calls, no order routing, no live state
mutations. Signals and exits delegate directly to ``quantlab.trading.application.research``
(``entry_signal`` / ``exit_signal``) while pricing, tick-band slippage and fees use
App's authoritative ``InstrumentSpec`` and ``FeeSchedule`` primitives.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256
import json

from .codec import register
from .research import ResearchTrade, entry_signal, exit_signal
from .state import StrategyRecord
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import HoldingKind, InstrumentSpec, Market, Side
from quantlab.trading.domain.stock_future_research import (
    TAIPEI,
    StockFutureIntradaySettings,
    StockFutureSpecRecord,
    adverse_fill_price,
    aggregate_day_minutes,
    is_stock_future_expiry_date,
    risk_sized_contracts,
)
from quantlab.trading.domain.strategy import CompletedBar
from quantlab.trading.domain.validation import DomainError

PRODUCER = 'markauto-stock-future-intraday-v1'


@dataclass(frozen=True)
class StockFutureIntradayResult:
    strategy_id: str
    version: int
    instrument_id: str
    interval: str
    producer: str
    initial_cash: Decimal
    final_equity: Decimal
    net_pnl: Decimal
    costs: Decimal
    max_drawdown: Decimal
    max_drawdown_pct: Decimal
    trades: tuple[ResearchTrade, ...]
    daily_returns: tuple[tuple[date, Decimal], ...]
    trading_days: int
    observations: int
    rejected_entries: int
    cost_version: str
    fingerprint: str


register(StockFutureSpecRecord, StockFutureIntradaySettings, StockFutureIntradayResult)


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f')
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, frozenset):
        return sorted((_json_value(item) for item in value), key=str)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(type(value).__name__)


def _digest(value: object) -> str:
    return sha256(json.dumps(value, default=_json_value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def _validate_inputs(
    strategy: StrategyRecord,
    spec_record: StockFutureSpecRecord,
    fees: FeeSchedule,
    settings: StockFutureIntradaySettings,
) -> None:
    if not isinstance(strategy, StrategyRecord) or not isinstance(spec_record, StockFutureSpecRecord):
        raise DomainError('validation_failed', 'StrategyRecord and StockFutureSpecRecord required')
    if not isinstance(fees, FeeSchedule) or not isinstance(settings, StockFutureIntradaySettings):
        raise DomainError('validation_failed', 'FeeSchedule and StockFutureIntradaySettings required')
    if strategy.form.market is not Market.STOCK_FUTURE:
        raise DomainError('validation_failed', 'stock future intraday research requires Market.STOCK_FUTURE')
    if strategy.policy.kind is not HoldingKind.INTRADAY:
        raise DomainError('validation_failed', 'stock future intraday research requires HoldingKind.INTRADAY')
    if strategy.form.instrument_id != spec_record.instrument_id:
        raise DomainError('validation_failed', 'strategy instrument_id disagrees with stock future spec')
    if strategy.definition is not None:
        if strategy.definition.market is not Market.STOCK_FUTURE:
            raise DomainError('validation_failed', 'strategy definition market mismatch')
        if strategy.definition.bar_interval != settings.interval:
            raise DomainError('validation_failed', 'strategy definition interval mismatch')
        if strategy.definition.cost_version != fees.version:
            raise DomainError('validation_failed', 'strategy definition cost version mismatch')
    if strategy.parameters is not None and strategy.parameters.bar_interval != settings.interval:
        raise DomainError('validation_failed', 'typed strategy interval mismatch')


def _completed(bar: LiveBar) -> CompletedBar:
    return CompletedBar(bar.start, bar.end, bar.end, bar.open, bar.close, bar.volume)


def _cutoff_for(settings: StockFutureIntradaySettings, trade_date: date) -> int:
    is_expiry = is_stock_future_expiry_date(
        trade_date,
        expiry_dates=settings.expiry_dates,
        expiry_overrides=settings.expiry_overrides,
        use_third_wednesday_default=settings.use_third_wednesday_default,
    )
    return settings.expiry_cutoff_minute if is_expiry else settings.cutoff_minute


def _is_forced_exit(settings: StockFutureIntradaySettings, bars: tuple[LiveBar, ...], index: int) -> bool:
    bar = bars[index]
    local = bar.start.astimezone(TAIPEI)
    cutoff = _cutoff_for(settings, bar.trade_date)
    return index == len(bars) - 1 or local.hour * 60 + local.minute >= cutoff or bars[index + 1].trade_date != bar.trade_date


def _stop_trigger(spec: InstrumentSpec, bar: LiveBar, entry_price: Decimal, side_sign: int, stop_pct: Decimal) -> Decimal | None:
    is_long = side_sign > 0
    raw_stop = entry_price * (Decimal('1') - stop_pct if is_long else Decimal('1') + stop_pct)
    if raw_stop <= 0:
        return None
    stop_level = spec.round_price(raw_stop, up=not is_long)
    if is_long and bar.low <= stop_level:
        return min(bar.open, stop_level)
    if not is_long and bar.high >= stop_level:
        return max(bar.open, stop_level)
    return None


def _close_trade(
    spec: InstrumentSpec,
    fees: FeeSchedule,
    direction: Side,
    entry_index: int,
    exit_index: int,
    entry_price: Decimal,
    reference_exit: Decimal,
    quantity: int,
) -> ResearchTrade:
    sign = 1 if direction is Side.BUY else -1
    exit_price = adverse_fill_price(spec, reference_exit, -sign, fees.slippage_ticks)
    gross = (exit_price - entry_price) * Decimal(quantity) * spec.multiplier * Decimal(sign)
    costs = fees.round_trip(spec, entry_price, exit_price, quantity, direction)
    return ResearchTrade(entry_index, exit_index, quantity, entry_price, exit_price, gross, costs)


@decimal_operation
def research_stock_future_intraday(
    strategy: StrategyRecord,
    spec_record: StockFutureSpecRecord,
    bars: tuple[LiveBar, ...],
    fees: FeeSchedule,
    *,
    settings: StockFutureIntradaySettings = StockFutureIntradaySettings(),
) -> StockFutureIntradayResult:
    """Replay a typed intraday strategy over sparse single-stock futures minute bars.

    Causal execution guarantees:
    - Entry/exit signals are evaluated strictly on completed prior bars via App's
      ``entry_signal`` and ``exit_signal``.
    - Fills execute at the next bar's open shifted adversely by ``fees.slippage_ticks``
      using date-versioned TAIFEX stock-future tick bands (2026-07-06 reform).
    - Positions are forcibly closed before the day cutoff (13:35 regular, 13:20 expiry)
      or on the final bar of each trading date; no overnight positions ever occur.
    - Protective stops (when enabled) evaluate OHLC ``low``/``high`` including the entry bar.
    """
    _validate_inputs(strategy, spec_record, fees, settings)
    day_bars = aggregate_day_minutes(bars, settings.interval)
    if len(day_bars) < 2:
        raise DomainError('validation_failed', 'at least two DAY bars required for stock future intraday research')

    completed = tuple(_completed(bar) for bar in day_bars)
    direction = strategy.form.direction
    sign = 1 if direction is Side.BUY else -1
    stop_pct = (
        settings.protective_stop_pct
        if settings.protective_stop_pct is not None
        else (strategy.parameters.stop_fraction if strategy.parameters is not None else None)
    )

    # Cache per-day InstrumentSpec because tick bands switch on 2026-07-06.
    first_ts = day_bars[0].start
    day_specs: dict[date, InstrumentSpec] = {}
    for bar in day_bars:
        if bar.trade_date not in day_specs:
            day_specs[bar.trade_date] = spec_record.instrument_spec(bar.trade_date, effective_at=first_ts)

    equity = settings.initial_cash
    peak = settings.initial_cash
    max_dd = Decimal('0')
    max_dd_pct = Decimal('0')
    trades: list[ResearchTrade] = []
    rejected_entries = 0

    # Track daily equity curve across every trading date present in day_bars (flat days included).
    day_end_equity: dict[date, Decimal] = {}
    day_start_index = 0
    position: tuple[int, Decimal, int] | None = None  # (entry_index, entry_price, quantity)

    for index, bar in enumerate(day_bars):
        if index > 0 and bar.trade_date != day_bars[index - 1].trade_date:
            day_end_equity[day_bars[index - 1].trade_date] = equity
            day_start_index = index

        if index == 0:
            continue

        day_spec = day_specs[bar.trade_date]
        now = bar.start
        window_start = max(day_start_index if settings.same_day_history_only else 0, index - settings.lookback_bars)
        history = completed[window_start:index]
        forced = _is_forced_exit(settings, day_bars, index)
        closed_this_bar = False

        # 1. Manage existing position at bar open (forced exit, max holding, or rule exit)
        if position is not None:
            entry_idx, entry_price, qty = position
            held_bars = index - entry_idx
            rule_exit = bool(history) and held_bars >= settings.min_holding_bars and exit_signal(strategy, history, now)
            if forced or held_bars >= settings.max_holding_bars or rule_exit:
                trade = _close_trade(day_spec, fees, direction, entry_idx, index, entry_price, bar.open, qty)
                trades.append(trade)
                equity += trade.gross - trade.costs
                position = None
                closed_this_bar = True

        # 2. Evaluate new entry strictly on completed prior bars from the same trading day
        same_day_prior = day_bars[index - 1].trade_date == bar.trade_date
        if position is None and not closed_this_bar and not forced and same_day_prior and history:
            if entry_signal(strategy, history, now):
                entry_price = adverse_fill_price(day_spec, bar.open, sign, fees.slippage_ticks)
                if settings.fixed_contracts is not None:
                    qty = settings.fixed_contracts
                elif stop_pct is not None:
                    raw_stop = entry_price * (Decimal('1') - stop_pct if sign > 0 else Decimal('1') + stop_pct)
                    if raw_stop <= 0:
                        qty = 0
                    else:
                        stop_level = day_spec.round_price(raw_stop, up=sign < 0)
                        qty = risk_sized_contracts(
                            day_spec,
                            fees,
                            entry_price=entry_price,
                            stop_price=stop_level,
                            side=direction,
                            equity=equity,
                            risk_fraction=settings.risk_fraction,
                            margin_rate=settings.margin_rate,
                            max_margin_fraction=settings.max_margin_fraction,
                        )
                elif strategy.parameters is not None:
                    qty = strategy.parameters.contracts
                else:
                    qty = 1

                if qty > 0:
                    position = (index, entry_price, qty)
                else:
                    rejected_entries += 1

        # 3. Check protective stop intrabar (including on the entry bar)
        if position is not None and stop_pct is not None:
            entry_idx, entry_price, qty = position
            stop_ref = _stop_trigger(day_spec, bar, entry_price, sign, stop_pct)
            if stop_ref is not None:
                trade = _close_trade(day_spec, fees, direction, entry_idx, index, entry_price, stop_ref, qty)
                trades.append(trade)
                equity += trade.gross - trade.costs
                position = None

        # Update intraday realized peak/drawdown on closes (all positions flatten by day end)
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
        if peak > 0:
            dd_pct = dd / peak
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    day_end_equity[day_bars[-1].trade_date] = equity

    # Build compounded daily return series (including flat days with 0 return)
    daily_returns: list[tuple[date, Decimal]] = []
    prev_eq = settings.initial_cash
    for trade_day in sorted(day_end_equity):
        end_eq = day_end_equity[trade_day]
        day_ret = (end_eq / prev_eq - Decimal('1')) if prev_eq > 0 else Decimal('0')
        daily_returns.append((trade_day, day_ret))
        prev_eq = end_eq

    total_costs = sum((t.costs for t in trades), Decimal('0'))
    net_pnl = equity - settings.initial_cash
    fingerprint_material = (
        PRODUCER,
        strategy.strategy_id,
        strategy.version,
        strategy.form,
        strategy.definition,
        strategy.policy,
        strategy.parameters,
        spec_record,
        fees,
        settings,
        len(day_bars),
        day_bars[0].start.isoformat(),
        day_bars[-1].end.isoformat(),
        str(net_pnl),
    )
    fingerprint = _digest(fingerprint_material)

    return StockFutureIntradayResult(
        strategy_id=strategy.strategy_id,
        version=strategy.version,
        instrument_id=spec_record.instrument_id,
        interval=settings.interval,
        producer=PRODUCER,
        initial_cash=settings.initial_cash,
        final_equity=equity,
        net_pnl=net_pnl,
        costs=total_costs,
        max_drawdown=max_dd,
        max_drawdown_pct=max_dd_pct,
        trades=tuple(trades),
        daily_returns=tuple(daily_returns),
        trading_days=len(daily_returns),
        observations=len(day_bars),
        rejected_entries=rejected_entries,
        cost_version=fees.version,
        fingerprint=fingerprint,
    )
