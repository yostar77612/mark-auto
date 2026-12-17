"""Pure research validation metrics shared across strategy categories.

Provides deterministic, stdlib-only implementations for:
- Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (DSR)
- Compounded maximum drawdown and longest recovery duration (calendar & trading days)
- Top-K winning trade exclusion check
- Multiplied cost/slippage stress schedule and evaluation
- One-at-a-time parameter perturbation plateau scan
- Walk-forward profitable-window stability check

No I/O, network, broker or persistence dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from hashlib import sha256
import math
import statistics

from quantlab.core import ValidationError
from quantlab.trading.domain.costs import FeeSchedule, ProductFeeSchedule

EULER_GAMMA = 0.5772156649015329
PRECISION = Decimal('0.000000000001')
DEFAULT_PLATEAU_RATIOS = (
    Decimal('0.8'),
    Decimal('0.9'),
    Decimal('1.0'),
    Decimal('1.1'),
    Decimal('1.2'),
)
_NORMAL = statistics.NormalDist()


def _quantize(value: float | Decimal) -> Decimal:
    with localcontext(Context(prec=400, rounding=ROUND_HALF_EVEN)):
        return Decimal(str(value)).quantize(PRECISION, rounding=ROUND_HALF_EVEN)


def _to_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValidationError(f'{name} must be a finite numeric value')
    try:
        with localcontext(Context(prec=400)):
            number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f'{name} must be a finite numeric value') from exc
    if not number.is_finite():
        raise ValidationError(f'{name} must be finite')
    return number


def _to_float_list(values: Sequence[object], name: str) -> list[float]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        raise ValidationError(f'{name} must be a sequence')
    result: list[float] = []
    for raw in values:
        dec = _to_decimal(raw, name)
        flt = float(dec)
        if not math.isfinite(flt):
            raise ValidationError(f'{name} exceeds finite float range')
        result.append(flt)
    return result


@dataclass(frozen=True)
class DeflatedSharpeResult:
    observations: int
    trial_count: int
    sharpe_per_period: Decimal | None
    sharpe_annualized: Decimal | None
    expected_max_sharpe: Decimal | None
    trial_sharpe_std: Decimal | None
    skewness: Decimal | None
    kurtosis: Decimal | None
    z_score: Decimal | None
    dsr: Decimal | None
    p_value: Decimal | None
    passed: bool
    reason: str | None = None


def deflated_sharpe_ratio(
    returns: Sequence[object],
    *,
    trial_count: int,
    trial_sharpes: Sequence[object] | None = None,
    alpha: Decimal = Decimal('0.05'),
    periods_per_year: int = 252,
) -> DeflatedSharpeResult:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio on per-period returns.

    ``trial_sharpes``, when supplied, must be per-period (non-annualized) Sharpe
    ratios on the exact same periodicity as ``returns`` (e.g. daily Sharpe ratios
    when ``returns`` are daily returns). Uses a conservative floor ``1 / sqrt(T - 1)``
    for the cross-sectional trial Sharpe standard deviation so ``expected_max_sharpe``
    strictly increases with ``trial_count`` even when ``trial_sharpes`` are clustered
    or unavailable.
    """
    if type(trial_count) is not int or trial_count < 1:
        raise ValidationError('trial_count must be an integer >= 1')
    if type(periods_per_year) is not int or periods_per_year < 1:
        raise ValidationError('periods_per_year must be an integer >= 1')
    alpha_dec = _to_decimal(alpha, 'alpha')
    if not Decimal('0') < alpha_dec < Decimal('1'):
        raise ValidationError('alpha must lie strictly in (0, 1)')

    values = _to_float_list(returns, 'returns')
    n = len(values)
    if n < 3:
        return DeflatedSharpeResult(n, trial_count, None, None, None, None, None, None, None, None, None, False, 'fewer_than_3_observations')

    mean = statistics.mean(values)
    sd = statistics.stdev(values)
    if sd <= 0.0 or not math.isfinite(sd):
        return DeflatedSharpeResult(n, trial_count, None, None, None, None, None, None, None, None, None, False, 'zero_return_variance')

    sr = mean / sd
    sr_ann = sr * math.sqrt(periods_per_year)

    # Central moments for skewness (gamma_3) and non-excess kurtosis (gamma_4; normal = 3).
    centered = [x - mean for x in values]
    m2 = math.fsum(d * d for d in centered) / n
    m3 = math.fsum(d * d * d for d in centered) / n
    m4 = math.fsum(d * d * d * d for d in centered) / n
    skew = m3 / (m2**1.5) if m2 > 0 else 0.0
    kurt = m4 / (m2 * m2) if m2 > 0 else 3.0

    floor_std = 1.0 / math.sqrt(n - 1)
    if trial_sharpes is not None:
        sharpe_list = _to_float_list(trial_sharpes, 'trial_sharpes')
        observed_std = statistics.stdev(sharpe_list) if len(sharpe_list) >= 2 else 0.0
        sigma_sr = max(observed_std, floor_std)
    else:
        sigma_sr = floor_std

    if trial_count == 1:
        sr0 = 0.0
    else:
        p1 = 1.0 - 1.0 / trial_count
        p2 = 1.0 - 1.0 / (trial_count * math.e)
        sr0 = sigma_sr * ((1.0 - EULER_GAMMA) * _NORMAL.inv_cdf(p1) + EULER_GAMMA * _NORMAL.inv_cdf(p2))

    denom = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr
    if denom <= 0.0 or not math.isfinite(denom):
        return DeflatedSharpeResult(
            n,
            trial_count,
            _quantize(sr),
            _quantize(sr_ann),
            _quantize(sr0),
            _quantize(sigma_sr),
            _quantize(skew),
            _quantize(kurt),
            None,
            None,
            None,
            False,
            'nonpositive_sr_variance_denominator',
        )

    z = (sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom)
    dsr_val = _NORMAL.cdf(z)
    p_val = 1.0 - dsr_val
    dsr_dec = _quantize(dsr_val)
    p_dec = _quantize(p_val)
    passed = dsr_dec >= Decimal('1') - alpha_dec and p_dec <= alpha_dec

    return DeflatedSharpeResult(
        observations=n,
        trial_count=trial_count,
        sharpe_per_period=_quantize(sr),
        sharpe_annualized=_quantize(sr_ann),
        expected_max_sharpe=_quantize(sr0),
        trial_sharpe_std=_quantize(sigma_sr),
        skewness=_quantize(skew),
        kurtosis=_quantize(kurt),
        z_score=_quantize(z),
        dsr=dsr_dec,
        p_value=p_dec,
        passed=passed,
        reason=None,
    )


@dataclass(frozen=True)
class DrawdownRecoveryResult:
    observations: int
    max_drawdown_pct: Decimal
    max_recovery_calendar_days: int
    max_recovery_trading_days: int
    unrecovered_at_end: bool
    worst_calendar_episode_start: date | None
    worst_calendar_episode_end: date | None
    worst_trading_episode_start: date | None
    worst_trading_episode_end: date | None
    passed: bool


def max_drawdown_recovery(
    dated_returns: Sequence[tuple[date, object]],
    *,
    max_calendar_days: int = 183,
    max_trading_days: int = 126,
) -> DrawdownRecoveryResult:
    """Compute compounded max drawdown and longest recovery durations independently.

    Compounds starting from initial equity ``1`` prior to the first trading date.
    If the very first trading day has a negative return, that drawdown episode's
    start date is recorded as the first trading date (representing initial equity
    ``1`` entering day 1) while its trading-day count starts from index ``-1``
    (so recovering on day 2 counts as 1 calendar day and 2 trading days).

    Calendar-day and trading-day maxima are tracked independently across all
    drawdown episodes (including an ongoing unrecovered drawdown at the end of
    the series) and both must satisfy their respective limits to pass.
    """
    if type(max_calendar_days) is not int or max_calendar_days < 0:
        raise ValidationError('max_calendar_days must be a nonnegative integer')
    if type(max_trading_days) is not int or max_trading_days < 0:
        raise ValidationError('max_trading_days must be a nonnegative integer')
    if not isinstance(dated_returns, Sequence) or not dated_returns:
        raise ValidationError('dated_returns must be a nonempty sequence')

    parsed: list[tuple[date, Decimal]] = []
    previous_day: date | None = None
    for row in dated_returns:
        if not isinstance(row, tuple) or len(row) != 2 or type(row[0]) is not date:
            raise ValidationError('each dated_returns entry must be (date, return)')
        day, raw_ret = row
        if previous_day is not None and day <= previous_day:
            raise ValidationError('dated_returns dates must be strictly increasing')
        ret = _to_decimal(raw_ret, 'daily_return')
        if ret < Decimal('-1'):
            raise ValidationError('daily_return cannot be below -1')
        parsed.append((day, ret))
        previous_day = day

    with localcontext(Context(prec=400, rounding=ROUND_HALF_EVEN)):
        equity = Decimal(1)
        peak = Decimal(1)
        peak_date = parsed[0][0]
        peak_idx = -1
        in_drawdown = False
        dd_start_date: date | None = None
        dd_start_idx = -1

        max_dd = Decimal(0)
        max_cal = 0
        max_trd = 0
        worst_cal_start: date | None = None
        worst_cal_end: date | None = None
        worst_trd_start: date | None = None
        worst_trd_end: date | None = None

        for idx, (day, ret) in enumerate(parsed):
            equity *= Decimal(1) + ret
            if equity >= peak:
                if in_drawdown and dd_start_date is not None:
                    cal_days = (day - dd_start_date).days
                    trd_days = idx - dd_start_idx
                    if cal_days > max_cal:
                        max_cal = cal_days
                        worst_cal_start, worst_cal_end = dd_start_date, day
                    if trd_days > max_trd:
                        max_trd = trd_days
                        worst_trd_start, worst_trd_end = dd_start_date, day
                    in_drawdown = False
                    dd_start_date = None
                peak = equity
                peak_date = day
                peak_idx = idx
            else:
                dd = (peak - equity) / peak
                if dd > max_dd:
                    max_dd = dd
                if not in_drawdown:
                    in_drawdown = True
                    dd_start_date = peak_date
                    dd_start_idx = peak_idx

        unrecovered = False
        if in_drawdown and dd_start_date is not None:
            unrecovered = True
            last_day = parsed[-1][0]
            cal_days = (last_day - dd_start_date).days
            trd_days = (len(parsed) - 1) - dd_start_idx
            if cal_days > max_cal:
                max_cal = cal_days
                worst_cal_start, worst_cal_end = dd_start_date, last_day
            if trd_days > max_trd:
                max_trd = trd_days
                worst_trd_start, worst_trd_end = dd_start_date, last_day

    passed = max_cal <= max_calendar_days and max_trd <= max_trading_days
    return DrawdownRecoveryResult(
        observations=len(parsed),
        max_drawdown_pct=_quantize(max_dd),
        max_recovery_calendar_days=max_cal,
        max_recovery_trading_days=max_trd,
        unrecovered_at_end=unrecovered,
        worst_calendar_episode_start=worst_cal_start,
        worst_calendar_episode_end=worst_cal_end,
        worst_trading_episode_start=worst_trd_start,
        worst_trading_episode_end=worst_trd_end,
        passed=passed,
    )


@dataclass(frozen=True)
class TopTradesExclusionResult:
    total_trades: int
    removed_count: int
    total_net_pnl: Decimal
    removed_net_pnl: Decimal
    remaining_net_pnl: Decimal
    remaining_profit_factor: Decimal | None
    remaining_profit_factor_reason: str | None
    passed: bool


def exclude_top_trades_check(net_pnls: Sequence[object], *, top_k: int = 5) -> TopTradesExclusionResult:
    """Verify profitability after removing the ``top_k`` highest-PnL closed trades."""
    if type(top_k) is not int or top_k < 1:
        raise ValidationError('top_k must be an integer >= 1')
    if not isinstance(net_pnls, Sequence) or isinstance(net_pnls, (str, bytes)):
        raise ValidationError('net_pnls must be a sequence')

    values = [_to_decimal(raw, 'net_pnl') for raw in net_pnls]
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)):
        ordered = sorted(values, reverse=True)
        removed = ordered[:top_k]
        remaining = ordered[top_k:]
        total_pnl = sum(ordered, Decimal('0'))
        removed_pnl = sum(removed, Decimal('0'))
        remaining_pnl = sum(remaining, Decimal('0'))

        gains = sum((x for x in remaining if x > 0), Decimal('0'))
        losses = -sum((x for x in remaining if x < 0), Decimal('0'))
        if not remaining:
            pf, pf_reason = None, 'no_remaining_trades'
        elif losses == 0:
            pf, pf_reason = None, 'no_remaining_losses' if gains > 0 else 'zero_remaining_pnl'
        else:
            pf, pf_reason = _quantize(gains / losses), None

    return TopTradesExclusionResult(
        total_trades=len(values),
        removed_count=len(removed),
        total_net_pnl=total_pnl,
        removed_net_pnl=removed_pnl,
        remaining_net_pnl=remaining_pnl,
        remaining_profit_factor=pf,
        remaining_profit_factor_reason=pf_reason,
        passed=len(remaining) > 0 and remaining_pnl > 0,
    )


@dataclass(frozen=True)
class CostStressResult:
    multiplier: int
    baseline_net_pnl: Decimal
    stressed_net_pnl: Decimal
    retention_ratio: Decimal | None
    passed: bool


def scale_fee_schedule(fees: FeeSchedule, *, multiplier: int = 2) -> FeeSchedule:
    """Return a new FeeSchedule with all commissions, minimums, taxes and slippage ticks scaled."""
    if not isinstance(fees, FeeSchedule):
        raise ValidationError('fees must be a FeeSchedule')
    if type(multiplier) is not int or multiplier < 1:
        raise ValidationError('multiplier must be an integer >= 1')
    factor = Decimal(multiplier)
    digest = sha256(f'{fees.version}:x{multiplier}'.encode('utf-8')).hexdigest()[:24]
    version = f'stress-x{multiplier}-{digest}'
    if isinstance(fees, ProductFeeSchedule) and fees.futures_fees_by_product:
        return ProductFeeSchedule(
            version=version,
            buy_rate=fees.buy_rate * factor,
            sell_rate=fees.sell_rate * factor,
            sell_tax_rate=fees.sell_tax_rate * factor,
            minimum_fee=fees.minimum_fee * factor,
            futures_fee_per_contract=fees.futures_fee_per_contract * factor,
            futures_tax_rate=fees.futures_tax_rate * factor,
            slippage_ticks=fees.slippage_ticks * multiplier,
            futures_fees_by_product=tuple((root, fee * factor) for root, fee in fees.futures_fees_by_product),
        )
    return FeeSchedule(
        version=version,
        buy_rate=fees.buy_rate * factor,
        sell_rate=fees.sell_rate * factor,
        sell_tax_rate=fees.sell_tax_rate * factor,
        minimum_fee=fees.minimum_fee * factor,
        futures_fee_per_contract=fees.futures_fee_per_contract * factor,
        futures_tax_rate=fees.futures_tax_rate * factor,
        slippage_ticks=fees.slippage_ticks * multiplier,
    )


def evaluate_cost_stress(
    baseline_net_pnl: object,
    stressed_net_pnl: object,
    *,
    multiplier: int = 2,
) -> CostStressResult:
    """Evaluate whether a strategy stays profitable under multiplied friction."""
    if type(multiplier) is not int or multiplier < 1:
        raise ValidationError('multiplier must be an integer >= 1')
    base = _to_decimal(baseline_net_pnl, 'baseline_net_pnl')
    stressed = _to_decimal(stressed_net_pnl, 'stressed_net_pnl')
    retention = _quantize(stressed / base) if base > 0 else None
    return CostStressResult(
        multiplier=multiplier,
        baseline_net_pnl=base,
        stressed_net_pnl=stressed,
        retention_ratio=retention,
        passed=base > 0 and stressed > 0,
    )


@dataclass(frozen=True)
class PlateauPointMetric:
    net_pnl: Decimal
    profit_factor: Decimal | None
    max_drawdown_pct: Decimal | None = None
    no_losses: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, 'net_pnl', _to_decimal(self.net_pnl, 'net_pnl'))
        if self.profit_factor is not None:
            pf = _to_decimal(self.profit_factor, 'profit_factor')
            if pf < 0:
                raise ValidationError('profit_factor cannot be negative')
            object.__setattr__(self, 'profit_factor', pf)
        if self.max_drawdown_pct is not None:
            dd = _to_decimal(self.max_drawdown_pct, 'max_drawdown_pct')
            if dd < 0:
                raise ValidationError('max_drawdown_pct cannot be negative')
            object.__setattr__(self, 'max_drawdown_pct', dd)
        if type(self.no_losses) is not bool:
            raise ValidationError('no_losses must be boolean')


@dataclass(frozen=True)
class PlateauNeighbor:
    parameter: str
    ratio: Decimal
    value: int | Decimal
    metric: PlateauPointMetric
    profitable_and_pf_ok: bool
    drop_ratio: Decimal | None


@dataclass(frozen=True)
class PlateauScanResult:
    baseline: PlateauPointMetric
    neighbors: tuple[PlateauNeighbor, ...]
    total_neighbors: int
    passing_neighbors: int
    passing_share: Decimal
    worst_drop_ratio: Decimal | None
    has_cliff: bool
    passed: bool


def _perturb_value(
    base_value: int | Decimal,
    ratio: Decimal,
    *,
    min_int_step: int,
    int_bound: tuple[int, int] | None,
    decimal_bound: tuple[Decimal, Decimal] | None,
) -> int | Decimal:
    if type(base_value) is int:
        raw = (Decimal(base_value) * ratio).to_integral_value(rounding=ROUND_HALF_UP)
        candidate = int(raw)
        if ratio < Decimal('1') and candidate >= base_value:
            candidate = base_value - min_int_step
        elif ratio > Decimal('1') and candidate <= base_value:
            candidate = base_value + min_int_step
        if int_bound is not None:
            lo, hi = int_bound
            candidate = max(lo, min(hi, candidate))
        return candidate
    candidate_dec = base_value * ratio
    if decimal_bound is not None:
        lo_d, hi_d = decimal_bound
        candidate_dec = max(lo_d, min(hi_d, candidate_dec))
    return candidate_dec


def _coerce_metric(raw: PlateauPointMetric | Mapping[str, object]) -> PlateauPointMetric:
    if isinstance(raw, PlateauPointMetric):
        return raw
    if isinstance(raw, Mapping) and 'net_pnl' in raw:
        return PlateauPointMetric(
            net_pnl=raw['net_pnl'],  # type: ignore[arg-type]
            profit_factor=raw.get('profit_factor'),  # type: ignore[arg-type]
            max_drawdown_pct=raw.get('max_drawdown_pct'),  # type: ignore[arg-type]
            no_losses=bool(raw.get('no_losses', False)),
        )
    raise ValidationError('evaluator must return PlateauPointMetric or mapping with net_pnl')


def parameter_plateau_scan(
    base_params: Mapping[str, object],
    evaluator: Callable[[dict[str, object]], PlateauPointMetric | Mapping[str, object]],
    *,
    parameter_names: Sequence[str] | None = None,
    ratios: Sequence[Decimal] = DEFAULT_PLATEAU_RATIOS,
    min_profitable_share: Decimal = Decimal('0.80'),
    min_profit_factor: Decimal = Decimal('1.1'),
    max_cliff_drop: Decimal = Decimal('0.50'),
    min_int_step: int = 1,
    int_bounds: Mapping[str, tuple[int, int]] | None = None,
    decimal_bounds: Mapping[str, tuple[Decimal, Decimal]] | None = None,
) -> PlateauScanResult:
    """One-at-a-time +/-10% and +/-20% parameter sensitivity plateau scan.

    Evaluates the baseline once, then perturbs each selected numeric parameter
    across ``ratios`` (excluding ``1.0`` and duplicate clamped values). Passes
    when baseline is profitable, at least ``min_profitable_share`` of neighbors
    are profitable with PF >= ``min_profit_factor``, and no neighbor suffers a
    cliff drop larger than ``max_cliff_drop`` relative to baseline net PnL.
    """
    if not isinstance(base_params, Mapping) or not base_params:
        raise ValidationError('base_params must be a nonempty mapping')
    if not callable(evaluator):
        raise ValidationError('evaluator must be callable')
    if type(min_int_step) is not int or min_int_step < 1:
        raise ValidationError('min_int_step must be an integer >= 1')

    min_share = _to_decimal(min_profitable_share, 'min_profitable_share')
    min_pf = _to_decimal(min_profit_factor, 'min_profit_factor')
    max_drop = _to_decimal(max_cliff_drop, 'max_cliff_drop')
    if not Decimal('0') <= min_share <= Decimal('1'):
        raise ValidationError('min_profitable_share must be in [0, 1]')
    if min_pf <= Decimal('0') or not Decimal('0') <= max_drop <= Decimal('1'):
        raise ValidationError('invalid min_profit_factor or max_cliff_drop')

    ratio_list = [_to_decimal(r, 'ratio') for r in ratios]
    if any(r <= 0 for r in ratio_list):
        raise ValidationError('ratios must be strictly positive')

    keys = (
        list(parameter_names)
        if parameter_names is not None
        else [k for k, v in base_params.items() if not isinstance(v, bool) and isinstance(v, (int, Decimal))]
    )
    if not keys:
        raise ValidationError('at least one numeric parameter is required for plateau scan')

    baseline = _coerce_metric(evaluator(dict(base_params)))
    neighbors: list[PlateauNeighbor] = []

    for key in keys:
        if key not in base_params:
            raise ValidationError(f'unknown parameter {key}')
        base_val = base_params[key]
        if isinstance(base_val, bool) or not isinstance(base_val, (int, Decimal)):
            raise ValidationError(f'parameter {key} must be int or Decimal')
        seen_values: set[int | Decimal] = {base_val}
        for ratio in ratio_list:
            if ratio == Decimal('1'):
                continue
            perturbed = _perturb_value(
                base_val,
                ratio,
                min_int_step=min_int_step,
                int_bound=int_bounds.get(key) if int_bounds else None,
                decimal_bound=decimal_bounds.get(key) if decimal_bounds else None,
            )
            if perturbed in seen_values:
                continue
            seen_values.add(perturbed)
            candidate_params = dict(base_params)
            candidate_params[key] = perturbed
            metric = _coerce_metric(evaluator(candidate_params))
            pf_ok = (metric.profit_factor is not None and metric.profit_factor >= min_pf) or (
                metric.profit_factor is None and metric.no_losses and metric.net_pnl > 0
            )
            ok = metric.net_pnl > 0 and pf_ok
            drop = _quantize((baseline.net_pnl - metric.net_pnl) / baseline.net_pnl) if baseline.net_pnl > 0 else None
            neighbors.append(PlateauNeighbor(key, ratio, perturbed, metric, ok, drop))

    total = len(neighbors)
    passing = sum(1 for item in neighbors if item.profitable_and_pf_ok)
    share = _quantize(Decimal(passing) / Decimal(total)) if total else Decimal('0')
    drops = [item.drop_ratio for item in neighbors if item.drop_ratio is not None]
    worst_drop = max(drops) if drops else None
    has_cliff = baseline.net_pnl <= 0 or (worst_drop is not None and worst_drop > max_drop)
    passed = total > 0 and baseline.net_pnl > 0 and share >= min_share and not has_cliff

    return PlateauScanResult(
        baseline=baseline,
        neighbors=tuple(neighbors),
        total_neighbors=total,
        passing_neighbors=passing,
        passing_share=share,
        worst_drop_ratio=worst_drop,
        has_cliff=has_cliff,
        passed=passed,
    )


@dataclass(frozen=True)
class WindowStabilityResult:
    total_windows: int
    profitable_windows: int
    profitable_ratio: Decimal
    passed: bool


def walk_forward_window_stability(
    window_net_pnls: Sequence[object],
    *,
    min_numerator: int = 2,
    min_denominator: int = 3,
) -> WindowStabilityResult:
    """Verify that at least ``min_numerator / min_denominator`` WF windows are profitable."""
    if type(min_numerator) is not int or type(min_denominator) is not int or not 0 < min_numerator <= min_denominator:
        raise ValidationError('min_numerator/min_denominator must form a valid ratio in (0, 1]')
    if not isinstance(window_net_pnls, Sequence) or isinstance(window_net_pnls, (str, bytes)) or not window_net_pnls:
        raise ValidationError('window_net_pnls must be a nonempty sequence')

    values = [_to_decimal(raw, 'window_net_pnl') for raw in window_net_pnls]
    total = len(values)
    profitable = sum(1 for x in values if x > 0)
    passed = profitable * min_denominator >= total * min_numerator
    return WindowStabilityResult(
        total_windows=total,
        profitable_windows=profitable,
        profitable_ratio=_quantize(Decimal(profitable) / Decimal(total)),
        passed=passed,
    )
