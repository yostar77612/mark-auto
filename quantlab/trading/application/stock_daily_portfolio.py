"""Multi-stock daily portfolio research engine for Taiwan cash equities (Categories A & B).

Strictly offline research-only: no broker calls, no order routing, no runtime mutations.
Reuses App's authoritative typed strategy semantics (``entry_signal`` / ``exit_signal``),
official backward-adjusted ``price_series`` for causal signals, raw official OHLC for
execution fills, ``FeeSchedule`` (0.1425% min 20 TWD, 0.3% sell tax), and
``COMMON_STOCK_PRICE_BANDS`` tick slippage.

Handles held positions crossing corporate actions (ex-dividend / ex-rights) without
raising ``stock_entitlement_unknown`` when explicit entitlement facts or official
exchange ratio data are present, crediting cash dividends (with optional payment-date
receivable accrual) and adjusting held share counts for stock dividends.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from enum import Enum
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from .codec import register
from .research import entry_signal, exit_signal
from .state import StrategyRecord
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.models import HoldingKind, InstrumentSpec, Market, Side
from quantlab.trading.domain.stock_daily_portfolio import (
    StockDailyPortfolioSettings,
    StockDailySeries,
    StockEntitlementFacts,
    adverse_stock_fill_price,
    common_stock_spec,
    is_locked_limit_down,
    risk_sized_stock_lots,
    stock_limit_prices,
)
from quantlab.trading.domain.stock_history import CashDividendAction, CorporateAction, DailyStockBar, price_series
from quantlab.trading.domain.strategy import CompletedBar
from quantlab.trading.domain.validation import DomainError

PRODUCER = 'markauto-stock-daily-portfolio-v1'
TAIPEI = ZoneInfo('Asia/Taipei')


@dataclass(frozen=True)
class PortfolioTrade:
    instrument_id: str
    entry_date: date
    exit_date: date
    entry_shares: int
    exit_shares: int
    entry_price: Decimal
    exit_price: Decimal
    gross_price_pnl: Decimal
    cash_dividends: Decimal
    costs: Decimal
    net_pnl: Decimal
    exit_reason: str
    holding_trading_days: int


@dataclass(frozen=True)
class StockDailyPortfolioResult:
    strategy_id: str
    version: int
    producer: str
    initial_cash: Decimal
    final_equity: Decimal
    final_cash: Decimal
    final_receivables: Decimal
    net_pnl: Decimal
    total_costs: Decimal
    total_cash_dividends: Decimal
    stock_dividend_events: int
    inferred_entitlement_events: int
    max_drawdown: Decimal
    max_drawdown_pct: Decimal
    trades: tuple[PortfolioTrade, ...]
    daily_returns: tuple[tuple[date, Decimal], ...]
    daily_open_positions: tuple[tuple[date, int], ...]
    daily_portfolio_heat: tuple[tuple[date, Decimal], ...]
    trading_days: int
    rejected_entries: int
    cost_version: str
    fingerprint: str
    limit_blocked_entries: int = 0
    limit_deferred_exits: int = 0


register(StockEntitlementFacts, StockDailySeries, StockDailyPortfolioSettings, PortfolioTrade, StockDailyPortfolioResult)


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


def _session_times(trade_day: date) -> tuple[datetime, datetime]:
    opened = datetime(trade_day.year, trade_day.month, trade_day.day, 9, 0, tzinfo=TAIPEI)
    closed = datetime(trade_day.year, trade_day.month, trade_day.day, 13, 30, tzinfo=TAIPEI)
    return opened, closed


def _to_completed_daily(bars: tuple[DailyStockBar, ...]) -> tuple[CompletedBar, ...]:
    result: list[CompletedBar] = []
    for bar in bars:
        opened, closed = _session_times(bar.trade_date)
        result.append(CompletedBar(opened, closed, closed, bar.open, bar.close, bar.volume))
    return tuple(result)


def _validate_inputs(
    strategy: StrategyRecord,
    universe: Sequence[StockDailySeries],
    fees: FeeSchedule,
    settings: StockDailyPortfolioSettings,
) -> None:
    if not isinstance(strategy, StrategyRecord) or not isinstance(fees, FeeSchedule) or not isinstance(settings, StockDailyPortfolioSettings):
        raise DomainError('validation_failed', 'StrategyRecord, FeeSchedule and StockDailyPortfolioSettings required')
    if strategy.form.market is not Market.STOCK:
        raise DomainError('validation_failed', 'stock daily portfolio research requires Market.STOCK')
    if strategy.form.direction is not Side.BUY:
        raise DomainError('validation_failed', 'cash-funded stock daily portfolio supports long-only Side.BUY')
    if strategy.policy.kind is HoldingKind.INTRADAY:
        raise DomainError('validation_failed', 'stock daily portfolio research requires multi-day holding policy')
    if strategy.definition is not None:
        if strategy.definition.market is not Market.STOCK:
            raise DomainError('validation_failed', 'strategy definition market mismatch')
        if strategy.definition.bar_interval != '1d':
            raise DomainError('validation_failed', 'strategy definition bar_interval must be 1d')
        if strategy.definition.cost_version != fees.version:
            raise DomainError('validation_failed', 'strategy definition cost version mismatch')
    if strategy.parameters is not None and strategy.parameters.bar_interval != '1d':
        raise DomainError('validation_failed', 'typed strategy bar_interval must be 1d')
    if not isinstance(universe, Sequence) or not universe or any(not isinstance(s, StockDailySeries) for s in universe):
        raise DomainError('validation_failed', 'nonempty sequence of StockDailySeries required')
    ids = [s.instrument_id for s in universe]
    if len(ids) != len(set(ids)):
        raise DomainError('validation_failed', 'duplicate instrument_id in stock portfolio universe')


@dataclass
class _OpenPosition:
    instrument_id: str
    entry_date: date
    entry_day_index: int
    entry_shares: int
    current_shares: int
    entry_price: Decimal
    entry_fee: Decimal
    stop_reference_price: Decimal
    stop_level: Decimal | None
    planned_risk_twd: Decimal
    accrued_cash_dividends: Decimal = Decimal('0')
    deferred_exit_reason: str | None = None


def _stop_level_for(spec: InstrumentSpec, ref_price: Decimal, stop_pct: Decimal | None) -> Decimal | None:
    if stop_pct is None:
        return None
    raw = ref_price * (Decimal('1') - stop_pct)
    if raw <= 0:
        return None
    return spec.round_price(raw, up=False)


def _apply_ex_date_entitlement(
    pos: _OpenPosition,
    spec: InstrumentSpec,
    fees: FeeSchedule,
    stop_pct: Decimal | None,
    event: CorporateAction | None,
    explicit: StockEntitlementFacts | None,
    entitlement_mode: str,
) -> tuple[Decimal, date | None, int, bool]:
    """Apply corporate action on ex_date to a held long stock position.

    Returns ``(cash_amount, payment_date, bonus_shares, was_inferred)``.
    """
    if explicit is not None:
        cash_per_share = explicit.cash_dividend_per_share
        stock_ratio = explicit.stock_dividend_ratio
        pay_date = explicit.payment_date
        inferred = False
    elif isinstance(event, CashDividendAction):
        cash_per_share = event.cash_per_share
        stock_ratio = Decimal('0')
        pay_date = event.payment_date
        inferred = False
    elif event is not None:
        if entitlement_mode == 'STRICT_EXPLICIT_ONLY':
            raise DomainError('stock_entitlement_unknown', 'held stock crosses corporate action without explicit entitlement facts')
        old_shares = pos.current_shares
        if event.reference_price > event.previous_close:
            # Capital reduction / reverse split in inferred mode: preserve value via share consolidation
            # so research runs never need to drop future capital-reduction stocks (avoiding selection bias).
            new_shares = max(
                1,
                int((Decimal(old_shares) * event.previous_close / event.reference_price).to_integral_value(rounding=ROUND_HALF_UP)),
            )
            adjusted_ref = pos.stop_reference_price * (event.reference_price / event.previous_close)
            if adjusted_ref > 0:
                pos.stop_reference_price = adjusted_ref
                pos.stop_level = _stop_level_for(spec, adjusted_ref, stop_pct)
            pos.current_shares = new_shares
            if pos.stop_level is not None and pos.stop_level < pos.stop_reference_price:
                pos.planned_risk_twd = fees.loss_at_stop(spec, pos.stop_reference_price, pos.stop_level, pos.current_shares, Side.BUY)
            return Decimal('0'), None, 0, True
        cash_per_share = event.previous_close - event.reference_price
        stock_ratio = Decimal('0')
        pay_date = event.ex_date
        inferred = True
    else:
        return Decimal('0'), None, 0, False

    old_shares = pos.current_shares
    cash_amount = cash_per_share * Decimal(old_shares)
    bonus_shares = int((Decimal(old_shares) * stock_ratio).to_integral_value(rounding=ROUND_FLOOR)) if stock_ratio > 0 else 0
    new_shares = old_shares + bonus_shares

    # Adjust stop reference price identically to App's lifecycle.py semantics so ex-date drop never triggers a false stop.
    if not inferred:
        adjusted_ref = (pos.stop_reference_price - cash_per_share) / (Decimal('1') + stock_ratio)
    else:
        adjusted_ref = pos.stop_reference_price * (event.reference_price / event.previous_close)  # type: ignore[union-attr]
    if adjusted_ref > 0:
        pos.stop_reference_price = adjusted_ref
        pos.stop_level = _stop_level_for(spec, adjusted_ref, stop_pct)
    pos.current_shares = new_shares
    pos.accrued_cash_dividends += cash_amount
    if pos.stop_level is not None and pos.stop_level < pos.stop_reference_price:
        pos.planned_risk_twd = fees.loss_at_stop(spec, pos.stop_reference_price, pos.stop_level, pos.current_shares, Side.BUY)
    return cash_amount, pay_date, bonus_shares, inferred


def _effective_events_by_day(
    series: StockDailySeries,
    cal: tuple[date, ...],
    warm: tuple[date, ...],
) -> dict[date, tuple[tuple[date, CorporateAction | None, StockEntitlementFacts | None], ...]]:
    """Map each event/entitlement ex_date to its effective trading day in ``cal``.

    An event takes effect on ``ex_date`` when ``ex_date`` is a trading day in ``cal``,
    or otherwise on the first trading day in ``cal`` strictly after ``ex_date``
    (``prev_trade_day < ex_date <= trade_day``, handling typhoon/holiday closures).
    When ``warm`` is provided, events in ``(warm[-1], cal[0]]`` map to ``cal[0]``;
    without warmup, only events with ``ex_date >= cal[0]`` map into ``cal``.
    Multiple events landing on the same trading day are preserved in ascending ``ex_date`` order.
    """
    ev_by_date = {e.ex_date: e for e in series.events}
    ent_by_date = {f.ex_date: f for f in series.entitlements}
    all_ex_dates = sorted(set(ev_by_date) | set(ent_by_date))
    if not all_ex_dates or not cal:
        return {}

    last_cal = cal[-1]
    warm_end = warm[-1] if warm else None
    grouped: dict[date, list[tuple[date, CorporateAction | None, StockEntitlementFacts | None]]] = {}
    for ex_date in all_ex_dates:
        if ex_date > last_cal:
            continue
        if warm_end is not None:
            if ex_date <= warm_end:
                continue
        elif ex_date < cal[0]:
            continue
        eff_idx = bisect_left(cal, ex_date)
        if eff_idx < len(cal):
            eff_day = cal[eff_idx]
            grouped.setdefault(eff_day, []).append((ex_date, ev_by_date.get(ex_date), ent_by_date.get(ex_date)))
    return {day: tuple(items) for day, items in grouped.items()}


def _effective_limit_reference(
    corp_events: Sequence[CorporateAction],
    prior_close: Decimal | None,
) -> Decimal | None:
    """Compute daily price-limit reference price from effective corporate actions on ``trade_day``."""
    if not corp_events:
        return prior_close
    if len(corp_events) == 1:
        return corp_events[0].reference_price
    ref = prior_close if prior_close is not None else corp_events[0].previous_close
    for ev in corp_events:
        if ref == ev.previous_close:
            ref = ev.reference_price
        else:
            ref = ref * (ev.reference_price / ev.previous_close)
    return ref


def _adjusted_signal_history(
    series: StockDailySeries,
    prior_bars: tuple[DailyStockBar, ...],
) -> tuple[CompletedBar, ...]:
    """Build backward-adjusted CompletedBar signal window strictly through prior_bars[-1].trade_date."""
    through = prior_bars[-1].trade_date
    first_date = prior_bars[0].trade_date
    known_events = tuple(e for e in series.events if first_date < e.ex_date <= through)
    adjusted = price_series(prior_bars, known_events, adjusted=True, as_of=through)
    return _to_completed_daily(adjusted.bars)


@decimal_operation
def research_stock_daily_portfolio(
    strategy: StrategyRecord,
    universe: Sequence[StockDailySeries],
    fees: FeeSchedule,
    *,
    settings: StockDailyPortfolioSettings = StockDailyPortfolioSettings(),
    calendar_dates: Sequence[date] | None = None,
    warmup_dates: Sequence[date] | None = None,
    ranking_key: Callable[[str, date, tuple[CompletedBar, ...]], object] | None = None,
) -> StockDailyPortfolioResult:
    """Replay a typed daily strategy across a multi-stock cash portfolio.

    Causal execution guarantees:
    - Entry/exit signals are computed strictly on backward-adjusted completed prior daily bars
      via App's ``price_series`` and ``entry_signal`` / ``exit_signal``.
    - Orders fill on the next traded day's RAW ``open`` shifted adversely by ``fees.slippage_ticks``
      along TWSE/TPEX ``COMMON_STOCK_PRICE_BANDS``.
    - Suspended stocks (missing a bar on a calendar date) cannot enter or exit; their holding
      period extends automatically until trading resumes.
    - Held positions crossing ex-dates receive cash dividends (with optional payment-date
      receivable accrual) and stock-dividend share adjustments without fake NAV drawdowns.
    """
    _validate_inputs(strategy, universe, fees, settings)

    stop_pct = (
        settings.protective_stop_pct
        if settings.protective_stop_pct is not None
        else (strategy.parameters.stop_fraction if strategy.parameters is not None else None)
    )
    if stop_pct is None:
        raise DomainError('validation_failed', 'protective_stop_pct or strategy.parameters.stop_fraction required for risk sizing')

    by_id: dict[str, StockDailySeries] = {s.instrument_id: s for s in universe}
    bars_by_id_day: dict[str, dict[date, DailyStockBar]] = {s.instrument_id: {b.trade_date: b for b in s.bars} for s in universe}

    if calendar_dates is not None:
        cal = tuple(calendar_dates)
        if len(cal) < 2 or cal != tuple(sorted(set(cal))):
            raise DomainError('validation_failed', 'calendar_dates must contain >= 2 strictly increasing unique dates')
    else:
        cal = tuple(sorted({b.trade_date for s in universe for b in s.bars}))
        if len(cal) < 2:
            raise DomainError('validation_failed', 'at least 2 trading dates required across universe')

    if warmup_dates is not None:
        warm = tuple(warmup_dates)
        if any(type(d) is not date for d in warm):
            raise DomainError('validation_failed', 'warmup_dates must contain date objects')
        if warm and (warm != tuple(sorted(set(warm))) or warm[-1] >= cal[0]):
            raise DomainError(
                'validation_failed',
                'warmup_dates must be strictly increasing unique dates strictly before calendar_dates[0]',
            )
    else:
        warm = ()

    effective_events_by_id_day: dict[str, dict[date, tuple[tuple[date, CorporateAction | None, StockEntitlementFacts | None], ...]]] = {
        s.instrument_id: _effective_events_by_day(s, cal, warm) for s in universe
    }

    first_open, _ = _session_times(warm[0] if warm else cal[0])
    specs: dict[str, InstrumentSpec] = {inst_id: common_stock_spec(inst_id, effective_at=first_open) for inst_id in by_id}

    # Pre-track completed raw bars per stock strictly causally as dates advance.
    seen_bars: dict[str, list[DailyStockBar]] = {inst_id: [] for inst_id in by_id}
    last_close: dict[str, Decimal] = {}

    # Optional warmup pass strictly before cal[0]: advances seen_bars and last_close only.
    # Zero trades, zero cash/position/dividend mutations, zero equity-curve entries.
    # Ex-date and capital-reduction events on warmup dates are reflected causally when
    # _adjusted_signal_history calls price_series() across seen_bars.
    for warm_day in warm:
        for inst_id in by_id:
            bar_warm = bars_by_id_day[inst_id].get(warm_day)
            if bar_warm is not None:
                seen_bars[inst_id].append(bar_warm)
                last_close[inst_id] = bar_warm.close

    cash = settings.initial_cash
    receivables_queue: list[tuple[date, Decimal]] = []  # (payment_date, amount)
    positions: dict[str, _OpenPosition] = {}

    trades: list[PortfolioTrade] = []
    daily_returns: list[tuple[date, Decimal]] = []
    daily_open_positions: list[tuple[date, int]] = []
    daily_portfolio_heat: list[tuple[date, Decimal]] = []

    total_costs = Decimal('0')
    total_cash_dividends = Decimal('0')
    stock_dividend_events = 0
    inferred_entitlement_events = 0
    rejected_entries = 0
    limit_blocked_entries = 0
    limit_deferred_exits = 0

    prev_eod_equity = settings.initial_cash
    peak_equity = settings.initial_cash
    max_dd = Decimal('0')
    max_dd_pct = Decimal('0')

    def pending_receivables_total() -> Decimal:
        return sum((amt for _, amt in receivables_queue), Decimal('0'))

    def close_position(pos: _OpenPosition, trade_day: date, day_idx: int, ref_exit: Decimal, reason: str) -> None:
        nonlocal cash, total_costs
        spec = specs[pos.instrument_id]
        exit_price = adverse_stock_fill_price(spec, ref_exit, -1, fees.slippage_ticks)
        exit_fee = fees.transaction(spec, Side.SELL, exit_price, pos.current_shares)
        proceeds = exit_price * Decimal(pos.current_shares) - exit_fee
        cash += proceeds
        gross_price_pnl = exit_price * Decimal(pos.current_shares) - pos.entry_price * Decimal(pos.entry_shares)
        costs = pos.entry_fee + exit_fee
        total_costs += exit_fee
        net_pnl = gross_price_pnl + pos.accrued_cash_dividends - costs
        trades.append(
            PortfolioTrade(
                instrument_id=pos.instrument_id,
                entry_date=pos.entry_date,
                exit_date=trade_day,
                entry_shares=pos.entry_shares,
                exit_shares=pos.current_shares,
                entry_price=pos.entry_price,
                exit_price=exit_price,
                gross_price_pnl=gross_price_pnl,
                cash_dividends=pos.accrued_cash_dividends,
                costs=costs,
                net_pnl=net_pnl,
                exit_reason=reason,
                holding_trading_days=day_idx - pos.entry_day_index,
            )
        )

    for day_idx, trade_day in enumerate(cal):
        decision_at, _ = _session_times(trade_day)
        is_last_day = day_idx == len(cal) - 1

        # A. Settle matured cash dividend receivables into spendable cash.
        if receivables_queue:
            remaining_q: list[tuple[date, Decimal]] = []
            for pay_d, amt in receivables_queue:
                if pay_d <= trade_day:
                    cash += amt
                else:
                    remaining_q.append((pay_d, amt))
            receivables_queue = remaining_q

        # B. Apply ex-date entitlements (aligned to first trading day >= ex_date, in ex_date order)
        # to held positions opened prior to trade_day.
        for inst_id, pos in positions.items():
            if pos.entry_date >= trade_day:
                continue
            eff_items = effective_events_by_id_day[inst_id].get(trade_day)
            if not eff_items:
                continue
            for _ex_date, ev, ex in eff_items:
                cash_amt, pay_date, bonus_shares, inferred = _apply_ex_date_entitlement(
                    pos,
                    specs[inst_id],
                    fees,
                    stop_pct,
                    ev,
                    ex,
                    settings.entitlement_mode,
                )
                if cash_amt > 0:
                    total_cash_dividends += cash_amt
                    if pay_date is None or pay_date <= trade_day:
                        cash += cash_amt
                    else:
                        receivables_queue.append((pay_date, cash_amt))
                if bonus_shares > 0:
                    stock_dividend_events += 1
                if inferred:
                    inferred_entitlement_events += 1

        # Precompute daily +/-10% price limits (effective ex-date uses official reference_price; regular days use prior close).
        limits_today: dict[str, tuple[Decimal, Decimal]] = {}
        if settings.respect_price_limits:
            for inst_id in by_id:
                if trade_day not in bars_by_id_day[inst_id]:
                    continue
                eff_items = effective_events_by_id_day[inst_id].get(trade_day, ())
                corp_today = tuple(ev for _, ev, _ in eff_items if ev is not None)
                limit_ref = _effective_limit_reference(corp_today, last_close.get(inst_id))
                if limit_ref is not None:
                    limits_today[inst_id] = stock_limit_prices(specs[inst_id], limit_ref)

        # Build adjusted signal histories strictly from prior completed days (trade_date < trade_day).
        histories: dict[str, tuple[CompletedBar, ...]] = {}
        for inst_id in by_id:
            bar_today = bars_by_id_day[inst_id].get(trade_day)
            if bar_today is None:
                continue  # stock suspended/absent on trade_day -> cannot trade today
            prior = seen_bars[inst_id]
            if prior:
                window = tuple(prior[-settings.lookback_bars :])
                histories[inst_id] = _adjusted_signal_history(by_id[inst_id], window)

        closed_today: set[str] = set()
        deferred_today: set[str] = set()

        # C. Manage existing positions at open (only for stocks trading today; suspended positions carry forward).
        for inst_id in sorted(list(positions)):
            bar_today = bars_by_id_day[inst_id].get(trade_day)
            if bar_today is None:
                continue  # suspended: holding automatically extends
            pos = positions[inst_id]
            age = day_idx - pos.entry_day_index
            hist = histories.get(inst_id)
            deferred_reason = pos.deferred_exit_reason
            rule_exit = bool(hist) and age >= settings.min_holding_days and exit_signal(strategy, hist, decision_at)
            max_exit = age >= settings.max_holding_days
            end_exit = settings.close_open_at_end and is_last_day
            if deferred_reason is not None or max_exit or rule_exit or end_exit:
                reason = deferred_reason if deferred_reason is not None else ('max_days' if max_exit else ('rule' if rule_exit else 'end_of_period'))
                lim_pair = limits_today.get(inst_id)
                if lim_pair is not None and is_locked_limit_down(bar_today, lim_pair[1]):
                    pos.deferred_exit_reason = reason
                    limit_deferred_exits += 1
                    deferred_today.add(inst_id)
                    continue
                close_position(pos, trade_day, day_idx, bar_today.open, reason)
                del positions[inst_id]
                closed_today.add(inst_id)

        # D. Evaluate new entries at open (deterministic ordering, zero lookahead, strict risk & cash caps).
        if not (settings.close_open_at_end and is_last_day):
            entry_candidates: list[tuple[object, str]] = []
            for inst_id, hist in histories.items():
                if inst_id in positions or inst_id in closed_today:
                    continue
                if entry_signal(strategy, hist, decision_at):
                    sort_key = ranking_key(inst_id, trade_day, hist) if ranking_key is not None else inst_id
                    entry_candidates.append((sort_key, inst_id))
            entry_candidates.sort(key=lambda item: (item[0], item[1]))

            if entry_candidates:
                # Pre-open equity estimate uses cash + receivables + open positions marked at today's open (or prior close if suspended).
                pre_open_mtm = sum(
                    (
                        Decimal(p.current_shares)
                        * (bars_by_id_day[p.instrument_id][trade_day].open if trade_day in bars_by_id_day[p.instrument_id] else last_close[p.instrument_id])
                        for p in positions.values()
                    ),
                    Decimal('0'),
                )
                pre_open_equity = cash + pending_receivables_total() + pre_open_mtm
                current_heat = sum((p.planned_risk_twd for p in positions.values()), Decimal('0'))
                invested_notional = pre_open_mtm

                for _, inst_id in entry_candidates:
                    bar_today = bars_by_id_day[inst_id][trade_day]
                    lim_pair = limits_today.get(inst_id)
                    if lim_pair is not None and bar_today.open >= lim_pair[0]:
                        rejected_entries += 1
                        limit_blocked_entries += 1
                        continue
                    spec = specs[inst_id]
                    entry_price = adverse_stock_fill_price(spec, bar_today.open, 1, fees.slippage_ticks)
                    stop_level = _stop_level_for(spec, entry_price, stop_pct)
                    if stop_level is None or stop_level >= entry_price:
                        rejected_entries += 1
                        continue
                    shares, planned_risk = risk_sized_stock_lots(
                        spec,
                        fees,
                        entry_price=entry_price,
                        stop_price=stop_level,
                        equity=pre_open_equity,
                        available_cash=cash,
                        current_open_heat=current_heat,
                        risk_fraction=settings.risk_fraction,
                        max_position_fraction=settings.max_position_fraction,
                        max_portfolio_heat=settings.max_portfolio_heat,
                        max_cash_utilization=settings.max_cash_utilization,
                        invested_notional=invested_notional,
                    )
                    if shares < spec.lot_size:
                        rejected_entries += 1
                        continue
                    entry_fee = fees.transaction(spec, Side.BUY, entry_price, shares)
                    total_outlay = entry_price * Decimal(shares) + entry_fee
                    cash -= total_outlay
                    total_costs += entry_fee
                    current_heat += planned_risk
                    invested_notional += entry_price * Decimal(shares)
                    positions[inst_id] = _OpenPosition(
                        instrument_id=inst_id,
                        entry_date=trade_day,
                        entry_day_index=day_idx,
                        entry_shares=shares,
                        current_shares=shares,
                        entry_price=entry_price,
                        entry_fee=entry_fee,
                        stop_reference_price=entry_price,
                        stop_level=stop_level,
                        planned_risk_twd=planned_risk,
                    )

        # E. Intrabar protective stop check (including entry day) for all stocks trading today.
        for inst_id in sorted(list(positions)):
            if inst_id in deferred_today:
                continue
            bar_today = bars_by_id_day[inst_id].get(trade_day)
            if bar_today is None:
                continue
            pos = positions[inst_id]
            if pos.stop_level is not None and bar_today.low <= pos.stop_level:
                lim_pair = limits_today.get(inst_id)
                if lim_pair is not None and is_locked_limit_down(bar_today, lim_pair[1]):
                    if pos.deferred_exit_reason is None:
                        pos.deferred_exit_reason = 'stop'
                    limit_deferred_exits += 1
                    continue
                stop_ref = min(bar_today.open, pos.stop_level)
                close_position(pos, trade_day, day_idx, stop_ref, 'stop')
                del positions[inst_id]

        # F. Advance causal completed bar history and compute EOD mark-to-market equity & daily return.
        for inst_id in by_id:
            bar_today = bars_by_id_day[inst_id].get(trade_day)
            if bar_today is not None:
                seen_bars[inst_id].append(bar_today)
                last_close[inst_id] = bar_today.close
            elif inst_id in last_close:
                eff_items = effective_events_by_id_day[inst_id].get(trade_day, ())
                corp_today = tuple(ev for _, ev, _ in eff_items if ev is not None)
                if corp_today:
                    adj_ref = _effective_limit_reference(corp_today, last_close[inst_id])
                    if adj_ref is not None:
                        last_close[inst_id] = adj_ref

        open_mtm = sum((Decimal(p.current_shares) * last_close[p.instrument_id] for p in positions.values()), Decimal('0'))
        eod_equity = cash + pending_receivables_total() + open_mtm
        day_ret = (eod_equity / prev_eod_equity - Decimal('1')) if prev_eod_equity > 0 else Decimal('0')
        daily_returns.append((trade_day, day_ret))
        daily_open_positions.append((trade_day, len(positions)))
        eod_heat = sum((p.planned_risk_twd for p in positions.values()), Decimal('0'))
        daily_portfolio_heat.append((trade_day, (eod_heat / eod_equity) if eod_equity > 0 else Decimal('0')))
        prev_eod_equity = eod_equity

        if eod_equity > peak_equity:
            peak_equity = eod_equity
        dd = peak_equity - eod_equity
        if dd > max_dd:
            max_dd = dd
        if peak_equity > 0:
            dd_pct = dd / peak_equity
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    final_receivables = pending_receivables_total()
    open_mtm_end = sum((Decimal(p.current_shares) * last_close[p.instrument_id] for p in positions.values()), Decimal('0'))
    final_equity = cash + final_receivables + open_mtm_end
    net_pnl = final_equity - settings.initial_cash

    fingerprint_material: tuple[object, ...] = (
        PRODUCER,
        strategy.strategy_id,
        strategy.version,
        strategy.form,
        strategy.definition,
        strategy.policy,
        strategy.parameters,
        tuple(sorted(by_id)),
        fees,
        settings,
        cal[0].isoformat(),
        cal[-1].isoformat(),
        len(cal),
        str(net_pnl),
        len(trades),
    )
    if warm:
        fingerprint_material = (*fingerprint_material, warm[0].isoformat(), warm[-1].isoformat(), len(warm))
    fingerprint = _digest(fingerprint_material)

    return StockDailyPortfolioResult(
        strategy_id=strategy.strategy_id,
        version=strategy.version,
        producer=PRODUCER,
        initial_cash=settings.initial_cash,
        final_equity=final_equity,
        final_cash=cash,
        final_receivables=final_receivables,
        net_pnl=net_pnl,
        total_costs=total_costs,
        total_cash_dividends=total_cash_dividends,
        stock_dividend_events=stock_dividend_events,
        inferred_entitlement_events=inferred_entitlement_events,
        max_drawdown=max_dd,
        max_drawdown_pct=max_dd_pct,
        trades=tuple(trades),
        daily_returns=tuple(daily_returns),
        daily_open_positions=tuple(daily_open_positions),
        daily_portfolio_heat=tuple(daily_portfolio_heat),
        trading_days=len(daily_returns),
        rejected_entries=rejected_entries,
        cost_version=fees.version,
        fingerprint=fingerprint,
        limit_blocked_entries=limit_blocked_entries,
        limit_deferred_exits=limit_deferred_exits,
    )
