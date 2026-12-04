"""Cheap synthetic unit tests for stock-future intraday engine and read-only snapshot adapter (PR-2)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.storage.readonly_snapshot import ReadOnlyKlineSnapshot, load_stock_future_specs
from quantlab.trading.application.contracts import StrategyForm
from quantlab.trading.application.state import StrategyRecord
from quantlab.trading.application.stock_future_research import research_stock_future_intraday
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, HoldingPolicy, Market, Side
from quantlab.trading.domain.stock_future_research import (
    StockFutureIntradaySettings,
    StockFutureSpecRecord,
    adverse_fill_price,
    aggregate_day_minutes,
    is_stock_future_expiry_date,
    risk_sized_contracts,
    stock_future_fee_schedule,
    stock_future_price_bands,
    third_wednesday,
)
from quantlab.trading.domain.strategy import Rule, StrategyDefinition, StrategyParameters
from quantlab.trading.domain.validation import DomainError

TAIPEI = ZoneInfo('Asia/Taipei')


def _bar(
    instrument_id: str,
    trade_date: date,
    hour: int,
    minute: int,
    o: str,
    h: str,
    l: str,
    c: str,
    vol: int = 10,
    session: str = 'DAY',
) -> LiveBar:
    start = datetime(trade_date.year, trade_date.month, trade_date.day, hour, minute, tzinfo=TAIPEI).astimezone(timezone.utc)
    end = start + timedelta(minutes=1)
    return LiveBar(
        instrument_id=instrument_id,
        start=start,
        end=end,
        trade_date=trade_date,
        session=session,
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=vol,
        final=True,
    )


def _strategy(
    instrument_id: str = 'TAIFEX:CDFR1',
    direction: Side = Side.BUY,
    rule_kind: str = 'MA_CROSS',
    fees: FeeSchedule | None = None,
    definition: StrategyDefinition | None = None,
    parameters: StrategyParameters | None = None,
) -> StrategyRecord:
    form = StrategyForm(
        name='stkf-test',
        market=Market.STOCK_FUTURE,
        holding_kind=HoldingKind.INTRADAY,
        min_days=0,
        max_days=0,
        direction=direction,
        instrument_id=instrument_id,
        account_ref='local-futures',
        environment=Environment.LOCAL,
        allocation=Decimal('1000000'),
        risk_fraction=Decimal('0.01'),
        rule_kind=rule_kind,
    )
    return StrategyRecord(
        strategy_id='stkf-1',
        version=1,
        form=form,
        policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0),
        state='RULE_VALID',
        definition=definition,
        parameters=parameters,
    )


class StockFutureTickAndSizingTests(unittest.TestCase):
    def test_tick_bands_switch_on_2026_07_06_reform_date(self):
        pre = StockFutureSpecRecord('TAIFEX:CDFR1', 'CD', '2330', '台積電', 2000).instrument_spec(
            date(2026, 7, 3), effective_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        post = StockFutureSpecRecord('TAIFEX:CDFR1', 'CD', '2330', '台積電', 2000).instrument_spec(
            date(2026, 7, 6), effective_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        self.assertEqual(pre.tick_for(Decimal('1000')), Decimal('5'))
        self.assertEqual(pre.tick_for(Decimal('1500')), Decimal('5'))
        self.assertEqual(post.tick_for(Decimal('1000')), Decimal('1'))
        self.assertEqual(post.tick_for(Decimal('2499')), Decimal('1'))
        self.assertEqual(post.tick_for(Decimal('2500')), Decimal('5'))
        self.assertEqual(adverse_fill_price(pre, Decimal('1000'), 1, 1), Decimal('1005'))
        self.assertEqual(adverse_fill_price(post, Decimal('1000'), 1, 1), Decimal('1001'))
        self.assertEqual(len(stock_future_price_bands(date(2026, 7, 3))), 6)
        self.assertEqual(len(stock_future_price_bands(date(2026, 7, 6))), 6)

    def test_risk_sized_contracts_respects_1pct_risk_and_margin_cap(self):
        fees = FeeSchedule.taiwan(futures_fee_per_contract=Decimal('50'), slippage_ticks=1)
        mini = StockFutureSpecRecord('TAIFEX:QFFR1', 'QF', '2330', '台積電', 100).instrument_spec(
            date(2026, 8, 3), effective_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        # Entry 1000, stop 990 -> 10*100 = 1000 price risk + fees/slippage per mini contract.
        # 1% of 1,000,000 = 10,000 -> ~7-8 contracts.
        qty = risk_sized_contracts(
            mini,
            fees,
            entry_price=Decimal('1000'),
            stop_price=Decimal('990'),
            side=Side.BUY,
            equity=Decimal('1000000'),
            risk_fraction=Decimal('0.01'),
            margin_rate=Decimal('0.2025'),
            max_margin_fraction=Decimal('0.50'),
        )
        self.assertGreater(qty, 0)
        self.assertLessEqual(fees.loss_at_stop(mini, Decimal('1000'), Decimal('990'), qty, Side.BUY), Decimal('10000'))
        self.assertGreater(fees.loss_at_stop(mini, Decimal('1000'), Decimal('990'), qty + 1, Side.BUY), Decimal('10000'))

    def test_aggregate_day_minutes_drops_night_and_keeps_sparse_5m_buckets(self):
        d = date(2026, 5, 4)
        bars = (
            _bar('TAIFEX:CDFR1', d, 20, 0, '100', '101', '99', '100', session='NIGHT'),
            _bar('TAIFEX:CDFR1', d, 8, 45, '100', '102', '99.5', '101', vol=5),
            _bar('TAIFEX:CDFR1', d, 8, 48, '101', '103', '100.5', '102', vol=7),
            # Gap: no trades from 08:50 to 09:04 -> must NOT synthesize empty buckets
            _bar('TAIFEX:CDFR1', d, 9, 5, '102', '104', '101', '103.5', vol=3),
            # 13:45 boundary bar must be filtered out
            _bar('TAIFEX:CDFR1', d, 13, 45, '103.5', '103.5', '103.5', '103.5', vol=1),
        )
        agg1 = aggregate_day_minutes(bars, '1m')
        self.assertEqual(len(agg1), 3)
        agg5 = aggregate_day_minutes(bars, '5m')
        self.assertEqual(len(agg5), 2)
        self.assertEqual(agg5[0].open, Decimal('100'))
        self.assertEqual(agg5[0].high, Decimal('103'))
        self.assertEqual(agg5[0].low, Decimal('99.5'))
        self.assertEqual(agg5[0].close, Decimal('102'))
        self.assertEqual(agg5[0].volume, 12)
        self.assertEqual(agg5[1].open, Decimal('102'))
        self.assertEqual(agg5[1].close, Decimal('103.5'))


class StockFutureIntradayEngineTests(unittest.TestCase):
    def test_ma_cross_causal_entry_and_forced_intraday_cutoff_with_fees(self):
        spec_rec = StockFutureSpecRecord('TAIFEX:CDFR1', 'CD', '2330', '台積電', 2000)
        fees = FeeSchedule.taiwan(futures_fee_per_contract=Decimal('50'), slippage_ticks=1)
        d = date(2026, 6, 1)  # Pre-reform: 1000+ has tick=5; use ~200 where tick=0.5
        bars = (
            _bar('TAIFEX:CDFR1', d, 8, 45, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 46, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 47, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 48, '200', '200', '200', '200'),
            # Bar 4 closes at 205 -> sma5 = 201, close > sma5 triggers BUY for bar 5 open!
            _bar('TAIFEX:CDFR1', d, 8, 49, '201', '205', '201', '205'),
            # Bar 5 opens at 206 -> adverse entry fill = 206 + 0.5 = 206.5
            _bar('TAIFEX:CDFR1', d, 8, 50, '206', '210', '206', '210'),
            # Bar 6 at 13:35 forced cutoff -> opens at 212 -> adverse exit fill = 212 - 0.5 = 211.5
            _bar('TAIFEX:CDFR1', d, 13, 35, '212', '212', '212', '212'),
        )
        res = research_stock_future_intraday(
            _strategy('TAIFEX:CDFR1', Side.BUY, 'MA_CROSS'),
            spec_rec,
            bars,
            fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1),
        )
        self.assertEqual(len(res.trades), 1)
        trade = res.trades[0]
        self.assertEqual(trade.entry_index, 5)
        self.assertEqual(trade.exit_index, 6)
        self.assertEqual(trade.entry, Decimal('206.5'))
        self.assertEqual(trade.exit, Decimal('211.5'))
        self.assertEqual(trade.gross, Decimal('10000'))  # (211.5 - 206.5) * 2000
        # Costs: entry fee 50 + ceil(206.5*2000*0.00002=8.26)=9 -> 59; exit fee 50 + ceil(211.5*2000*0.00002=8.46)=9 -> 59; total 118
        self.assertEqual(trade.costs, Decimal('118'))
        self.assertEqual(res.net_pnl, Decimal('9882'))
        self.assertEqual(res.trading_days, 1)
        self.assertEqual(res.daily_returns[0][0], d)

    def test_protective_stop_triggers_intrabar_on_low_and_respects_date_tick_reform(self):
        spec_rec = StockFutureSpecRecord('TAIFEX:QFFR1', 'QF', '2330', '台積電', 100)
        fees = FeeSchedule.taiwan(futures_fee_per_contract=Decimal('30'), slippage_ticks=1)
        # On 2026-07-06, price 1000 has tick=1 (instead of 5)
        d = date(2026, 7, 6)
        bars = (
            _bar('TAIFEX:QFFR1', d, 8, 45, '1000', '1000', '1000', '1000'),
            _bar('TAIFEX:QFFR1', d, 8, 46, '1000', '1000', '1000', '1000'),
            _bar('TAIFEX:QFFR1', d, 8, 47, '1000', '1000', '1000', '1000'),
            _bar('TAIFEX:QFFR1', d, 8, 48, '1000', '1000', '1000', '1000'),
            _bar('TAIFEX:QFFR1', d, 8, 49, '1000', '1010', '1000', '1010'),
            # Entry open 1010 -> adverse fill 1011 (tick=1 on 2026-07-06); 1% stop = floor(1000.89)=1000
            _bar('TAIFEX:QFFR1', d, 8, 50, '1010', '1015', '1005', '1012'),
            # Next bar drops to low 998 -> triggers stop at 1000 -> adverse exit 999
            _bar('TAIFEX:QFFR1', d, 8, 51, '1010', '1010', '998', '999'),
            _bar('TAIFEX:QFFR1', d, 13, 35, '1020', '1020', '1020', '1020'),
        )
        res = research_stock_future_intraday(
            _strategy('TAIFEX:QFFR1', Side.BUY, 'MA_CROSS'),
            spec_rec,
            bars,
            fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1, protective_stop_pct=Decimal('0.01')),
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].entry, Decimal('1011'))
        self.assertEqual(res.trades[0].exit, Decimal('999'))
        self.assertEqual(res.trades[0].exit_index, 6)

    def test_structured_json_definition_reuses_app_entry_and_exit_rules(self):
        spec_rec = StockFutureSpecRecord('TAIFEX:CAFR1', 'CA', '1303', '南亞', 2000)
        fees = FeeSchedule.taiwan(futures_fee_per_contract=Decimal('50'), slippage_ticks=1)
        definition = StrategyDefinition(
            strategy_id='stkf-1',
            version=1,
            market=Market.STOCK_FUTURE,
            policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0),
            bar_interval='1m',
            direction='LONG_ONLY',
            entry=(Rule('close', 'GT', Decimal('50')),),
            exit=(Rule('close', 'LT', Decimal('52')),),
            cost_version=fees.version,
            risk_ref='risk-v1',
        )
        d = date(2026, 4, 10)
        bars = (
            _bar('TAIFEX:CAFR1', d, 8, 45, '49', '51', '49', '51'),  # close 51 > 50 -> enters at bar 1
            _bar('TAIFEX:CAFR1', d, 8, 46, '51', '53', '51', '53'),  # enter 51.1
            _bar('TAIFEX:CAFR1', d, 8, 47, '53', '53', '51', '51.5'),  # close 51.5 < 52 -> exits at bar 3
            _bar('TAIFEX:CAFR1', d, 8, 48, '51.5', '52', '51', '51.5'),  # exit 51.4
        )
        res = research_stock_future_intraday(
            _strategy('TAIFEX:CAFR1', Side.BUY, 'STRUCTURED_JSON', definition=definition),
            spec_rec,
            bars,
            fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1, min_holding_bars=1),
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].entry_index, 1)
        self.assertEqual(res.trades[0].exit_index, 3)

    def test_rejects_non_stock_future_strategy(self):
        spec_rec = StockFutureSpecRecord('TAIFEX:CDFR1', 'CD', '2330', '台積電', 2000)
        fees = stock_future_fee_schedule(spec_rec, standard_fee=Decimal('50'), mini_fee=Decimal('30'))
        bad_form = StrategyForm(
            name='bad',
            market=Market.STOCK,
            holding_kind=HoldingKind.INTRADAY,
            min_days=0,
            max_days=0,
            direction=Side.BUY,
            instrument_id='TAIFEX:CDFR1',
            account_ref='local',
            environment=Environment.LOCAL,
            allocation=Decimal('1000000'),
            risk_fraction=Decimal('0.01'),
        )
        bad_strategy = StrategyRecord('bad', 1, bad_form, HoldingPolicy(HoldingKind.INTRADAY, 0, 0), state='RULE_VALID')
        d = date(2026, 6, 1)
        bars = (_bar('TAIFEX:CDFR1', d, 8, 45, '100', '100', '100', '100'), _bar('TAIFEX:CDFR1', d, 8, 46, '100', '100', '100', '100'))
        with self.assertRaises(DomainError):
            research_stock_future_intraday(bad_strategy, spec_rec, bars, fees)

    def test_third_wednesday_defaults_to_1320_expiry_cutoff_and_supports_holiday_override(self):
        # Regression for QA F1: 2026-06-17 is the third Wednesday of June 2026.
        self.assertEqual(third_wednesday(2026, 6), date(2026, 6, 17))
        self.assertTrue(is_stock_future_expiry_date(date(2026, 6, 17)))
        self.assertFalse(is_stock_future_expiry_date(date(2026, 6, 16)))

        spec_rec = StockFutureSpecRecord('TAIFEX:CDFR1', 'CD', '2330', '台積電', 2000)
        fees = stock_future_fee_schedule(spec_rec, standard_fee=Decimal('50'), mini_fee=Decimal('30'))
        d = date(2026, 6, 17)
        bars = (
            _bar('TAIFEX:CDFR1', d, 8, 45, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 46, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 47, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 48, '200', '200', '200', '200'),
            _bar('TAIFEX:CDFR1', d, 8, 49, '201', '205', '201', '205'),
            _bar('TAIFEX:CDFR1', d, 8, 50, '206', '210', '206', '210'),  # enter
            _bar('TAIFEX:CDFR1', d, 13, 20, '212', '212', '212', '212'),  # forced flat at 13:20 on expiry!
            _bar('TAIFEX:CDFR1', d, 13, 29, '220', '220', '220', '220'),  # must NOT hold to 13:29
        )
        # Default settings (empty expiry_dates) must still force flat at 13:20 on third Wednesday
        res = research_stock_future_intraday(
            _strategy('TAIFEX:CDFR1', Side.BUY, 'MA_CROSS'),
            spec_rec,
            bars,
            fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1),
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].exit_index, 6)
        self.assertEqual(res.trades[0].exit, Decimal('211.5'))

        # Holiday override: Feb 2026 settlement moved from 2026-02-18 to 2026-02-23
        overrides = (('2026-02', date(2026, 2, 23)),)
        self.assertFalse(is_stock_future_expiry_date(date(2026, 2, 18), expiry_overrides=overrides))
        self.assertTrue(is_stock_future_expiry_date(date(2026, 2, 23), expiry_overrides=overrides))

        d_feb = date(2026, 2, 23)
        bars_feb = tuple(
            _bar('TAIFEX:CDFR1', d_feb, b.start.astimezone(TAIPEI).hour, b.start.astimezone(TAIPEI).minute, str(b.open), str(b.high), str(b.low), str(b.close))
            for b in bars
        )
        res_feb = research_stock_future_intraday(
            _strategy('TAIFEX:CDFR1', Side.BUY, 'MA_CROSS'),
            spec_rec,
            bars_feb,
            fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1, expiry_overrides=overrides),
        )
        self.assertEqual(res_feb.trades[0].exit_index, 6)

    def test_stock_future_fee_schedule_binds_standard_and_mini_contract_fees(self):
        # Regression for QA F2: identical prices produce distinct costs for standard (50/side, 2000 sh) vs mini (30/side, 100 sh)
        std_spec = StockFutureSpecRecord('TAIFEX:CDFR1', 'CD', '2330', '台積電', 2000)
        mini_spec = StockFutureSpecRecord('TAIFEX:QFFR1', 'QF', '2330', '台積電', 100)
        std_fees = stock_future_fee_schedule(std_spec, standard_fee=Decimal('50'), mini_fee=Decimal('30'), slippage_ticks=1)
        mini_fees = stock_future_fee_schedule(mini_spec, standard_fee=Decimal('50'), mini_fee=Decimal('30'), slippage_ticks=1)
        self.assertEqual(std_fees.futures_fee_per_contract, Decimal('50'))
        self.assertEqual(mini_fees.futures_fee_per_contract, Decimal('30'))
        self.assertNotEqual(std_fees.version, mini_fees.version)

        d = date(2026, 6, 1)

        def make_bars(iid: str) -> tuple[LiveBar, ...]:
            return (
                _bar(iid, d, 8, 45, '200', '200', '200', '200'),
                _bar(iid, d, 8, 46, '200', '200', '200', '200'),
                _bar(iid, d, 8, 47, '200', '200', '200', '200'),
                _bar(iid, d, 8, 48, '200', '200', '200', '200'),
                _bar(iid, d, 8, 49, '201', '205', '201', '205'),
                _bar(iid, d, 8, 50, '206', '210', '206', '210'),
                _bar(iid, d, 13, 35, '212', '212', '212', '212'),
            )

        res_std = research_stock_future_intraday(
            _strategy('TAIFEX:CDFR1', Side.BUY, 'MA_CROSS'),
            std_spec,
            make_bars('TAIFEX:CDFR1'),
            std_fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1),
        )
        res_mini = research_stock_future_intraday(
            _strategy('TAIFEX:QFFR1', Side.BUY, 'MA_CROSS'),
            mini_spec,
            make_bars('TAIFEX:QFFR1'),
            mini_fees,
            settings=StockFutureIntradaySettings(interval='1m', fixed_contracts=1),
        )
        # Standard: 2 * (50 + ceil(206.5*2000*0.00002)=9 / 211.5*2000*0.00002=9) = 118
        # Mini: 2 * (30 + ceil(206.5*100*0.00002=0.413)=1 / ceil(0.423)=1) = 62
        self.assertEqual(res_std.costs, Decimal('118'))
        self.assertEqual(res_mini.costs, Decimal('62'))
        self.assertNotEqual(res_std.costs, res_mini.costs)


class ReadOnlySnapshotAdapterTests(unittest.TestCase):
    def test_reads_readonly_sqlite_snapshot_without_sidecar_writes_and_loads_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'klines.sqlite3'
            con = sqlite3.connect(db_path)
            con.execute(
                '''CREATE TABLE bars_1m (
                    instrument_id TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
                    trade_date TEXT NOT NULL, session TEXT NOT NULL,
                    open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
                    volume INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(instrument_id, start_utc)
                )'''
            )
            con.executemany(
                'INSERT INTO bars_1m VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                [
                    (
                        'TAIFEX:CDFR1',
                        '2026-07-06T00:45:00.000000+00:00',
                        '2026-07-06T00:46:00.000000+00:00',
                        '2026-07-06',
                        'DAY',
                        '1000',
                        '1002',
                        '999',
                        '1001',
                        12,
                        'SHIOAJI_KBARS',
                    ),
                    (
                        'TAIFEX:CDFR1',
                        '2026-07-06T12:00:00.000000+00:00',
                        '2026-07-06T12:01:00.000000+00:00',
                        '2026-07-07',
                        'NIGHT',
                        '1001',
                        '1003',
                        '1000',
                        '1002',
                        5,
                        'SHIOAJI_KBARS',
                    ),
                    (
                        'TWSE:2330',
                        '2026-07-06T01:00:00.000000+00:00',
                        '2026-07-06T01:01:00.000000+00:00',
                        '2026-07-06',
                        'DAY',
                        '1000',
                        '1005',
                        '1000',
                        '1005',
                        100,
                        'SHIOAJI_KBARS',
                    ),
                ],
            )
            con.commit()
            con.close()

            # Mark snapshot read-only to verify immutable=1 works without creating -wal/-shm files
            os.chmod(db_path, stat.S_IREAD)
            try:
                with ReadOnlyKlineSnapshot(db_path) as snap:
                    self.assertEqual(snap.instrument_ids(), ('TAIFEX:CDFR1', 'TWSE:2330'))
                    self.assertEqual(snap.instrument_ids(prefix='TAIFEX:'), ('TAIFEX:CDFR1',))
                    self.assertEqual(snap.date_extent('TAIFEX:CDFR1', session='DAY'), (date(2026, 7, 6), date(2026, 7, 6)))
                    day_bars = snap.read_minutes('TAIFEX:CDFR1', date(2026, 7, 6), date(2026, 7, 6), session='DAY')
                    self.assertEqual(len(day_bars), 1)
                    self.assertEqual(day_bars[0].open, Decimal('1000'))
                self.assertFalse(Path(str(db_path) + '-wal').exists())
                self.assertFalse(Path(str(db_path) + '-shm').exists())
            finally:
                os.chmod(db_path, stat.S_IWRITE | stat.S_IREAD)

            specs_path = root / 'specs.json'
            specs_path.write_text(
                json.dumps(
                    {
                        'contracts': [
                            {
                                'instrument_id': 'TAIFEX:CDFR1',
                                'product': 'CD',
                                'underlying_code': '2330',
                                'underlying_name': '台積電',
                                'multiplier_shares': 2000,
                                'day_session': '8:45~13:45',
                                'night_session': '17:25~次日05:00',
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding='utf-8',
            )
            specs = load_stock_future_specs(specs_path)
            self.assertIn('TAIFEX:CDFR1', specs)
            self.assertEqual(specs['TAIFEX:CDFR1'].multiplier_shares, 2000)


if __name__ == '__main__':
    unittest.main()
