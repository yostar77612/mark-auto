"""Synthetic-data unit tests for PR-4: multi-stock daily portfolio engine & read-only official daily adapter."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

from quantlab.research_core.domain.validation_metrics import scale_fee_schedule
from quantlab.trading.adapters.shioaji.stock_grid import COMMON_STOCK_BANDS
from quantlab.trading.adapters.storage.readonly_official_daily import ReadOnlyOfficialDailySnapshot
from quantlab.trading.application.contracts import StrategyForm
from quantlab.trading.application.state import StrategyRecord
from quantlab.trading.application.stock_daily_portfolio import (
    PRODUCER,
    research_stock_daily_portfolio,
)
from quantlab.trading.domain.models import Environment, HoldingKind, HoldingPolicy, Market, Side
from quantlab.trading.domain.stock_daily_portfolio import (
    COMMON_STOCK_PRICE_BANDS,
    StockDailyPortfolioSettings,
    StockDailySeries,
    StockEntitlementFacts,
    common_stock_fee_schedule,
    common_stock_spec,
    is_locked_limit_down,
    risk_sized_stock_lots,
    stock_limit_prices,
)
from quantlab.trading.domain.stock_history import CashDividendAction, CorporateAction, DailyStockBar
from quantlab.trading.domain.strategy import Rule, StrategyDefinition, StrategyParameters
from quantlab.trading.domain.validation import DomainError

TAIPEI = ZoneInfo('Asia/Taipei')
DIGEST_A = 'a' * 64
DIGEST_B = 'b' * 64


def _trading_days(start: date, count: int) -> tuple[date, ...]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return tuple(days)


def _make_bar(
    instrument_id: str,
    trade_day: date,
    open_p: str,
    high_p: str,
    low_p: str,
    close_p: str,
    volume: int = 500_000,
    digest: str = DIGEST_A,
) -> DailyStockBar:
    return DailyStockBar(
        instrument_id=instrument_id,
        trade_date=trade_day,
        open=Decimal(open_p),
        high=Decimal(high_p),
        low=Decimal(low_p),
        close=Decimal(close_p),
        volume=volume,
        source_digest=digest,
    )


def _make_strategy(
    *,
    strategy_id: str = 'strat-a-test',
    rule_kind: str = 'MA_CROSS',
    holding_kind: HoldingKind = HoldingKind.SWING,
    min_days: int = 3,
    max_days: int = 10,
    stop_fraction: Decimal = Decimal('0.05'),
    definition: StrategyDefinition | None = None,
) -> StrategyRecord:
    policy = HoldingPolicy(holding_kind, min_days, max_days)
    form = StrategyForm(
        name=strategy_id,
        market=Market.STOCK,
        holding_kind=holding_kind,
        min_days=min_days,
        max_days=max_days,
        direction=Side.BUY,
        instrument_id='TWSE:2330',
        account_ref='research-stock',
        environment=Environment.LOCAL,
        allocation=Decimal('1000000'),
        risk_fraction=Decimal('0.01'),
        rule_kind=rule_kind,
    )
    params = StrategyParameters(
        bar_interval='1d',
        stop_fraction=stop_fraction,
        entry_amount=Decimal('200000'),
    )
    return StrategyRecord(
        strategy_id=strategy_id,
        version=1,
        form=form,
        policy=policy,
        definition=definition,
        parameters=params,
    )


class TestStockDailyPortfolioDomain(unittest.TestCase):
    def test_common_stock_price_bands_match_shioaji_grid(self) -> None:
        self.assertEqual(COMMON_STOCK_PRICE_BANDS, COMMON_STOCK_BANDS)
        spec = common_stock_spec('TWSE:2330', effective_at=datetime(2025, 1, 2, 9, 0, tzinfo=TAIPEI))
        self.assertEqual(spec.lot_size, 1000)
        self.assertEqual(spec.tick_for(Decimal('9.5')), Decimal('0.01'))
        self.assertEqual(spec.tick_for(Decimal('25')), Decimal('0.05'))
        self.assertEqual(spec.tick_for(Decimal('80')), Decimal('0.1'))
        self.assertEqual(spec.tick_for(Decimal('250')), Decimal('0.5'))
        self.assertEqual(spec.tick_for(Decimal('750')), Decimal('1'))
        self.assertEqual(spec.tick_for(Decimal('1200')), Decimal('5'))

    def test_common_stock_fee_schedule_and_cost_stress(self) -> None:
        spec = common_stock_spec('TWSE:2330', effective_at=datetime(2025, 1, 2, 9, 0, tzinfo=TAIPEI))
        fees = common_stock_fee_schedule()
        # Small notional triggers 20 TWD minimum fee on buy.
        small_buy_fee = fees.transaction(spec, Side.BUY, Decimal('10'), 1000)
        self.assertEqual(small_buy_fee, Decimal('20'))
        # 100,000 TWD buy -> 142.5 TWD rounded to 143 TWD fee; sell -> 143 + 300 tax = 443 TWD.
        buy_fee = fees.transaction(spec, Side.BUY, Decimal('100'), 1000)
        sell_fee = fees.transaction(spec, Side.SELL, Decimal('100'), 1000)
        self.assertEqual(buy_fee, Decimal('143'))
        self.assertEqual(sell_fee, Decimal('443'))
        # 2x cost stress via merged validation_metrics helper doubles commissions/slippage cleanly.
        stressed = scale_fee_schedule(fees, multiplier=2)
        self.assertEqual(stressed.slippage_ticks, 2)
        self.assertEqual(stressed.transaction(spec, Side.BUY, Decimal('10'), 1000), Decimal('40'))

    def test_risk_sized_stock_lots_enforces_all_caps(self) -> None:
        spec = common_stock_spec('TWSE:2330', effective_at=datetime(2025, 1, 2, 9, 0, tzinfo=TAIPEI))
        fees = common_stock_fee_schedule()
        equity = Decimal('1000000')

        # 1. Single-stock 20% cap binds before 1% risk cap when stop is tight (50 TWD, 2% stop).
        shares, risk = risk_sized_stock_lots(
            spec,
            fees,
            entry_price=Decimal('50'),
            stop_price=Decimal('49'),
            equity=equity,
            available_cash=equity,
            current_open_heat=Decimal('0'),
            risk_fraction=Decimal('0.01'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
        )
        # 4 lots = 200,000 principal + 285 fee > 200,000 -> floors to 3 lots (3,000 shares).
        self.assertEqual(shares, 3000)
        self.assertLessEqual(Decimal('50') * shares + fees.transaction(spec, Side.BUY, Decimal('50'), shares), Decimal('200000'))
        self.assertLessEqual(risk, Decimal('10000'))

        # 2. Single-trade 1% risk cap binds when stop is wider (50 TWD, 10% stop -> ~5,221/lot).
        shares_wide, risk_wide = risk_sized_stock_lots(
            spec,
            fees,
            entry_price=Decimal('50'),
            stop_price=Decimal('45'),
            equity=equity,
            available_cash=equity,
            current_open_heat=Decimal('0'),
            risk_fraction=Decimal('0.01'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
        )
        self.assertEqual(shares_wide, 1000)
        self.assertLessEqual(risk_wide, Decimal('10000'))

        # 3. Remaining 8% portfolio heat cap binds when 75,000 TWD heat is already open.
        shares_heat, risk_heat = risk_sized_stock_lots(
            spec,
            fees,
            entry_price=Decimal('50'),
            stop_price=Decimal('45'),
            equity=equity,
            available_cash=equity,
            current_open_heat=Decimal('75000'),
            risk_fraction=Decimal('0.01'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
        )
        self.assertEqual(shares_heat, 0)
        self.assertEqual(risk_heat, Decimal('0'))

        # 4. Cash utilization / no-leverage cap binds when cash is depleted.
        shares_cash, _ = risk_sized_stock_lots(
            spec,
            fees,
            entry_price=Decimal('50'),
            stop_price=Decimal('49'),
            equity=equity,
            available_cash=Decimal('40000'),
            current_open_heat=Decimal('0'),
            risk_fraction=Decimal('0.01'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
        )
        self.assertEqual(shares_cash, 0)

    def test_settings_validate_category_a_and_b_bounds(self) -> None:
        a_ok = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=10, holding_category='A')
        b_ok = StockDailyPortfolioSettings(min_holding_days=20, max_holding_days=65, holding_category='B')
        self.assertEqual(a_ok.holding_category, 'A')
        self.assertEqual(b_ok.holding_category, 'B')
        with self.assertRaises(DomainError):
            StockDailyPortfolioSettings(min_holding_days=2, max_holding_days=10, holding_category='A')
        with self.assertRaises(DomainError):
            StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=15, holding_category='A')
        with self.assertRaises(DomainError):
            StockDailyPortfolioSettings(min_holding_days=10, max_holding_days=60, holding_category='B')
        with self.assertRaises(DomainError):
            StockDailyPortfolioSettings(entitlement_mode='INVALID')
        with self.assertRaises(DomainError):
            StockDailyPortfolioSettings(respect_price_limits='yes')  # type: ignore[arg-type]

    def test_stock_limit_prices_tick_rounding_across_bands(self) -> None:
        spec = common_stock_spec('TWSE:2330', effective_at=datetime(2025, 1, 2, 9, 0, tzinfo=TAIPEI))
        # Exact boundary: 100 -> +10% = 110.0, -10% = 90.0.
        self.assertEqual(stock_limit_prices(spec, Decimal('100')), (Decimal('110.0'), Decimal('90.0')))
        # Inward tick rounding: 99 * 1.10 = 108.9 -> floor to 0.5 tick = 108.5; 99 * 0.90 = 89.1 (exact 0.1 tick).
        self.assertEqual(stock_limit_prices(spec, Decimal('99')), (Decimal('108.5'), Decimal('89.1')))
        # 113 * 1.10 = 124.3 -> floor 124.0; 113 * 0.90 = 101.7 -> ceil 102.0.
        self.assertEqual(stock_limit_prices(spec, Decimal('113')), (Decimal('124.0'), Decimal('102.0')))
        bar_locked = _make_bar('TWSE:2330', date(2025, 1, 3), '90', '90', '90', '90')
        bar_opened = _make_bar('TWSE:2330', date(2025, 1, 3), '90', '92', '90', '91')
        self.assertTrue(is_locked_limit_down(bar_locked, Decimal('90.0')))
        self.assertFalse(is_locked_limit_down(bar_opened, Decimal('90.0')))


class TestStockDailyPortfolioEngine(unittest.TestCase):
    def test_causal_adjusted_signals_prevent_ex_dividend_whipsaw_and_no_lookahead(self) -> None:
        days = _trading_days(date(2025, 3, 3), 18)
        inst = 'TWSE:2330'
        # Flat at 100 for days 0..4, rises to 105 on day 5 (MA_CROSS entry triggers on day 6 open).
        # Day 8 is ex-dividend: 10 TWD cash dividend -> raw price drops from 106 to 96,
        # while backward-adjusted price stays flat/rising so MA_CROSS does NOT falsely exit!
        ex_day = days[8]
        raw_closes = [
            '100',
            '100',
            '100',
            '100',
            '100',  # 0..4
            '105',
            '105',
            '106',  # 5..7 (entry day 6 open at 105)
            '96',
            '97',
            '98',
            '99',
            '100',  # 8..12 (ex-div 10 TWD on day 8)
            '101',
            '102',
            '103',
            '104',
            '105',  # 13..17
        ]
        bars = tuple(_make_bar(inst, d, c, c, c, c) for d, c in zip(days, raw_closes))
        ev = CashDividendAction(
            instrument_id=inst,
            ex_date=ex_day,
            previous_close=Decimal('106'),
            reference_price=Decimal('96'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('10'),
            payment_date=days[12],
        )
        series = StockDailySeries(instrument_id=inst, bars=bars, events=(ev,))
        fees = common_stock_fee_schedule(slippage_ticks=1)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(
            min_holding_days=3,
            max_holding_days=6,
            protective_stop_pct=Decimal('0.05'),
            holding_category='A',
        )

        res = research_stock_daily_portfolio(strat, (series,), fees, settings=settings)
        self.assertEqual(res.producer, PRODUCER)
        self.assertGreaterEqual(len(res.trades), 1)
        first = res.trades[0]
        self.assertEqual(first.entry_date, days[6])
        # Fill uses RAW day-6 open (105) + 1 tick (0.5) = 105.5.
        self.assertEqual(first.entry_price, Decimal('105.5'))
        # Must NOT have stopped out or rule-exited on ex-date (day 8) or day 9; holds until max_days (day 12).
        self.assertEqual(first.exit_date, days[12])
        self.assertEqual(first.exit_reason, 'max_days')
        self.assertEqual(first.holding_trading_days, 6)
        self.assertEqual(first.cash_dividends, Decimal('10') * first.entry_shares)

        # Exact penny reconciliation across all trades when close_open_at_end=True.
        self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))
        self.assertEqual(res.final_equity, settings.initial_cash + res.net_pnl)

        # Strict no-lookahead check: crash bars & add bogus future event after day 12; first trade is byte-identical!
        mutated_bars = list(bars[:13]) + [_make_bar(inst, d, '10', '10', '10', '10') for d in days[13:]]
        future_ev = CorporateAction(inst, days[15], Decimal('10'), Decimal('5'), DIGEST_B, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U')
        mutated_series = StockDailySeries(instrument_id=inst, bars=tuple(mutated_bars), events=(ev, future_ev))
        res_mut = research_stock_daily_portfolio(strat, (mutated_series,), fees, settings=settings)
        self.assertEqual(res_mut.trades[0], first)

    def test_cash_dividend_delayed_receivable_accrual_and_nav_continuity(self) -> None:
        days = _trading_days(date(2025, 4, 1), 15)
        inst = 'TWSE:2317'
        ex_day = days[8]
        pay_day = days[12]
        # Enter on day 6 at 100; day 7 close 100; day 8 ex-div 10 TWD -> price drops to 90.
        raw_closes = ['95', '95', '95', '95', '95', '100', '100', '100', '90', '90', '90', '90', '90', '90', '90']
        bars = tuple(_make_bar(inst, d, c, c, c, c) for d, c in zip(days, raw_closes))
        ev = CashDividendAction(
            instrument_id=inst,
            ex_date=ex_day,
            previous_close=Decimal('100'),
            reference_price=Decimal('90'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('10'),
            payment_date=pay_day,
        )
        series = StockDailySeries(instrument_id=inst, bars=bars, events=(ev,))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=8, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(
            min_holding_days=3,
            max_holding_days=8,
            protective_stop_pct=Decimal('0.05'),
            holding_category='A',
        )

        res = research_stock_daily_portfolio(strat, (series,), fees, settings=settings)
        ret_by_day = dict(res.daily_returns)
        # On ex_date (day 8), raw price drops -10% but 10 TWD/share receivable accrues -> EXACT 0.00% daily return!
        self.assertEqual(ret_by_day[ex_day], Decimal('0'))
        # On pay_date (day 12), receivable converts to cash -> ALSO EXACT 0.00% daily return!
        self.assertEqual(ret_by_day[pay_day], Decimal('0'))
        # By end of period (day 14 >= pay_day), receivable has settled into cash.
        self.assertEqual(res.final_receivables, Decimal('0'))
        self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))
        self.assertEqual(res.final_equity, settings.initial_cash + res.net_pnl)

        # If period ends BEFORE payment_date (day 10), receivable remains in final_receivables and NAV still reconciles!
        short_series = StockDailySeries(instrument_id=inst, bars=bars[:11], events=(ev,))
        res_short = research_stock_daily_portfolio(strat, (short_series,), fees, settings=settings)
        self.assertEqual(res_short.final_receivables, Decimal('10') * res_short.trades[0].entry_shares)
        self.assertEqual(res_short.final_equity, res_short.final_cash + res_short.final_receivables)
        self.assertEqual(res_short.net_pnl, sum((t.net_pnl for t in res_short.trades), Decimal('0')))

    def test_stock_dividend_bonus_shares_and_stop_adjustment(self) -> None:
        days = _trading_days(date(2025, 5, 5), 14)
        inst = 'TPEX:6488'
        ex_day = days[8]
        # 10% stock dividend (100 bonus shares per 1,000): pre-ex close 110 -> post-ex reference 100.
        raw_closes = ['100', '100', '100', '100', '100', '110', '110', '110', '100', '100', '100', '100', '100', '100']
        bars = tuple(_make_bar(inst, d, c, c, c, c) for d, c in zip(days, raw_closes))
        ev = CorporateAction(inst, ex_day, Decimal('110'), Decimal('100'), DIGEST_A, 'https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ')
        fact = StockEntitlementFacts(
            instrument_id=inst,
            ex_date=ex_day,
            cash_dividend_per_share=Decimal('0'),
            stock_dividend_ratio=Decimal('0.10'),
        )
        series = StockDailySeries(instrument_id=inst, bars=bars, events=(ev,), entitlements=(fact,))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(
            min_holding_days=3,
            max_holding_days=6,
            protective_stop_pct=Decimal('0.05'),
            holding_category='A',
        )

        res = research_stock_daily_portfolio(strat, (series,), fees, settings=settings)
        self.assertEqual(res.stock_dividend_events, 1)
        self.assertEqual(res.inferred_entitlement_events, 0)
        self.assertEqual(len(res.trades), 1)
        tr = res.trades[0]
        # Entered 1 lot (1,000 shares) at 110 -> received 100 bonus shares -> exited 1,100 shares at 100.
        self.assertEqual(tr.entry_shares, 1000)
        self.assertEqual(tr.exit_shares, 1100)
        self.assertEqual(tr.gross_price_pnl, Decimal('0'))
        self.assertEqual(tr.exit_reason, 'max_days')
        # Ex-date daily return is strictly 0 (1,000 * 110 == 1,100 * 100) and stop was NOT falsely triggered!
        self.assertEqual(dict(res.daily_returns)[ex_day], Decimal('0'))
        self.assertEqual(res.net_pnl, tr.net_pnl)

    def test_ratio_fallback_and_strict_entitlement_modes(self) -> None:
        days = _trading_days(date(2025, 6, 2), 13)
        inst = 'TWSE:2454'
        ex_day = days[8]
        raw_closes = ['90', '90', '90', '90', '90', '100', '100', '100', '95', '95', '95', '95', '95']
        bars = tuple(_make_bar(inst, d, c, c, c, c) for d, c in zip(days, raw_closes))
        plain_ev = CorporateAction(inst, ex_day, Decimal('100'), Decimal('95'), DIGEST_A, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U')
        series = StockDailySeries(instrument_id=inst, bars=bars, events=(plain_ev,))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))

        # Default EXACT_OR_RATIO mode handles plain CorporateAction without raising stock_entitlement_unknown.
        res = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, entitlement_mode='EXACT_OR_RATIO'),
        )
        self.assertEqual(res.inferred_entitlement_events, 1)
        self.assertEqual(dict(res.daily_returns)[ex_day], Decimal('0'))
        self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))

        # STRICT_EXPLICIT_ONLY raises stock_entitlement_unknown when explicit facts are absent.
        with self.assertRaises(DomainError) as ctx:
            research_stock_daily_portfolio(
                strat,
                (series,),
                fees,
                settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, entitlement_mode='STRICT_EXPLICIT_ONLY'),
            )
        self.assertEqual(ctx.exception.code, 'stock_entitlement_unknown')

        # Capital reduction / reverse split (reference_price > previous_close):
        # - STRICT_EXPLICIT_ONLY still raises stock_entitlement_unknown.
        rev_ev = CorporateAction(inst, ex_day, Decimal('100'), Decimal('125'), DIGEST_B, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U')
        rev_bars = tuple(
            _make_bar(inst, d, '125' if i >= 8 else c, '125' if i >= 8 else c, '125' if i >= 8 else c, '125' if i >= 8 else c)
            for i, (d, c) in enumerate(zip(days, raw_closes))
        )
        rev_series = StockDailySeries(instrument_id=inst, bars=rev_bars, events=(rev_ev,))
        with self.assertRaises(DomainError) as ctx2:
            research_stock_daily_portfolio(
                strat,
                (rev_series,),
                fees,
                settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, entitlement_mode='STRICT_EXPLICIT_ONLY'),
            )
        self.assertEqual(ctx2.exception.code, 'stock_entitlement_unknown')

    def test_inferred_capital_reduction_consolidates_shares_and_adjusts_stop(self) -> None:
        days = _trading_days(date(2025, 6, 9), 15)
        inst = 'TWSE:2409'
        ex_day = days[8]
        # Enter on day 6 at 10 (stop 5% -> 9.5); day 8 capital reduction: previous_close=10 -> reference_price=25 (2.5:1 consolidation).
        # 1,000 shares -> 400 shares; stop reference scales 2.5x to 25 (stop_level = 23.75).
        # On day 9 price drops to 23.5 -> MUST trigger the adjusted stop!
        bars = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars.append(_make_bar(inst, d, '9.5', '9.5', '9.5', '9.5'))
            elif idx < 8:
                bars.append(_make_bar(inst, d, '10', '10', '10', '10'))
            elif idx == 8:
                bars.append(_make_bar(inst, d, '25', '25', '25', '25'))
            elif idx == 9:
                bars.append(_make_bar(inst, d, '24', '24.5', '23.5', '24'))
            else:
                bars.append(_make_bar(inst, d, '24', '24', '24', '24'))
        ev = CorporateAction(inst, ex_day, Decimal('10'), Decimal('25'), DIGEST_A, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U')
        series = StockDailySeries(instrument_id=inst, bars=tuple(bars), events=(ev,))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(
            min_holding_days=3,
            max_holding_days=6,
            protective_stop_pct=Decimal('0.05'),
            entitlement_mode='EXACT_OR_RATIO',
            holding_category='A',
        )

        res = research_stock_daily_portfolio(strat, (series,), fees, settings=settings)
        self.assertEqual(res.inferred_entitlement_events, 1)
        # Value preserved on ex_date: old_shares * 10 == new_shares * 25 -> exact 0% daily return!
        self.assertEqual(dict(res.daily_returns)[ex_day], Decimal('0'))
        first = res.trades[0]
        self.assertEqual(first.exit_date, days[9])
        self.assertEqual(first.exit_reason, 'stop')
        self.assertEqual(first.exit_shares * 5, first.entry_shares * 2)  # exact 2/5 consolidation
        self.assertEqual(first.exit_price, Decimal('23.75'))
        self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))

        # Non-exact ratio (10 -> 15 => odd-lot share count rounded) also runs cleanly without raising and reconciles.
        odd_bars = tuple(
            _make_bar(
                inst,
                d,
                '15' if i >= 8 else ('9.5' if i < 5 else '10'),
                '15' if i >= 8 else ('9.5' if i < 5 else '10'),
                '15' if i >= 8 else ('9.5' if i < 5 else '10'),
                '15' if i >= 8 else ('9.5' if i < 5 else '10'),
            )
            for i, d in enumerate(days)
        )
        odd_ev = CorporateAction(inst, ex_day, Decimal('10'), Decimal('15'), DIGEST_B, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U')
        odd_res = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(instrument_id=inst, bars=odd_bars, events=(odd_ev,)),),
            fees,
            settings=settings,
        )
        self.assertEqual(odd_res.inferred_entitlement_events, 1)
        self.assertNotEqual(odd_res.trades[0].exit_shares % 1000, 0)
        self.assertEqual(odd_res.net_pnl, sum((t.net_pnl for t in odd_res.trades), Decimal('0')))

    def test_limit_up_open_blocks_entry_and_ex_date_uses_reference_price(self) -> None:
        days = _trading_days(date(2025, 10, 1), 14)
        inst = 'TWSE:2603'
        # Day 5 closes at 100 (triggers MA_CROSS entry for day 6).
        # Day 6 opens at 110 (exact +10% limit-up!) -> blocked when respect_price_limits=True!
        # Days 7..13 drop to 90 so no subsequent MA_CROSS entry triggers.
        bars = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars.append(_make_bar(inst, d, '95', '95', '95', '95'))
            elif idx == 5:
                bars.append(_make_bar(inst, d, '100', '100', '100', '100'))
            elif idx == 6:
                bars.append(_make_bar(inst, d, '110', '110', '108', '108'))
            else:
                bars.append(_make_bar(inst, d, '90', '90', '90', '90'))
        series = StockDailySeries(instrument_id=inst, bars=tuple(bars))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))

        res_strict = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, respect_price_limits=True, holding_category='A'),
        )
        self.assertEqual(res_strict.limit_blocked_entries, 1)
        self.assertEqual(res_strict.rejected_entries, 1)
        self.assertTrue(all(t.entry_date != days[6] for t in res_strict.trades))

        res_off = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, respect_price_limits=False, holding_category='A'),
        )
        self.assertEqual(len(res_off.trades), 1)
        self.assertEqual(res_off.trades[0].entry_date, days[6])
        self.assertEqual(res_off.trades[0].entry_price, Decimal('110'))

        # On ex_date (day 6), previous_close=100, reference_price=90 -> limit-up is 99 (NOT 110)!
        # Opening at 99 on ex_date must be blocked under respect_price_limits=True!
        ex_bars = list(bars)
        ex_bars[6] = _make_bar(inst, days[6], '99', '99', '90', '90')
        ex_ev = CashDividendAction(
            inst, days[6], Decimal('100'), Decimal('90'), DIGEST_A, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U', Decimal('10'), days[10]
        )
        res_ex = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(instrument_id=inst, bars=tuple(ex_bars), events=(ex_ev,)),),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, respect_price_limits=True, holding_category='A'),
        )
        self.assertEqual(res_ex.limit_blocked_entries, 1)
        self.assertTrue(all(t.entry_date != days[6] for t in res_ex.trades))

    def test_all_day_locked_limit_down_defers_stop_and_max_days_exit_until_tradable_open(self) -> None:
        days = _trading_days(date(2025, 10, 20), 14)
        inst = 'TWSE:2882'
        # Enters day 6 at 100 (stop 95).
        # Day 7: all-day locked limit-down at 90 (90/90/90/90) -> stop MUST defer!
        # Day 8: all-day locked limit-down again at 81 (81/81/81/81) -> MUST defer again!
        # Day 9: opens at 76, high 78, low 75, close 77 (tradable!) -> exits at open 76!
        bars = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars.append(_make_bar(inst, d, '95', '95', '95', '95'))
            elif idx in (5, 6):
                bars.append(_make_bar(inst, d, '100', '100', '100', '100'))
            elif idx == 7:
                bars.append(_make_bar(inst, d, '90', '90', '90', '90'))
            elif idx == 8:
                bars.append(_make_bar(inst, d, '81', '81', '81', '81'))
            elif idx == 9:
                bars.append(_make_bar(inst, d, '76', '78', '75', '77'))
            else:
                bars.append(_make_bar(inst, d, '75', '75', '75', '75'))
        series = StockDailySeries(instrument_id=inst, bars=tuple(bars))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))

        res_lim = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, respect_price_limits=True, holding_category='A'),
        )
        self.assertEqual(len(res_lim.trades), 1)
        tr = res_lim.trades[0]
        self.assertEqual(tr.exit_date, days[9])
        self.assertEqual(tr.exit_price, Decimal('76'))
        self.assertEqual(tr.exit_reason, 'stop')
        self.assertEqual(res_lim.limit_deferred_exits, 2)
        self.assertEqual(res_lim.net_pnl, tr.net_pnl)

        # Contrast with respect_price_limits=False: unrealistically fills stop at 90 on day 7!
        res_off = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, respect_price_limits=False, holding_category='A'),
        )
        self.assertEqual(res_off.trades[0].exit_date, days[7])
        self.assertEqual(res_off.trades[0].exit_price, Decimal('90'))
        self.assertLess(res_lim.net_pnl, res_off.net_pnl)

        # Also verify non-stop max_days exit defers on all-day locked limit-down (40 TWD stock with 15% stop=34 -> 6,000 risk <= 10,000).
        bars_max_lock = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars_max_lock.append(_make_bar(inst, d, '38', '38', '38', '38'))
            elif idx < 9:
                bars_max_lock.append(_make_bar(inst, d, '40', '40', '40', '40'))
            elif idx == 9:
                # Day 9 = entry day 6 + 3 = max_days=3; all-day locked limit-down at 36 (40*0.90) -> MUST defer!
                bars_max_lock.append(_make_bar(inst, d, '36', '36', '36', '36'))
            elif idx == 10:
                bars_max_lock.append(_make_bar(inst, d, '35', '35.5', '34.5', '35'))
            else:
                bars_max_lock.append(_make_bar(inst, d, '35', '35', '35', '35'))
        strat_wide = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=3, stop_fraction=Decimal('0.15'))
        res_max_lock = research_stock_daily_portfolio(
            strat_wide,
            (StockDailySeries(instrument_id=inst, bars=tuple(bars_max_lock)),),
            fees,
            settings=StockDailyPortfolioSettings(
                min_holding_days=3,
                max_holding_days=3,
                protective_stop_pct=Decimal('0.15'),
                respect_price_limits=True,
                holding_category='A',
            ),
        )
        self.assertEqual(res_max_lock.limit_deferred_exits, 1)
        self.assertEqual(res_max_lock.trades[0].exit_date, days[10])
        self.assertEqual(res_max_lock.trades[0].exit_price, Decimal('35'))
        self.assertEqual(res_max_lock.trades[0].exit_reason, 'max_days')

    def test_limit_down_open_that_opens_up_intrabar_exits_at_open(self) -> None:
        days = _trading_days(date(2025, 11, 3), 14)
        inst = 'TWSE:2886'
        # Enters day 6 at 100 (stop 95).
        # Day 7: opens at limit-down 90, but opens up intrabar (high 93, close 92) -> MUST exit on day 7 at open 90!
        bars = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars.append(_make_bar(inst, d, '95', '95', '95', '95'))
            elif idx in (5, 6):
                bars.append(_make_bar(inst, d, '100', '100', '100', '100'))
            elif idx == 7:
                bars.append(_make_bar(inst, d, '90', '93', '90', '92'))
            else:
                bars.append(_make_bar(inst, d, '90', '90', '90', '90'))
        series = StockDailySeries(instrument_id=inst, bars=tuple(bars))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))

        res = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, respect_price_limits=True, holding_category='A'),
        )
        self.assertEqual(len(res.trades), 1)
        tr = res.trades[0]
        self.assertEqual(tr.exit_date, days[7])
        self.assertEqual(tr.exit_price, Decimal('90'))
        self.assertEqual(tr.exit_reason, 'stop')
        self.assertEqual(res.limit_deferred_exits, 0)

        # Also test max_days exit on a day that opens at limit-down (90) and opens up intrabar (high 92): exits at open 90.
        bars_max = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars_max.append(_make_bar(inst, d, '95', '95', '95', '95'))
            elif idx < 9:
                bars_max.append(_make_bar(inst, d, '100', '100', '100', '100'))
            elif idx == 9:
                # Day 9 = entry day 6 + 3 = max_holding_days=3; opens at limit-down 90 and opens up to 92.
                bars_max.append(_make_bar(inst, d, '90', '92', '90', '91'))
            else:
                bars_max.append(_make_bar(inst, d, '90', '90', '90', '90'))
        res_max = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(instrument_id=inst, bars=tuple(bars_max)),),
            fees,
            settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=3, respect_price_limits=True, holding_category='A'),
        )
        self.assertEqual(res_max.trades[0].exit_date, days[9])
        self.assertEqual(res_max.trades[0].exit_price, Decimal('90'))
        self.assertEqual(res_max.trades[0].exit_reason, 'max_days')
        self.assertEqual(res_max.limit_deferred_exits, 0)

    def test_suspension_extends_holding_past_max_days(self) -> None:
        days = _trading_days(date(2025, 7, 1), 15)
        inst_susp = 'TWSE:2303'
        inst_cal = 'TWSE:2330'
        # inst_susp enters on day 6; max_holding_days=4 (normally exits day 10),
        # but inst_susp is suspended on days 9, 10, 11 -> must carry forward and exit on day 12 (holding 6 days)!
        susp_days = [d for idx, d in enumerate(days) if idx not in (9, 10, 11)]
        susp_bars = []
        for d in susp_days:
            c = '50' if d < days[5] else '55'
            susp_bars.append(_make_bar(inst_susp, d, c, c, c, c))
        # Benchmark stock provides complete calendar dates (flat 100 -> never enters MA_CROSS).
        cal_bars = tuple(_make_bar(inst_cal, d, '100', '100', '100', '100') for d in days)
        universe = (
            StockDailySeries(instrument_id=inst_susp, bars=tuple(susp_bars)),
            StockDailySeries(instrument_id=inst_cal, bars=cal_bars),
        )
        fees = common_stock_fee_schedule(slippage_ticks=1)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=4, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=4, holding_category='A')

        res = research_stock_daily_portfolio(strat, universe, fees, settings=settings)
        self.assertEqual(len(res.trades), 1)
        tr = res.trades[0]
        self.assertEqual(tr.instrument_id, inst_susp)
        self.assertEqual(tr.entry_date, days[6])
        self.assertEqual(tr.exit_date, days[12])
        self.assertEqual(tr.exit_reason, 'max_days')
        self.assertEqual(tr.holding_trading_days, 6)
        self.assertEqual(res.trading_days, len(days))
        self.assertEqual(res.net_pnl, tr.net_pnl)

    def test_multi_stock_portfolio_structured_json_caps_and_calendar(self) -> None:
        days = _trading_days(date(2025, 8, 1), 30)
        fees = common_stock_fee_schedule(slippage_ticks=1)
        policy = HoldingPolicy(HoldingKind.POSITION, 20, 65)
        definition = StrategyDefinition(
            strategy_id='strat-b-dip',
            version=1,
            market=Market.STOCK,
            policy=policy,
            bar_interval='1d',
            direction='LONG_ONLY',
            entry=(Rule('return5', 'LT', Decimal('-0.05')),),
            exit=(Rule('return5', 'GT', Decimal('0.10')),),
            cost_version=fees.version,
            risk_ref='portfolio-1pct-heat8pct',
        )
        strat = _make_strategy(
            strategy_id='strat-b-dip',
            rule_kind='STRUCTURED_JSON',
            holding_kind=HoldingKind.POSITION,
            min_days=20,
            max_days=65,
            stop_fraction=Decimal('0.08'),
            definition=definition,
        )
        # 12 stocks all trigger return5 < -5% simultaneously on day 6 -> portfolio caps (8% heat & 100% cash) MUST bind!
        universe = []
        for idx in range(12):
            inst = f'TWSE:{2300 + idx}'
            bars = []
            for d_i, d in enumerate(days):
                if d_i < 5:
                    p = '50'
                elif d_i == 5:
                    p = '45'  # -10% 5-day return -> triggers entry on day 6
                else:
                    p = '47'  # steady recovery
                bars.append(_make_bar(inst, d, p, p, p, p))
            universe.append(StockDailySeries(instrument_id=inst, bars=tuple(bars)))

        settings = StockDailyPortfolioSettings(
            initial_cash=Decimal('1000000'),
            risk_fraction=Decimal('0.01'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
            max_cash_utilization=Decimal('1.00'),
            min_holding_days=20,
            max_holding_days=22,
            protective_stop_pct=Decimal('0.08'),
            holding_category='B',
        )
        res = research_stock_daily_portfolio(strat, tuple(universe), fees, settings=settings)
        self.assertEqual(res.trading_days, len(days))
        self.assertGreater(res.rejected_entries, 0)
        self.assertGreaterEqual(res.final_cash, Decimal('0'))
        # Flat days (days 0..5) must report exact 0 daily return.
        for _, ret in res.daily_returns[:6]:
            self.assertEqual(ret, Decimal('0'))
        # Portfolio heat must never exceed 8% on entry day (day 6).
        self.assertLessEqual(dict(res.daily_portfolio_heat)[days[6]], Decimal('0.08'))
        # Exact reconciliation & determinism.
        self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))
        res2 = research_stock_daily_portfolio(strat, tuple(universe), fees, settings=settings)
        self.assertEqual(res.fingerprint, res2.fingerprint)

    def test_protective_stop_triggers_intrabar_with_gap_down_and_reconciles(self) -> None:
        days = _trading_days(date(2025, 8, 18), 14)
        inst = 'TWSE:2881'
        bars = []
        for idx, d in enumerate(days):
            if idx < 5:
                bars.append(_make_bar(inst, d, '100', '100', '100', '100'))
            elif idx == 5:
                bars.append(_make_bar(inst, d, '105', '105', '105', '105'))
            elif idx == 6:
                # BREAKOUT entry at 105 (stop = 5% -> 99.7 / rounded down 99.7).
                bars.append(_make_bar(inst, d, '105', '106', '104', '105'))
            elif idx == 7:
                # Gap down below stop_level (open 95 < stop 99.7) -> fills at min(open, stop) = 95!
                bars.append(_make_bar(inst, d, '95', '96', '94', '95'))
            else:
                bars.append(_make_bar(inst, d, '95', '95', '95', '95'))
        series = StockDailySeries(instrument_id=inst, bars=tuple(bars))
        fees = common_stock_fee_schedule(slippage_ticks=1)
        strat = _make_strategy(rule_kind='BREAKOUT', min_days=3, max_days=10, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=10, protective_stop_pct=Decimal('0.05'), holding_category='A')

        res = research_stock_daily_portfolio(strat, (series,), fees, settings=settings)
        self.assertEqual(len(res.trades), 1)
        tr = res.trades[0]
        self.assertEqual(tr.exit_date, days[7])
        self.assertEqual(tr.exit_reason, 'stop')
        # Exit ref = min(95, stop) = 95, shifted down by 1 tick (0.1) = 94.9.
        self.assertEqual(tr.exit_price, Decimal('94.9'))
        self.assertEqual(res.net_pnl, tr.net_pnl)


class TestReadOnlyOfficialDailySnapshot(unittest.TestCase):
    def test_readonly_official_daily_snapshot_adapter_and_end_to_end(self) -> None:
        days = _trading_days(date(2025, 9, 1), 15)
        twse_id = 'TWSE:2330'
        twse_ent_id = 'TWSE:2317'
        tpex_id = 'TPEX:6488'
        twse_ex = days[8]
        tpex_ex = days[9]
        ent_pay = days[12]

        twse_payload = json.dumps(
            {
                'stat': 'OK',
                'fields': ['資料日期', '股票代號', '股票名稱', '除權息前收盤價', '除權息參考價', '權值+息值', '權/息'],
                'data': [[f'{twse_ex.year - 1911}年{twse_ex.month:02d}月{twse_ex.day:02d}日', '2330', '台積電', '105.00', '100.00', '5.00', '息']],
            },
            ensure_ascii=False,
        ).encode('utf-8')
        twse_digest = sha256(twse_payload).hexdigest()

        tpex_payload = json.dumps(
            {
                'tables': [
                    {
                        'fields': ['除權息日期', '代號', '名稱', '除權息前收盤價', '除權息參考價', '權值', '息值', '現金股利', '每仟股無償配股'],
                        'data': [
                            [
                                f'{tpex_ex.year - 1911}/{tpex_ex.month:02d}/{tpex_ex.day:02d}',
                                '6488',
                                '環球晶',
                                '110.00',
                                '100.00',
                                '10.00',
                                '0.00',
                                '0.00',
                                '100.00',
                            ]
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ).encode('utf-8')
        tpex_digest = sha256(tpex_payload).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'official.sqlite3'
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                '''
                CREATE TABLE bars_1d (
                    instrument_id TEXT NOT NULL, trade_date TEXT NOT NULL,
                    open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
                    volume INTEGER NOT NULL, source_digest TEXT NOT NULL, source TEXT NOT NULL,
                    PRIMARY KEY(instrument_id, trade_date));
                CREATE TABLE corporate_actions (
                    instrument_id TEXT NOT NULL, ex_date TEXT NOT NULL, previous_close TEXT NOT NULL,
                    reference_price TEXT NOT NULL, source_digest TEXT NOT NULL, source_url TEXT NOT NULL,
                    PRIMARY KEY(instrument_id, ex_date));
                CREATE TABLE stock_cash_entitlements (
                    instrument_id TEXT NOT NULL, ex_date TEXT NOT NULL,
                    cash_per_share TEXT NOT NULL, payment_date TEXT NOT NULL,
                    source_digest TEXT NOT NULL, facts_digest TEXT NOT NULL,
                    PRIMARY KEY(instrument_id, ex_date));
                CREATE TABLE official_stock_payloads (
                    source_url TEXT NOT NULL, digest TEXT NOT NULL, raw BLOB NOT NULL,
                    PRIMARY KEY(source_url, digest));
                '''
            )
            for idx, d in enumerate(days):
                p_twse = '100' if idx < 5 else ('105' if idx < 8 else '100')
                p_tpex = '100' if idx < 5 else ('110' if idx < 9 else '100')
                conn.execute(
                    'INSERT INTO bars_1d VALUES (?,?,?,?,?,?,?,?,?)',
                    (twse_id, d.isoformat(), p_twse, p_twse, p_twse, p_twse, 1_000_000, DIGEST_A, 'OFFICIAL'),
                )
                conn.execute(
                    'INSERT INTO bars_1d VALUES (?,?,?,?,?,?,?,?,?)',
                    (twse_ent_id, d.isoformat(), p_twse, p_twse, p_twse, p_twse, 800_000, DIGEST_A, 'OFFICIAL'),
                )
                conn.execute(
                    'INSERT INTO bars_1d VALUES (?,?,?,?,?,?,?,?,?)',
                    (tpex_id, d.isoformat(), p_tpex, p_tpex, p_tpex, p_tpex, 500_000, DIGEST_B, 'OFFICIAL'),
                )
            conn.execute(
                'INSERT INTO corporate_actions VALUES (?,?,?,?,?,?)',
                (twse_id, twse_ex.isoformat(), '105', '100', twse_digest, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U'),
            )
            conn.execute(
                'INSERT INTO corporate_actions VALUES (?,?,?,?,?,?)',
                (twse_ent_id, twse_ex.isoformat(), '105', '100', DIGEST_A, 'https://www.twse.com.tw/rwd/zh/exRight/TWT49U'),
            )
            conn.execute(
                'INSERT INTO stock_cash_entitlements VALUES (?,?,?,?,?,?)',
                (twse_ent_id, twse_ex.isoformat(), '5.00', ent_pay.isoformat(), DIGEST_A, DIGEST_B),
            )
            conn.execute(
                'INSERT INTO corporate_actions VALUES (?,?,?,?,?,?)',
                (tpex_id, tpex_ex.isoformat(), '110', '100', tpex_digest, 'https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ'),
            )
            conn.execute(
                'INSERT INTO official_stock_payloads VALUES (?,?,?)',
                ('https://www.twse.com.tw/rwd/zh/exRight/TWT49U', twse_digest, twse_payload),
            )
            conn.execute(
                'INSERT INTO official_stock_payloads VALUES (?,?,?)',
                ('https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ', tpex_digest, tpex_payload),
            )
            conn.commit()
            conn.close()

            # Reject relative or nonexistent path.
            with self.assertRaises(DomainError):
                ReadOnlyOfficialDailySnapshot(Path('relative.sqlite3'))
            with self.assertRaises(DomainError):
                ReadOnlyOfficialDailySnapshot(Path(tmp) / 'missing.sqlite3')

            with ReadOnlyOfficialDailySnapshot(db_path) as snap:
                self.assertEqual(snap.instrument_ids(), (tpex_id, twse_ent_id, twse_id))
                self.assertEqual(snap.instrument_ids(prefix='TWSE:'), (twse_ent_id, twse_id))
                # Verify query_only=ON refuses mutations.
                with self.assertRaises(sqlite3.OperationalError):
                    snap._db.execute("DELETE FROM bars_1d")

                s_twse = snap.read_stock_series(twse_id, days[0], days[-1])
                s_ent = snap.read_stock_series(twse_ent_id, days[0], days[-1])
                s_tpex = snap.read_stock_series(tpex_id, days[0], days[-1])

            # Strictly immutable read-only open must NEVER create -wal or -shm sidecar files.
            self.assertFalse(Path(f'{db_path}-wal').exists())
            self.assertFalse(Path(f'{db_path}-shm').exists())

            self.assertEqual(len(s_twse.entitlements), 1)
            self.assertEqual(s_twse.entitlements[0].cash_dividend_per_share, Decimal('5.00'))
            self.assertEqual(s_twse.entitlements[0].stock_dividend_ratio, Decimal('0'))

            self.assertEqual(len(s_ent.events), 1)
            self.assertIsInstance(s_ent.events[0], CashDividendAction)
            self.assertEqual(s_ent.entitlements[0].payment_date, ent_pay)

            self.assertEqual(len(s_tpex.entitlements), 1)
            self.assertEqual(s_tpex.entitlements[0].cash_dividend_per_share, Decimal('0.00'))
            self.assertEqual(s_tpex.entitlements[0].stock_dividend_ratio, Decimal('0.1'))

            # End-to-end portfolio replay directly on snapshot-loaded series.
            fees = common_stock_fee_schedule(slippage_ticks=0)
            strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
            res = research_stock_daily_portfolio(
                strat,
                (s_twse, s_ent, s_tpex),
                fees,
                settings=StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A'),
            )
            self.assertEqual(res.inferred_entitlement_events, 0)
            self.assertEqual(res.stock_dividend_events, 1)
            self.assertGreater(res.total_cash_dividends, Decimal('0'))
            self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))


class TestStockDailyPortfolioWarmup(unittest.TestCase):
    def test_warmup_populates_oos_day1_indicators_matching_continuous_run_with_zero_warmup_trades(self) -> None:
        # Days 0..9: flat at 100, then Day 9 jumps to 106 (closes > SMA5 for the first time at end of Day 9).
        # OOS starts at Day 10:
        # - Without warmup: Day 10 has empty seen_bars -> cannot enter until Day 15+.
        # - With warmup_dates=days[:10]: Day 10 immediately sees the exact same 10-bar history as a continuous
        #   run from Day 0 and triggers MA_CROSS entry on Day 10 open!
        days = _trading_days(date(2025, 4, 1), 18)
        inst = 'TWSE:2330'
        prices = ['100'] * 9 + ['106'] + ['106', '108', '109', '110', '111', '112', '113', '114']
        bars = tuple(_make_bar(inst, d, p, p, p, p) for d, p in zip(days, prices))
        series = StockDailySeries(inst, bars)
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A', lookback_bars=10)

        seen_hist_warm: dict[date, tuple] = {}
        seen_hist_full: dict[date, tuple] = {}

        def cap_warm(_inst: str, td: date, hist: tuple) -> int:
            seen_hist_warm[td] = hist
            return 0

        def cap_full(_inst: str, td: date, hist: tuple) -> int:
            seen_hist_full[td] = hist
            return 0

        res_cold = research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[10:])
        res_warm = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=settings,
            calendar_dates=days[10:],
            warmup_dates=days[:10],
            ranking_key=cap_warm,
        )
        res_full = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=settings,
            calendar_dates=days,
            ranking_key=cap_full,
        )

        # Warmup produces zero warmup returns/trades; evaluation starts strictly on days[10].
        self.assertEqual(res_warm.trading_days, len(days[10:]))
        self.assertEqual(res_warm.daily_returns[0][0], days[10])
        self.assertEqual(res_warm.daily_returns[-1][0], days[-1])
        self.assertTrue(all(t.entry_date >= days[10] for t in res_warm.trades))

        # Cold start cannot enter on Day 10 (must wait 5+ cold bars until Day 15);
        # warm start enters immediately on Day 10 open.
        self.assertEqual(len(res_cold.trades), 1)
        self.assertEqual(res_cold.trades[0].entry_date, days[15])
        self.assertGreaterEqual(len(res_warm.trades), 1)
        self.assertEqual(res_warm.trades[0].entry_date, days[10])

        # Exact match on Day 10 signal history and trades vs continuous run from Day 0 (which had no entries on days 0..9).
        self.assertIn(days[10], seen_hist_warm)
        self.assertEqual(seen_hist_warm[days[10]], seen_hist_full[days[10]])
        self.assertEqual(res_warm.trades, res_full.trades)
        self.assertEqual(res_warm.net_pnl, res_full.net_pnl)
        self.assertNotEqual(res_warm.fingerprint, res_cold.fingerprint)

    def test_warmup_dates_validation_rejects_overlap_unsorted_duplicate_and_non_date(self) -> None:
        days = _trading_days(date(2025, 4, 1), 12)
        series = StockDailySeries('TWSE:2330', tuple(_make_bar('TWSE:2330', d, '100', '100', '100', '100') for d in days))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A')

        # Equal to calendar_dates[0] -> rejected.
        with self.assertRaises(DomainError):
            research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[5:], warmup_dates=days[:6])
        # After calendar_dates[0] -> rejected.
        with self.assertRaises(DomainError):
            research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[5:], warmup_dates=(days[6],))
        # Unsorted -> rejected.
        with self.assertRaises(DomainError):
            research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[5:], warmup_dates=(days[2], days[1]))
        # Duplicate -> rejected.
        with self.assertRaises(DomainError):
            research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[5:], warmup_dates=(days[1], days[1]))
        # Non-date (datetime) -> rejected.
        with self.assertRaises(DomainError):
            research_stock_daily_portfolio(
                strat,
                (series,),
                fees,
                settings=settings,
                calendar_dates=days[5:],
                warmup_dates=(datetime(2025, 4, 1, 9, 0, tzinfo=TAIPEI),),  # type: ignore[arg-type]
            )
        # Empty warmup_dates is accepted as a no-op identical to None.
        res_none = research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[5:], warmup_dates=None)
        res_empty = research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days[5:], warmup_dates=())
        self.assertEqual(res_none.fingerprint, res_empty.fingerprint)

    def test_warmup_corporate_action_and_capital_reduction_keep_history_continuous_with_zero_cash_change(self) -> None:
        # Warmup spans days 0..9:
        # - Day 4 has a cash dividend (50 -> 45 reference)
        # - Day 7 has an inferred capital reduction (45 -> 90 reference, ratio 2x)
        # No position is held during warmup, so cash/dividends/inferred counts MUST stay 0 on warmup,
        # while Day 10 (first OOS day) receives continuous backward-adjusted history matching a continuous run!
        days = _trading_days(date(2025, 5, 2), 18)
        inst = 'TWSE:2317'
        bars: list[DailyStockBar] = []
        for i, d in enumerate(days):
            if i < 4:
                p = '50'
            elif i < 7:
                p = '45'
            elif i < 9:
                p = '90'
            elif i == 9:
                p = '96'  # genuine +6.7% breakout above continuous adjusted 90 -> triggers MA_CROSS on Day 10!
            else:
                p = '96'
            bars.append(_make_bar(inst, d, p, p, p, p))

        ev_div = CashDividendAction(
            instrument_id=inst,
            ex_date=days[4],
            previous_close=Decimal('50'),
            reference_price=Decimal('45'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('5'),
            payment_date=days[12],
        )
        ev_capred = CorporateAction(
            instrument_id=inst,
            ex_date=days[7],
            previous_close=Decimal('45'),
            reference_price=Decimal('90'),
            source_digest=DIGEST_B,
            source_url='https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ',
        )
        series = StockDailySeries(inst, tuple(bars), events=(ev_div, ev_capred))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A', lookback_bars=10)

        captured_day10: list[tuple] = []

        def capture(_inst: str, td: date, hist: tuple) -> int:
            if td == days[10]:
                captured_day10.append(hist)
            return 0

        res = research_stock_daily_portfolio(
            strat,
            (series,),
            fees,
            settings=settings,
            calendar_dates=days[10:],
            warmup_dates=days[:10],
            ranking_key=capture,
        )
        # Warmup events must NOT credit dividends or increment inferred entitlement counts.
        self.assertEqual(res.total_cash_dividends, Decimal('0'))
        self.assertEqual(res.stock_dividend_events, 0)
        self.assertEqual(res.inferred_entitlement_events, 0)
        # Day 10 adjusted history: days 0..8 all adjust cleanly to 90.0 (50 * 0.9 * 2 = 90; 45 * 2 = 90; 90 = 90), day 9 = 96.
        self.assertEqual(len(captured_day10), 1)
        adj_closes = [b.close for b in captured_day10[0]]
        self.assertEqual(adj_closes[:9], [Decimal('90')] * 9)
        self.assertEqual(adj_closes[9], Decimal('96'))
        self.assertEqual(res.trades[0].entry_date, days[10])

    def test_warmup_boundary_price_limit_and_ex_date_on_oos_day1(self) -> None:
        # 1. Price limit on OOS Day 1 uses warm[-1].close as prior close:
        #    Day 5 closes at 105 (above SMA5=101 -> triggers MA_CROSS on Day 6).
        #    Day 6 opens at +10% limit-up (105 * 1.10 = 115.5) -> MUST be blocked on Day 6 with warmup!
        days = _trading_days(date(2025, 6, 2), 14)
        inst = 'TWSE:2330'
        prices_lim = ['100', '100', '100', '100', '100', '105'] + ['115.5'] + ['115.5'] * 7
        series_lim = StockDailySeries(inst, tuple(_make_bar(inst, d, p, p, p, p) for d, p in zip(days, prices_lim)))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A', respect_price_limits=True)

        res_lim = research_stock_daily_portfolio(
            strat,
            (series_lim,),
            fees,
            settings=settings,
            calendar_dates=days[6:],
            warmup_dates=days[:6],
        )
        self.assertGreaterEqual(res_lim.limit_blocked_entries, 1)
        self.assertTrue(all(t.entry_date != days[6] for t in res_lim.trades))

        # 2. Ex-dividend occurring RIGHT ON OOS Day 1 (days[6]):
        #    Days 0..5 close at 100 -> 105 on Day 5. Day 6 goes ex-div 10 TWD (ref=95), opens/closes at 95.
        #    Because Day 6 is ex-date, Day 6 entry uses ref=95 (not locked limit-down vs 105),
        #    buyer on Day 6 does NOT receive Day 6 dividend (entry_date == ex_date),
        #    and on Day 7 morning the backward-adjusted history seamlessly adjusts Days 0..5 by 95/105!
        bars_ex = tuple(
            _make_bar(inst, d, p, p, p, p) for d, p in zip(days, ['100', '100', '100', '100', '100', '105', '95', '95', '95', '95', '95', '95', '95', '95'])
        )
        ev_day6 = CashDividendAction(
            instrument_id=inst,
            ex_date=days[6],
            previous_close=Decimal('105'),
            reference_price=Decimal('95'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('10'),
            payment_date=days[10],
        )
        series_ex = StockDailySeries(inst, bars_ex, events=(ev_day6,))
        res_ex = research_stock_daily_portfolio(
            strat,
            (series_ex,),
            fees,
            settings=settings,
            calendar_dates=days[6:],
            warmup_dates=days[:6],
        )
        self.assertEqual(len(res_ex.trades), 1)
        self.assertEqual(res_ex.trades[0].entry_date, days[6])
        self.assertEqual(res_ex.trades[0].entry_price, Decimal('95'))
        # Buyer entering on ex-date open does not receive the dividend.
        self.assertEqual(res_ex.total_cash_dividends, Decimal('0'))
        self.assertEqual(res_ex.trades[0].cash_dividends, Decimal('0'))


class TestStockDailyPortfolioEventAlignment(unittest.TestCase):
    def test_typhoon_non_trading_ex_date_stock_and_cash_dividend_3293_and_1519_style(self) -> None:
        # 1. TPEX:3293-style: 100% stock dividend + 35 TWD cash dividend on typhoon closure 2024-07-24 (NOT in cal).
        #    Pre-typhoon close (2024-07-23) = 1465; post-ex reference = (1465 - 35) / 2 = 715.
        #    Next trading day 2024-07-26 trades flat at 715 (O=H=L=C=715).
        #    Holding across 2024-07-24..2024-07-26 must double shares, accrue 35/share cash, have 0.00% daily return,
        #    NOT false-stop or defer as locked limit-down, and keep signal history continuous on 2024-07-29!
        pre_days = _trading_days(date(2024, 7, 15), 7)  # 2024-07-15 .. 2024-07-23 (indices 0..6)
        self.assertEqual(pre_days[-1], date(2024, 7, 23))
        typhoon_day1 = date(2024, 7, 24)  # market closed (absent from calendar)
        post_days = _trading_days(date(2024, 7, 26), 7)  # 2024-07-26 .. 2024-08-05
        cal = pre_days + post_days
        self.assertNotIn(typhoon_day1, cal)

        inst = 'TPEX:3293'
        bars_3293 = []
        for idx, d in enumerate(cal):
            if idx < 5:
                p = '1400'
            elif idx < 7:
                # idx=5 (07-22) jumps to 1465 -> MA_CROSS entry on idx=6 (07-23) open at 1465!
                p = '1465'
            else:
                # 07-26 onward trades flat at reference price 715
                p = '715'
            bars_3293.append(_make_bar(inst, d, p, p, p, p))

        ev_3293 = CorporateAction(
            instrument_id=inst,
            ex_date=typhoon_day1,
            previous_close=Decimal('1465'),
            reference_price=Decimal('715'),
            source_digest=DIGEST_A,
            source_url='https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ',
        )
        ent_3293 = StockEntitlementFacts(
            instrument_id=inst,
            ex_date=typhoon_day1,
            cash_dividend_per_share=Decimal('35'),
            stock_dividend_ratio=Decimal('1'),
            payment_date=date(2024, 8, 2),
        )
        series_3293 = StockDailySeries(inst, tuple(bars_3293), events=(ev_3293,), entitlements=(ent_3293,))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(
            initial_cash=Decimal('10000000'),
            risk_fraction=Decimal('0.02'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
            min_holding_days=3,
            max_holding_days=6,
            protective_stop_pct=Decimal('0.05'),
            holding_category='A',
            respect_price_limits=True,
        )

        res_3293 = research_stock_daily_portfolio(strat, (series_3293,), fees, settings=settings, calendar_dates=cal)
        self.assertEqual(res_3293.stock_dividend_events, 1)
        self.assertEqual(res_3293.inferred_entitlement_events, 0)
        self.assertEqual(res_3293.limit_deferred_exits, 0)
        self.assertEqual(dict(res_3293.daily_returns)[date(2024, 7, 26)], Decimal('0'))
        self.assertGreaterEqual(len(res_3293.trades), 1)
        tr = res_3293.trades[0]
        self.assertEqual(tr.entry_date, date(2024, 7, 23))
        self.assertEqual(tr.exit_shares, tr.entry_shares * 2)
        self.assertEqual(tr.cash_dividends, Decimal('35') * tr.entry_shares)
        self.assertEqual(tr.exit_reason, 'max_days')
        self.assertEqual(res_3293.net_pnl, sum((t.net_pnl for t in res_3293.trades), Decimal('0')))

        # Verify adjusted signal history on 2024-07-29 (after 07-26) is continuous across the typhoon ex_date!
        # Also verify limit-up on 2024-07-26 uses reference_price=715 (715 * 1.10 = 786 -> opening at 786 blocks entry!).
        bars_lim_check = list(bars_3293)
        bars_lim_check[5] = _make_bar(inst, cal[5], '1400', '1400', '1400', '1400')
        bars_lim_check[6] = _make_bar(inst, cal[6], '1465', '1465', '1465', '1465')  # triggers entry for 07-26 open
        bars_lim_check[7] = _make_bar(inst, cal[7], '786', '786', '715', '715')  # opens at limit-up vs ref=715!
        captured_0729: list[tuple] = []

        def cap_0729(_inst: str, td: date, hist: tuple) -> int:
            if td == date(2024, 7, 29):
                captured_0729.append(hist)
            return 0

        res_lim = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst, tuple(bars_lim_check), events=(ev_3293,), entitlements=(ent_3293,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
            ranking_key=cap_0729,
        )
        self.assertEqual(res_lim.limit_blocked_entries, 1)
        self.assertTrue(all(t.entry_date != date(2024, 7, 26) for t in res_lim.trades))
        self.assertEqual(len(captured_0729), 1)
        # 07-23 close (1465) adjusted by 715/1465 == 715, strictly continuous with 07-26 close (715)!
        self.assertEqual(captured_0729[0][-2].close, Decimal('715'))
        self.assertEqual(captured_0729[0][-1].close, Decimal('715'))

        # 2. TWSE:1519-style: cash dividend on typhoon closure 2024-07-25 (NOT in cal), next trading day 2024-07-26.
        typhoon_day2 = date(2024, 7, 25)
        self.assertNotIn(typhoon_day2, cal)
        inst_1519 = 'TWSE:1519'
        bars_1519 = tuple(
            _make_bar(
                inst_1519,
                d,
                '900' if i < 5 else ('940' if i < 7 else '900'),
                '900' if i < 5 else ('940' if i < 7 else '900'),
                '900' if i < 5 else ('940' if i < 7 else '900'),
                '900' if i < 5 else ('940' if i < 7 else '900'),
            )
            for i, d in enumerate(cal)
        )
        ev_1519 = CashDividendAction(
            instrument_id=inst_1519,
            ex_date=typhoon_day2,
            previous_close=Decimal('940'),
            reference_price=Decimal('900'),
            source_digest=DIGEST_B,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('40'),
            payment_date=date(2024, 8, 5),
        )
        res_1519 = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst_1519, bars_1519, events=(ev_1519,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
        )
        self.assertEqual(dict(res_1519.daily_returns)[date(2024, 7, 26)], Decimal('0'))
        self.assertEqual(res_1519.trades[0].cash_dividends, Decimal('40') * res_1519.trades[0].entry_shares)
        self.assertEqual(res_1519.trades[0].exit_reason, 'max_days')
        self.assertEqual(res_1519.net_pnl, sum((t.net_pnl for t in res_1519.trades), Decimal('0')))

    def test_two_consecutive_closed_days_apply_both_events_in_order(self) -> None:
        # Two consecutive typhoon closure days (2024-07-24 and 2024-07-25), each with its own event:
        # - 2024-07-24: 10 TWD cash dividend (109 -> 99)
        # - 2024-07-25: 10% stock dividend (99 -> 90, bonus 100 shares per 1,000)
        # Both must apply sequentially on 2024-07-26:
        # 1,000 * 109 = 109,000 == 1,100 * 90 + 1,000 * 10 = 99,000 + 10,000 -> exact 0.00% daily return!
        pre_days = _trading_days(date(2024, 7, 15), 7)  # .. 2024-07-23
        post_days = _trading_days(date(2024, 7, 26), 7)  # 2024-07-26 ..
        cal = pre_days + post_days
        closed_1, closed_2 = date(2024, 7, 24), date(2024, 7, 25)
        self.assertNotIn(closed_1, cal)
        self.assertNotIn(closed_2, cal)

        inst = 'TWSE:2330'
        bars = tuple(
            _make_bar(
                inst,
                d,
                '100' if i < 5 else ('109' if i < 7 else '90'),
                '100' if i < 5 else ('109' if i < 7 else '90'),
                '100' if i < 5 else ('109' if i < 7 else '90'),
                '100' if i < 5 else ('109' if i < 7 else '90'),
            )
            for i, d in enumerate(cal)
        )
        ev1 = CashDividendAction(
            instrument_id=inst,
            ex_date=closed_1,
            previous_close=Decimal('109'),
            reference_price=Decimal('99'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('10'),
            payment_date=date(2024, 8, 2),
        )
        ev2 = CorporateAction(
            instrument_id=inst,
            ex_date=closed_2,
            previous_close=Decimal('99'),
            reference_price=Decimal('90'),
            source_digest=DIGEST_B,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
        )
        ent2 = StockEntitlementFacts(
            instrument_id=inst,
            ex_date=closed_2,
            cash_dividend_per_share=Decimal('0'),
            stock_dividend_ratio=Decimal('0.10'),
        )
        series = StockDailySeries(inst, bars, events=(ev1, ev2), entitlements=(ent2,))
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, protective_stop_pct=Decimal('0.05'), holding_category='A')

        res = research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=cal)
        self.assertEqual(dict(res.daily_returns)[date(2024, 7, 26)], Decimal('0'))
        self.assertEqual(res.stock_dividend_events, 1)
        self.assertEqual(res.inferred_entitlement_events, 0)
        tr = res.trades[0]
        self.assertEqual(tr.entry_date, date(2024, 7, 23))
        self.assertEqual(tr.exit_shares * 10, tr.entry_shares * 11)
        self.assertEqual(tr.cash_dividends, Decimal('10') * tr.entry_shares)
        self.assertEqual(tr.exit_reason, 'max_days')
        self.assertEqual(res.net_pnl, sum((t.net_pnl for t in res.trades), Decimal('0')))

        # Also verify combined reference price (90) governs limits_today on 2024-07-26:
        # opening at 99 (+10% of 90) must be blocked as limit-up for a fresh entry!
        bars_lim = list(bars)
        bars_lim[5] = _make_bar(inst, cal[5], '100', '100', '100', '100')
        bars_lim[6] = _make_bar(inst, cal[6], '109', '109', '109', '109')
        bars_lim[7] = _make_bar(inst, cal[7], '99', '99', '90', '90')
        res_lim = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst, tuple(bars_lim), events=(ev1, ev2), entitlements=(ent2,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
        )
        self.assertEqual(res_lim.limit_blocked_entries, 1)
        self.assertTrue(all(t.entry_date != date(2024, 7, 26) for t in res_lim.trades))

    def test_suspension_resumption_par_value_split_5536_and_capital_reduction_5314_and_cash_return(self) -> None:
        # Multi-day stock suspension while market calendar keeps advancing (days 7..11 halted, resumes on day 12).
        cal = _trading_days(date(2022, 9, 1), 22)
        halt_indices = {7, 8, 9, 10, 11}
        resume_day = cal[12]
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=15, stop_fraction=Decimal('0.10'))
        settings = StockDailyPortfolioSettings(
            initial_cash=Decimal('10000000'),
            risk_fraction=Decimal('0.05'),
            max_position_fraction=Decimal('0.20'),
            max_portfolio_heat=Decimal('0.08'),
            min_holding_days=3,
            max_holding_days=15,
            protective_stop_pct=Decimal('0.10'),
            respect_price_limits=True,
        )

        # 1. TPEX:5536-style 1-for-2 par-value split across suspension (206 -> 103, resumes flat at 103).
        inst_5536 = 'TPEX:5536'
        bars_5536 = tuple(
            _make_bar(
                inst_5536,
                d,
                '200' if i < 5 else ('206' if i < 7 else '103'),
                '200' if i < 5 else ('206' if i < 7 else '103'),
                '200' if i < 5 else ('206' if i < 7 else '103'),
                '200' if i < 5 else ('206' if i < 7 else '103'),
            )
            for i, d in enumerate(cal)
            if i not in halt_indices
        )
        ev_5536 = CorporateAction(
            instrument_id=inst_5536,
            ex_date=resume_day,
            previous_close=Decimal('206'),
            reference_price=Decimal('103'),
            source_digest=DIGEST_A,
            source_url='https://www.tpex.org.tw/www/zh-tw/bulletin/parValueChange',
        )
        ent_5536 = StockEntitlementFacts(
            instrument_id=inst_5536,
            ex_date=resume_day,
            cash_dividend_per_share=Decimal('0'),
            stock_dividend_ratio=Decimal('206') / Decimal('103') - Decimal('1'),
            source='OFFICIAL_RESUMPTION_PAR_VALUE',
        )
        res_5536 = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst_5536, bars_5536, events=(ev_5536,), entitlements=(ent_5536,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
        )
        self.assertEqual(res_5536.stock_dividend_events, 1)
        self.assertEqual(res_5536.inferred_entitlement_events, 0)
        self.assertEqual(res_5536.limit_deferred_exits, 0)
        self.assertEqual(dict(res_5536.daily_returns)[resume_day], Decimal('0'))
        tr_5536 = res_5536.trades[0]
        self.assertEqual(tr_5536.exit_shares, tr_5536.entry_shares * 2)
        self.assertEqual(tr_5536.gross_price_pnl, Decimal('0'))
        self.assertNotEqual(tr_5536.exit_reason, 'stop')
        self.assertEqual(res_5536.net_pnl, sum((t.net_pnl for t in res_5536.trades), Decimal('0')))

        # 2. TPEX:5314-style capital reduction across suspension (5.00 -> 20.00, 4:1 reverse consolidation).
        inst_5314 = 'TPEX:5314'
        bars_5314 = tuple(
            _make_bar(
                inst_5314,
                d,
                '4.80' if i < 5 else ('5.00' if i < 7 else '20.00'),
                '4.80' if i < 5 else ('5.00' if i < 7 else '20.00'),
                '4.80' if i < 5 else ('5.00' if i < 7 else '20.00'),
                '4.80' if i < 5 else ('5.00' if i < 7 else '20.00'),
            )
            for i, d in enumerate(cal)
            if i not in halt_indices
        )
        ev_5314 = CorporateAction(
            instrument_id=inst_5314,
            ex_date=resume_day,
            previous_close=Decimal('5.00'),
            reference_price=Decimal('20.00'),
            source_digest=DIGEST_B,
            source_url='https://www.tpex.org.tw/www/zh-tw/bulletin/capReduction',
        )
        res_5314 = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst_5314, bars_5314, events=(ev_5314,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
        )
        self.assertEqual(res_5314.inferred_entitlement_events, 1)
        self.assertEqual(res_5314.limit_deferred_exits, 0)
        self.assertEqual(dict(res_5314.daily_returns)[resume_day], Decimal('0'))
        tr_5314 = res_5314.trades[0]
        self.assertEqual(tr_5314.exit_shares * 4, tr_5314.entry_shares)
        self.assertEqual(tr_5314.gross_price_pnl, Decimal('0'))
        self.assertNotEqual(tr_5314.exit_reason, 'stop')
        self.assertEqual(res_5314.net_pnl, sum((t.net_pnl for t in res_5314.trades), Decimal('0')))

        # 3. Cash-return capital reduction with reference_price < previous_close (e.g. below-par 8.00 -> 7.50):
        #    Explicit StockEntitlementFacts(cash_dividend_per_share=0.50, stock_dividend_ratio=0) preserves total value!
        inst_cash_cr = 'TWSE:2409'
        bars_cash_cr = tuple(
            _make_bar(
                inst_cash_cr,
                d,
                '7.60' if i < 5 else ('8.00' if i < 7 else '7.50'),
                '7.60' if i < 5 else ('8.00' if i < 7 else '7.50'),
                '7.60' if i < 5 else ('8.00' if i < 7 else '7.50'),
                '7.60' if i < 5 else ('8.00' if i < 7 else '7.50'),
            )
            for i, d in enumerate(cal)
            if i not in halt_indices
        )
        ev_cash_cr = CorporateAction(
            instrument_id=inst_cash_cr,
            ex_date=resume_day,
            previous_close=Decimal('8.00'),
            reference_price=Decimal('7.50'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/reducation/TWTAUU',
        )
        ent_cash_cr = StockEntitlementFacts(
            instrument_id=inst_cash_cr,
            ex_date=resume_day,
            cash_dividend_per_share=Decimal('0.50'),
            stock_dividend_ratio=Decimal('0'),
            payment_date=resume_day,
            source='OFFICIAL_RESUMPTION_CAPRED_CASH',
        )
        res_cash_cr = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst_cash_cr, bars_cash_cr, events=(ev_cash_cr,), entitlements=(ent_cash_cr,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
        )
        self.assertEqual(res_cash_cr.inferred_entitlement_events, 0)
        self.assertEqual(dict(res_cash_cr.daily_returns)[resume_day], Decimal('0'))
        tr_cr = res_cash_cr.trades[0]
        self.assertEqual(tr_cr.exit_shares, tr_cr.entry_shares)
        self.assertEqual(tr_cr.cash_dividends, Decimal('0.50') * tr_cr.entry_shares)
        # Price drop (-0.50/sh) is offset penny-for-penny by cash return (+0.50/sh) -> 0 gross + div PnL!
        self.assertEqual(tr_cr.gross_price_pnl + tr_cr.cash_dividends, Decimal('0'))
        self.assertNotEqual(tr_cr.exit_reason, 'stop')
        self.assertEqual(res_cash_cr.net_pnl, sum((t.net_pnl for t in res_cash_cr.trades), Decimal('0')))

    def test_warmup_boundary_with_non_trading_ex_date_between_warm_and_oos_day1(self) -> None:
        # Warmup ends on 2024-07-23; typhoon ex_date = 2024-07-24 (NOT in warm or cal); OOS starts on 2024-07-26.
        # 1. With warmup: OOS day 1 (2024-07-26) uses reference_price=90 for limits_today (blocks limit-up at 99,
        #    allows normal open at 90), credits 0 dividends to warmup (no held position), and adjusts signal history
        #    continuously on 2024-07-29.
        warm = _trading_days(date(2024, 7, 15), 7)  # .. 2024-07-23
        typhoon_day = date(2024, 7, 24)
        cal = _trading_days(date(2024, 7, 26), 7)  # 2024-07-26 ..
        inst = 'TWSE:2330'
        ev = CashDividendAction(
            instrument_id=inst,
            ex_date=typhoon_day,
            previous_close=Decimal('105'),
            reference_price=Decimal('90'),
            source_digest=DIGEST_A,
            source_url='https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
            cash_per_share=Decimal('15'),
            payment_date=date(2024, 8, 5),
        )
        # Warmup: 100..100 then 105 on 07-23 (triggers MA_CROSS for 07-26 open).
        # Case A: 07-26 opens at 99 (+10% of ref=90, whereas vs unadjusted 105 it would look like -5.7%!) -> MUST block!
        bars_blocked = tuple(
            _make_bar(inst, d, '100' if i < 6 else '105', '100' if i < 6 else '105', '100' if i < 6 else '105', '100' if i < 6 else '105')
            for i, d in enumerate(warm)
        ) + (
            _make_bar(inst, cal[0], '99', '99', '90', '90'),
            *(_make_bar(inst, d, '90', '90', '90', '90') for d in cal[1:]),
        )
        fees = common_stock_fee_schedule(slippage_ticks=0)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A', respect_price_limits=True)

        res_blocked = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst, bars_blocked, events=(ev,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
            warmup_dates=warm,
        )
        self.assertEqual(res_blocked.limit_blocked_entries, 1)
        self.assertEqual(res_blocked.total_cash_dividends, Decimal('0'))
        self.assertTrue(all(t.entry_date != cal[0] for t in res_blocked.trades))

        # Case B: 07-26 opens normally at ref=90 -> enters cleanly on cal[0], does NOT receive 07-24 dividend!
        bars_enter = tuple(bars_blocked[: len(warm)]) + tuple(_make_bar(inst, d, '90', '90', '90', '90') for d in cal)
        res_enter = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst, bars_enter, events=(ev,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
            warmup_dates=warm,
        )
        self.assertEqual(res_enter.limit_blocked_entries, 0)
        self.assertEqual(res_enter.total_cash_dividends, Decimal('0'))
        self.assertEqual(res_enter.trades[0].entry_date, cal[0])
        self.assertEqual(res_enter.trades[0].entry_price, Decimal('90'))

        # 2. Without warmup: an event strictly before cal[0] (2024-07-24 < 2024-07-26) must NOT affect cal[0] limits!
        #    If cal[0] opens at 99 without warmup and no prior close, it has no prior reference and is not blocked.
        res_nowarm = research_stock_daily_portfolio(
            strat,
            (StockDailySeries(inst, bars_blocked[len(warm) :], events=(ev,)),),
            fees,
            settings=settings,
            calendar_dates=cal,
            warmup_dates=None,
        )
        self.assertEqual(res_nowarm.limit_blocked_entries, 0)
        self.assertEqual(res_nowarm.total_cash_dividends, Decimal('0'))

    def test_regression_no_events_normal_days_deterministic(self) -> None:
        days = _trading_days(date(2025, 8, 4), 14)
        inst = 'TWSE:2330'
        prices = ['100', '100', '100', '100', '100', '104', '105', '106', '107', '108', '109', '110', '111', '112']
        series = StockDailySeries(inst, tuple(_make_bar(inst, d, p, p, p, p) for d, p in zip(days, prices)))
        fees = common_stock_fee_schedule(slippage_ticks=1)
        strat = _make_strategy(rule_kind='MA_CROSS', min_days=3, max_days=6, stop_fraction=Decimal('0.05'))
        settings = StockDailyPortfolioSettings(min_holding_days=3, max_holding_days=6, holding_category='A')

        res1 = research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days)
        res2 = research_stock_daily_portfolio(strat, (series,), fees, settings=settings, calendar_dates=days)
        self.assertEqual(res1, res2)
        self.assertEqual(res1.total_cash_dividends, Decimal('0'))
        self.assertEqual(res1.stock_dividend_events, 0)
        self.assertEqual(res1.inferred_entitlement_events, 0)
        self.assertEqual(res1.trades[0].entry_date, days[6])
        self.assertEqual(res1.trades[0].exit_date, days[12])
        self.assertEqual(res1.net_pnl, sum((t.net_pnl for t in res1.trades), Decimal('0')))


if __name__ == '__main__':
    unittest.main()
