"""Unit tests for shared research validation metrics (PR-1)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import math
import statistics
import unittest

from quantlab.core import ValidationError
from quantlab.research_core.domain.validation_metrics import (
    PlateauPointMetric,
    deflated_sharpe_ratio,
    evaluate_cost_stress,
    exclude_top_trades_check,
    max_drawdown_recovery,
    parameter_plateau_scan,
    scale_fee_schedule,
    walk_forward_window_stability,
)
from quantlab.trading.domain.costs import FeeSchedule


class DeflatedSharpeTests(unittest.TestCase):
    def test_single_trial_matches_probabilistic_sharpe_formula(self):
        returns = [Decimal('0.004'), Decimal('-0.001'), Decimal('0.003'), Decimal('0.002'), Decimal('-0.002')] * 20
        res = deflated_sharpe_ratio(returns, trial_count=1)
        self.assertIsNone(res.reason)
        self.assertEqual(res.observations, 100)
        self.assertEqual(res.expected_max_sharpe, Decimal('0.000000000000'))
        self.assertTrue(res.passed)
        self.assertGreater(res.dsr, Decimal('0.99'))
        self.assertLess(res.p_value, Decimal('0.01'))

        # Independent reference check
        vals = [float(x) for x in returns]
        m = statistics.mean(vals)
        s = statistics.stdev(vals)
        sr = m / s
        m2 = sum((x - m) ** 2 for x in vals) / len(vals)
        m3 = sum((x - m) ** 3 for x in vals) / len(vals)
        m4 = sum((x - m) ** 4 for x in vals) / len(vals)
        skew = m3 / (m2**1.5)
        kurt = m4 / (m2 * m2)
        z = sr * math.sqrt(len(vals) - 1) / math.sqrt(1 - skew * sr + (kurt - 1) / 4 * sr * sr)
        expected_dsr = statistics.NormalDist().cdf(z)
        self.assertAlmostEqual(float(res.dsr), expected_dsr, places=10)

    def test_more_trials_strictly_raise_bar_and_lower_dsr(self):
        # Moderate edge: passes at N=1, fails under heavy data mining (N=500)
        returns = [Decimal('0.0020'), Decimal('-0.0015'), Decimal('0.0018'), Decimal('-0.0010')] * 30
        r1 = deflated_sharpe_ratio(returns, trial_count=1)
        r20 = deflated_sharpe_ratio(returns, trial_count=20)
        r500 = deflated_sharpe_ratio(returns, trial_count=500)
        self.assertLess(r1.expected_max_sharpe, r20.expected_max_sharpe)
        self.assertLess(r20.expected_max_sharpe, r500.expected_max_sharpe)
        self.assertGreater(r1.dsr, r20.dsr)
        self.assertGreater(r20.dsr, r500.dsr)
        self.assertTrue(r1.passed)
        self.assertFalse(r500.passed)

    def test_trial_sharpes_wide_dispersion_raises_threshold(self):
        returns = [Decimal('0.003'), Decimal('-0.001'), Decimal('0.002'), Decimal('-0.0005')] * 30
        narrow = deflated_sharpe_ratio(returns, trial_count=30, trial_sharpes=[Decimal('0.05'), Decimal('0.06')])
        wide = deflated_sharpe_ratio(returns, trial_count=30, trial_sharpes=[Decimal('-0.20'), Decimal('0.30'), Decimal('0.05')])
        self.assertGreater(wide.trial_sharpe_std, narrow.trial_sharpe_std)
        self.assertGreater(wide.expected_max_sharpe, narrow.expected_max_sharpe)
        self.assertLess(wide.dsr, narrow.dsr)

    def test_short_or_zero_variance_fails_closed(self):
        short = deflated_sharpe_ratio([Decimal('0.01'), Decimal('0.02')], trial_count=1)
        self.assertFalse(short.passed)
        self.assertEqual(short.reason, 'fewer_than_3_observations')

        flat = deflated_sharpe_ratio([Decimal('0.01')] * 10, trial_count=1)
        self.assertFalse(flat.passed)
        self.assertEqual(flat.reason, 'zero_return_variance')

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(ValidationError):
            deflated_sharpe_ratio([Decimal('0.01')] * 5, trial_count=0)
        with self.assertRaises(ValidationError):
            deflated_sharpe_ratio([True, Decimal('0.01'), Decimal('0.02')], trial_count=1)
        with self.assertRaises(ValidationError):
            deflated_sharpe_ratio([Decimal('NaN'), Decimal('0.01'), Decimal('0.02')], trial_count=1)


class DrawdownRecoveryTests(unittest.TestCase):
    def test_recovered_drawdown_duration_and_max_dd(self):
        start = date(2025, 1, 2)
        series = [
            (start, Decimal('0.10')),  # peak 1.10 on Jan 2
            (start + timedelta(days=1), Decimal('-0.10')),  # 0.99 (-10%)
            (start + timedelta(days=4), Decimal('0.05')),  # 1.0395
            (start + timedelta(days=10), Decimal('0.06')),  # 1.10187 -> recovered on Jan 12 (10 cal days, 3 trading days)
        ]
        res = max_drawdown_recovery(series, max_calendar_days=183, max_trading_days=126)
        self.assertEqual(res.max_drawdown_pct, Decimal('0.100000000000'))
        self.assertEqual(res.max_recovery_calendar_days, 10)
        self.assertEqual(res.max_recovery_trading_days, 3)
        self.assertFalse(res.unrecovered_at_end)
        self.assertEqual(res.worst_calendar_episode_start, start)
        self.assertEqual(res.worst_calendar_episode_end, start + timedelta(days=10))
        self.assertEqual(res.worst_trading_episode_start, start)
        self.assertEqual(res.worst_trading_episode_end, start + timedelta(days=10))
        self.assertTrue(res.passed)

    def test_calendar_and_trading_maxima_tracked_independently_across_episodes(self):
        # Regression for QA F1:
        # Episode 1: 177 calendar days, 127 trading days (exceeds 126 trading-day limit)
        # Episode 2: 180 calendar days, 105 trading days (longer calendar, within both limits)
        ep1_peak = date(2025, 1, 2)
        ep1_end = ep1_peak + timedelta(days=177)
        series = [(ep1_peak, Decimal('0.10'))]
        # 126 underwater trading days + 1 recovery day = 127 trading days spanning 177 calendar days
        for step in range(1, 127):
            day = ep1_peak + timedelta(days=step)
            series.append((day, Decimal('-0.05') if step == 1 else Decimal('0')))
        series.append((ep1_end, Decimal('0.10')))  # recovers on day +177 -> (177 cal, 127 trd)

        ep2_peak = ep1_end + timedelta(days=5)
        ep2_end = ep2_peak + timedelta(days=180)
        series.append((ep2_peak, Decimal('0.05')))
        # 104 underwater trading days + 1 recovery day = 105 trading days spanning 180 calendar days
        for step in range(1, 105):
            day = ep2_peak + timedelta(days=step)
            series.append((day, Decimal('-0.05') if step == 1 else Decimal('0')))
        series.append((ep2_end, Decimal('0.10')))  # recovers on day +180 -> (180 cal, 105 trd)

        res = max_drawdown_recovery(series, max_calendar_days=183, max_trading_days=126)
        self.assertEqual(res.max_recovery_calendar_days, 180)
        self.assertEqual(res.max_recovery_trading_days, 127)
        self.assertEqual(res.worst_calendar_episode_start, ep2_peak)
        self.assertEqual(res.worst_calendar_episode_end, ep2_end)
        self.assertEqual(res.worst_trading_episode_start, ep1_peak)
        self.assertEqual(res.worst_trading_episode_end, ep1_end)
        self.assertFalse(res.passed)

    def test_unrecovered_long_drawdown_fails_threshold(self):
        start = date(2025, 1, 2)
        series = [
            (start, Decimal('0.05')),
            (start + timedelta(days=1), Decimal('-0.15')),
            (start + timedelta(days=200), Decimal('0.01')),
        ]
        res = max_drawdown_recovery(series, max_calendar_days=183, max_trading_days=126)
        self.assertTrue(res.unrecovered_at_end)
        self.assertEqual(res.max_recovery_calendar_days, 200)
        self.assertFalse(res.passed)

    def test_immediate_day1_drawdown_counts_from_initial_equity(self):
        d0, d1 = date(2025, 1, 2), date(2025, 1, 3)
        res = max_drawdown_recovery([(d0, Decimal('-0.05')), (d1, Decimal('0.06'))])
        self.assertEqual(res.max_drawdown_pct, Decimal('0.050000000000'))
        self.assertEqual(res.max_recovery_calendar_days, 1)
        self.assertEqual(res.max_recovery_trading_days, 2)
        self.assertFalse(res.unrecovered_at_end)

    def test_non_monotonic_or_below_minus_one_rejected(self):
        d0 = date(2025, 1, 2)
        with self.assertRaises(ValidationError):
            max_drawdown_recovery([(d0, Decimal('0.01')), (d0, Decimal('0.01'))])
        with self.assertRaises(ValidationError):
            max_drawdown_recovery([(d0, Decimal('-1.01'))])


class TopTradesAndCostStressTests(unittest.TestCase):
    def test_exclude_top_5_trades_passes_for_broad_edge_and_fails_for_lottery(self):
        broad = [Decimal('500')] * 15 + [Decimal('-300')] * 5
        res_broad = exclude_top_trades_check(broad, top_k=5)
        self.assertTrue(res_broad.passed)
        self.assertEqual(res_broad.remaining_net_pnl, Decimal('3500'))
        self.assertGreater(res_broad.remaining_profit_factor, Decimal('3'))

        lottery = [Decimal('50000')] * 2 + [Decimal('-1000')] * 10
        res_lottery = exclude_top_trades_check(lottery, top_k=5)
        self.assertFalse(res_lottery.passed)
        self.assertLess(res_lottery.remaining_net_pnl, Decimal('0'))

        too_few = [Decimal('1000')] * 5
        res_few = exclude_top_trades_check(too_few, top_k=5)
        self.assertFalse(res_few.passed)
        self.assertEqual(res_few.remaining_profit_factor_reason, 'no_remaining_trades')

    def test_scale_fee_schedule_doubles_every_friction_field(self):
        base = FeeSchedule.taiwan(discount=Decimal('1'), minimum_fee=Decimal('20'), futures_fee_per_contract=Decimal('50'), slippage_ticks=1)
        doubled = scale_fee_schedule(base, multiplier=2)
        self.assertNotEqual(doubled.version, base.version)
        self.assertEqual(doubled.buy_rate, base.buy_rate * 2)
        self.assertEqual(doubled.sell_rate, base.sell_rate * 2)
        self.assertEqual(doubled.sell_tax_rate, base.sell_tax_rate * 2)
        self.assertEqual(doubled.minimum_fee, Decimal('40'))
        self.assertEqual(doubled.futures_fee_per_contract, Decimal('100'))
        self.assertEqual(doubled.futures_tax_rate, Decimal('0.00004'))
        self.assertEqual(doubled.slippage_ticks, 2)

        stress_ok = evaluate_cost_stress(Decimal('100000'), Decimal('40000'))
        self.assertTrue(stress_ok.passed)
        self.assertEqual(stress_ok.retention_ratio, Decimal('0.400000000000'))

        stress_fail = evaluate_cost_stress(Decimal('100000'), Decimal('-5000'))
        self.assertFalse(stress_fail.passed)


class PlateauAndWindowStabilityTests(unittest.TestCase):
    def test_plateau_passes_on_flat_region_and_fails_on_spike(self):
        def smooth_eval(params):
            dist = abs(params['lookback'] - 20) + abs(float(params['stop_pct']) - 0.02) * 100
            pnl = Decimal('100000') - Decimal(str(round(dist * 3000, 2)))
            return PlateauPointMetric(net_pnl=pnl, profit_factor=Decimal('1.5'))

        ok = parameter_plateau_scan(
            {'lookback': 20, 'stop_pct': Decimal('0.02')},
            smooth_eval,
            int_bounds={'lookback': (2, 100)},
            decimal_bounds={'stop_pct': (Decimal('0.005'), Decimal('0.10'))},
        )
        self.assertTrue(ok.passed)
        self.assertFalse(ok.has_cliff)
        self.assertEqual(ok.total_neighbors, 8)
        self.assertEqual(ok.passing_neighbors, 8)

        def spike_eval(params):
            if params['lookback'] == 20:
                return PlateauPointMetric(net_pnl=Decimal('100000'), profit_factor=Decimal('2.0'))
            return PlateauPointMetric(net_pnl=Decimal('10000'), profit_factor=Decimal('1.05'))

        bad = parameter_plateau_scan({'lookback': 20}, spike_eval)
        self.assertFalse(bad.passed)
        self.assertTrue(bad.has_cliff)
        self.assertEqual(bad.passing_neighbors, 0)

    def test_small_integer_parameter_still_perturbs_by_at_least_one(self):
        seen = []

        def recorder(params):
            seen.append(params['fast'])
            return PlateauPointMetric(net_pnl=Decimal('50000'), profit_factor=Decimal('1.4'))

        res = parameter_plateau_scan({'fast': 3}, recorder, int_bounds={'fast': (1, 10)})
        self.assertTrue(res.passed)
        self.assertEqual(sorted(set(seen)), [2, 3, 4])

    def test_walk_forward_window_stability_exact_two_thirds_boundary(self):
        # 4/6 == 2/3 -> PASS; 4/7 < 2/3 -> FAIL; 5/7 > 2/3 -> PASS; 3/4 > 2/3 -> PASS
        self.assertTrue(walk_forward_window_stability([10, 20, 30, 40, -5, -1]).passed)
        self.assertFalse(walk_forward_window_stability([10, 20, 30, 40, -5, -1, -2]).passed)
        self.assertTrue(walk_forward_window_stability([10, 20, 30, 40, 50, -1, -2]).passed)
        self.assertTrue(walk_forward_window_stability([10, 20, 30, -5]).passed)
        self.assertFalse(walk_forward_window_stability([10, 20, -1, -5]).passed)


if __name__ == '__main__':
    unittest.main()
