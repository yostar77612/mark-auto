"""Deterministic training-only research with shared fees, calendar and policies."""

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING

from .codec import dumps, register
from .state import StrategyRecord
from .provenance import ProducerProfile
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.models import Environment, HoldingKind, InstrumentSpec, Market, Side
from quantlab.trading.domain.strategy import CompletedBar, Rule, ensure_execution_after_signal, features_at
from quantlab.trading.domain.validation import DomainError, decimal_value


if TYPE_CHECKING:
    from quantlab.trading.domain.daily_signal_data import DailyResearchBasis, OfficialDailyHistory


DAILY_PRODUCER = 'markauto-trading-v2-training-2'


@dataclass(frozen=True)
class ResearchTrade:
    entry_index: int
    exit_index: int
    quantity: int
    entry: Decimal
    exit: Decimal
    gross: Decimal
    costs: Decimal


@dataclass(frozen=True)
class ResearchResult:
    strategy_id: str
    version: int
    dataset_id: str
    producer: str
    partition: str
    net_pnl: Decimal
    costs: Decimal
    drawdown: Decimal
    trades: tuple[ResearchTrade, ...]
    observations: int
    fingerprint: str
    producer_profile: str = ''
    source_digest: str = ''
    daily_basis: 'DailyResearchBasis | None' = field(default=None, kw_only=True)
    data_period: str = field(default='', kw_only=True)
    # Session display only. The codec writes constructor fields, and evidence cannot supply this value.
    stop_count: int | None = field(default=None, init=False, compare=False, repr=False)


register(ResearchTrade, ResearchResult)


def entry_signal(strategy: StrategyRecord, history: tuple[CompletedBar, ...], now) -> bool:
    features = features_at(history, now)
    values = dict(features)
    if strategy.definition is not None:
        required = {rule.field for rule in strategy.definition.entry}
        if not required.issubset(values):
            return False
        return all(rule.evaluate(features) for rule in strategy.definition.entry)
    if strategy.form.rule_kind == 'BUY_AND_HOLD':
        return Rule('close', 'GT', Decimal('0')).evaluate(features)
    if strategy.form.rule_kind == 'MA_CROSS':
        if 'sma5' not in values:
            return False
        return Rule('close', 'GT' if strategy.form.direction is Side.BUY else 'LT', values['sma5']).evaluate(features)
    if strategy.form.rule_kind == 'BREAKOUT':
        if len(history) < 6:
            return False
        threshold = max(b.close for b in history[-6:-1]) if strategy.form.direction is Side.BUY else min(b.close for b in history[-6:-1])
        return Rule('close', 'GT' if strategy.form.direction is Side.BUY else 'LT', threshold).evaluate(features)
    raise DomainError('validation_failed', 'unregistered deterministic rule')


def exit_signal(strategy: StrategyRecord, history: tuple[CompletedBar, ...], now) -> bool:
    if strategy.definition is None or not history:
        return False
    features = features_at(history, now)
    if not {r.field for r in strategy.definition.exit}.issubset(dict(features)):
        return False
    return all(rule.evaluate(features) for rule in strategy.definition.exit)


def _official_daily_inputs(strategy, spec, calendar, bars, daily_history):
    official = (
        strategy.form.environment is Environment.BROKER_SIMULATION
        and spec.market is Market.STOCK
        and strategy.parameters is not None
        and strategy.parameters.bar_interval == '1d'
    )
    if daily_history is None:
        if official:
            raise DomainError('daily_signal_source_unverified', 'official typed daily research source required')
        return None
    from quantlab.trading.domain.daily_signal_data import OfficialDailyHistory

    if not official or not isinstance(daily_history, OfficialDailyHistory) or daily_history.instrument_id != spec.instrument_id:
        raise DomainError('daily_signal_basis_mismatch', 'official research scope mismatch')
    raw = daily_history.raw_completed(calendar)
    if bars != raw or not raw or raw[-1].available_at > daily_history.observed_at:
        raise DomainError('daily_signal_basis_mismatch', 'research must use the observed official raw bars')
    return daily_history.research_basis(raw[0].opened_at.date(), raw[-1].opened_at.date())


@decimal_operation
def research(
    strategy: StrategyRecord,
    spec: InstrumentSpec,
    calendar: TradingCalendar,
    bars: tuple[CompletedBar, ...],
    fees: FeeSchedule,
    *,
    source_profile: ProducerProfile | None = None,
    daily_history: 'OfficialDailyHistory | None' = None,
) -> ResearchResult:
    for bar in bars:
        if bar.high is None or bar.low is None:
            raise DomainError('daily_range_missing', 'daily high and low required')
        decimal_value(bar.high, 'high', positive=True)
        decimal_value(bar.low, 'low', positive=True)
        if not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
            raise DomainError('daily_range_missing', 'invalid daily high and low')
    daily_basis = _official_daily_inputs(strategy, spec, calendar, bars, daily_history)
    if len(bars) < strategy.policy.max_days + 6 or len(bars) > len(calendar.days):
        raise DomainError('validation_failed', 'research coverage insufficient')
    position = None
    trades: list[ResearchTrade] = []
    equity, peak, drawdown = Decimal('0'), Decimal('0'), Decimal('0')
    quantity = spec.lot_size
    slippage_ticks = fees.slippage_ticks if daily_history is not None else 1
    side = strategy.form.direction
    sign = 1 if side is Side.BUY else -1
    params = strategy.parameters
    intraday = strategy.policy.kind is HoldingKind.INTRADAY and params is not None and params.stock_intraday_enabled and params.stock_intraday_confirmed
    wait = 2 if spec.market is Market.STOCK and not intraday else 0
    stop_count = 0

    def value(entry, price):
        gross = (price - entry) * quantity * spec.multiplier * sign
        return gross, fees.round_trip(spec, entry, price, quantity, side)

    def close(index, position, price, stopped):
        nonlocal equity, stop_count
        start, entry, _ = position
        fill = spec.shift_ticks(price, -sign * slippage_ticks)
        gross, costs = value(entry, fill)
        trades.append(ResearchTrade(start, index, quantity, entry, fill, gross, costs))
        equity += gross - costs
        stop_count += int(stopped)

    def stop_fill(bar, stop):
        if sign == 1 and bar.low <= stop:
            return min(bar.open, stop)
        if sign == -1 and bar.high >= stop:
            return max(bar.open, stop)
        return None

    for index in range(1, len(bars)):
        bar = bars[index]
        history = daily_history.signal_history(calendar, bars[index - 1].opened_at.date()) if daily_history is not None else bars[:index]
        now = bar.opened_at
        can_enter = position is None
        if position is not None:
            entry_index, _, stop = position
            if daily_history is not None and any(bars[entry_index].opened_at.date() < event.ex_date <= bar.opened_at.date() for event in daily_history.events):
                raise DomainError('stock_entitlement_unknown', 'held stock crosses an action without economic entitlement facts')
            age = calendar.age(bars[entry_index].opened_at.date(), bar.opened_at.date())
            if age >= wait:
                rule_exit = age >= strategy.policy.min_days and exit_signal(strategy, history, now)
                normal = rule_exit or age >= strategy.policy.max_days or index == len(bars) - 1 or spec.expiry is not None and now.date() >= spec.expiry
                triggered = stop_fill(bar, stop)
                if normal or triggered is not None:
                    # A gap or touch is always at least as adverse as the open.
                    close(index, position, triggered if triggered is not None else bar.open, triggered is not None)
                    position = None
                    # Only scheduled open exits permit another entry at this open.
                    can_enter = normal and (triggered is None or triggered == bar.open)
        if can_enter and index + max(wait, strategy.policy.max_days) < len(bars) and entry_signal(strategy, history, now):
            ensure_execution_after_signal(history[-1], now)
            if spec.expiry is None or now.date() < spec.expiry:
                entry = spec.shift_ticks(bar.open, sign * slippage_ticks)
                stop = spec.round_price(entry * (1 - params.stop_fraction * sign), up=sign < 0) if params else spec.shift_ticks(entry, -10 * sign)
                position = (index, entry, stop)
                if not wait:
                    triggered = stop_fill(bar, stop)
                    if triggered is not None or strategy.policy.max_days == 0:
                        price = bar.close if triggered is None else triggered
                        if strategy.policy.max_days == 0 and sign * bar.close < sign * price:
                            price = bar.close
                        close(index, position, price, triggered is not None)
                        position = None
        marked = equity
        if position is not None:
            gross, costs = value(position[1], bar.close)
            marked += gross - costs
        peak = max(peak, marked)
        drawdown = max(drawdown, peak - marked)
    dataset = sha256(dumps((bars, daily_basis) if daily_basis is not None else bars).encode()).hexdigest()
    fingerprint = research_fingerprint(strategy, spec, calendar, fees, dataset, source_profile)
    result = ResearchResult(
        strategy.strategy_id,
        strategy.version,
        dataset,
        DAILY_PRODUCER,
        'TRAINING',
        equity,
        sum((t.costs for t in trades), Decimal('0')),
        drawdown,
        tuple(trades),
        len(bars),
        fingerprint,
        source_profile.profile_id if source_profile else '',
        source_profile.source_digest if source_profile else '',
        daily_basis=daily_basis,
    )
    object.__setattr__(result, 'stop_count', stop_count)
    return result


# Version stamped by the broker resource reader, where effective_at is an observation time.
BROKER_GENERATED_SPEC_VERSION = 'shioaji-1.7.9-generated-v1'
_BROKER_SPEC_FINGERPRINT_EFFECTIVE_AT = datetime(2000, 1, 1, tzinfo=timezone.utc)


def research_fingerprint(
    strategy: StrategyRecord,
    spec: InstrumentSpec,
    calendar: TradingCalendar,
    fees: FeeSchedule,
    dataset: str,
    source_profile: ProducerProfile | None,
    *,
    extra_material: tuple[object, ...] = (),
    keep_effective_at: bool = False,
) -> str:
    # Broker-read specs stamp effective_at with the read time, not a contract effective date.
    if not keep_effective_at and spec.version == BROKER_GENERATED_SPEC_VERSION:
        spec = replace(spec, effective_at=_BROKER_SPEC_FINGERPRINT_EFFECTIVE_AT)
    material = (strategy.form, strategy.definition, strategy.policy, spec, calendar, fees, dataset, source_profile)
    if strategy.parameters is not None:
        material = (*material, strategy.parameters)
    if extra_material:
        material = (*material, *extra_material)
    return sha256(dumps(material).encode()).hexdigest()
