"""Regression tests for official TWSE/TPEX all-'--' no-trade days (PR-5 & PR-6)."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quantlab.trading.adapters.official.stock_data import (
    StockDataSource,
    daily_url,
    events_url,
    parse_daily,
    parse_daily_month,
    tpex_events_url,
)
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.stock_history import StockHistorySync
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.daily_signal_data import OfficialDailyHistory
from quantlab.trading.domain.stock_history import CorporateAction, OfficialNoTradeDay
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.stock_history import OfficialPayload, OfficialStockBatch
from tools import import_official_daily as tool

FIXTURES = Path(__file__).parent / 'fixtures' / 'official_daily_no_trade'
TWSE_1101_RAW = (FIXTURES / 'TWSE_1101_202508.json').read_bytes()
TPEX_5314_RAW = (FIXTURES / 'TPEX_5314_202111.json').read_bytes()
TPEX_5314_202112_RAW = (FIXTURES / 'TPEX_5314_202112.json').read_bytes()
TPEX_7584_202606_RAW = (FIXTURES / 'TPEX_7584_202606.json').read_bytes()
TPEX_4749_RAW = (FIXTURES / 'TPEX_4749_202111.json').read_bytes()


def _calendar_for(days: list[date], name: str = 'test-cal') -> TradingCalendar:
    return TradingCalendar(
        name,
        'v1',
        'EXPLICIT_OFFLINE_TEST_DATES',
        tuple(TradingSession(day, datetime.combine(day, time(1), timezone.utc), datetime.combine(day, time(5, 30), timezone.utc)) for day in sorted(days)),
    )


def _empty_twse_events(start: date, end: date) -> bytes:
    return json.dumps(
        {
            'stat': 'OK',
            'fields': ['資料日期', '股票代號', '股票名稱', '除權息前收盤價', '除權息參考價', '權值+息值', '權/息'],
            'data': [],
            'strDate': start.strftime('%Y%m%d'),
            'endDate': (end - timedelta(days=1)).strftime('%Y%m%d'),
        },
        ensure_ascii=False,
    ).encode('utf-8')


def _empty_tpex_events(start: date, end: date) -> bytes:
    return json.dumps(
        {
            'date': f'{start:%Y%m%d}~{end - timedelta(days=1):%Y%m%d}',
            'stat': 'ok',
            'tables': [
                {
                    'fields': ['除權息日期', '代號', '名稱', '除權息前收盤價', '除權息參考價', '權值', '息值', '現金股利', '每仟股無償配股'],
                    'data': [],
                    'totalCount': 0,
                }
            ],
        },
        ensure_ascii=False,
    ).encode('utf-8')


class TestOfficialDailyNoTradeParser(unittest.TestCase):
    def test_real_twse_1101_suspended_day_and_ex_div_x000_marker(self) -> None:
        bars, no_trade = parse_daily_month(TWSE_1101_RAW, 'TWSE:1101', date(2025, 8, 1))
        self.assertEqual(len(bars), 20)
        self.assertEqual([d.trade_date for d in no_trade], [date(2025, 8, 13)])
        self.assertEqual(no_trade[0].instrument_id, 'TWSE:1101')
        self.assertEqual(no_trade[0].source_digest, sha256(TWSE_1101_RAW).hexdigest())
        self.assertNotIn(date(2025, 8, 13), {b.trade_date for b in bars})
        # Backward-compatible parse_daily returns the exact 20 traded bars (including 2025-08-14 with 'X0.00').
        self.assertEqual(parse_daily(TWSE_1101_RAW, 'TWSE:1101', date(2025, 8, 1)), bars)
        by_day = {b.trade_date: b for b in bars}
        self.assertEqual(by_day[date(2025, 8, 12)].close, Decimal('24.75'))
        self.assertEqual((by_day[date(2025, 8, 14)].open, by_day[date(2025, 8, 14)].close), (Decimal('23.00'), Decimal('23.80')))
        self.assertEqual(by_day[date(2025, 8, 14)].volume, 73_515_862)

    def test_real_tpex_5314_zero_lot_days_including_odd_lot_turnover(self) -> None:
        bars, no_trade = parse_daily_month(TPEX_5314_RAW, 'TPEX:5314', date(2021, 11, 1))
        self.assertEqual(len(bars), 20)
        # 2021-11-01 has 成交仟股=0, 成交仟元=0, 筆數=5; 2021-11-09 has 成交仟股=0, 成交仟元=2, 筆數=2.
        # Both are official zero-regular-lot days with '--' OHLC and must produce OfficialNoTradeDay, never fabricated bars.
        self.assertEqual([d.trade_date for d in no_trade], [date(2021, 11, 1), date(2021, 11, 9)])
        self.assertEqual(parse_daily(TPEX_5314_RAW, 'TPEX:5314', date(2021, 11, 1)), bars)
        self.assertEqual(bars[0].trade_date, date(2021, 11, 2))
        self.assertEqual(bars[0].volume, 5_000)

    def test_real_tpex_5314_202112_all_dashes_with_nonzero_thousand_shares(self) -> None:
        bars, no_trade = parse_daily_month(TPEX_5314_202112_RAW, 'TPEX:5314', date(2021, 12, 1))
        self.assertEqual(len(bars), 20)
        # 2021-12-10 has 成交仟股='1', 筆數='55' with all four OHLC='--' (non-regular-session trades);
        # 2021-12-27 has 成交仟股='0' with all four OHLC='--'.
        self.assertEqual([d.trade_date for d in no_trade], [date(2021, 12, 10), date(2021, 12, 27)])
        self.assertEqual(parse_daily(TPEX_5314_202112_RAW, 'TPEX:5314', date(2021, 12, 1)), bars)
        bar_dates = {b.trade_date for b in bars}
        self.assertNotIn(date(2021, 12, 10), bar_dates)
        self.assertNotIn(date(2021, 12, 27), bar_dates)
        # Non-regular-session volume from 2021-12-10 must not be folded into any traded bar.
        raw_rows = json.loads(TPEX_5314_202112_RAW.decode('utf-8-sig'))['tables'][0]['data']
        expected_traded_vol = sum(int(r[1].replace(',', '')) * 1000 for r in raw_rows if r[3] != '--')
        self.assertEqual(sum(b.volume for b in bars), expected_traded_vol)
        self.assertEqual(all(d.source_digest == sha256(TPEX_5314_202112_RAW).hexdigest() for d in no_trade), True)

    def test_real_tpex_7584_202606_all_dashes_with_nonzero_lots_column(self) -> None:
        bars, no_trade = parse_daily_month(TPEX_7584_202606_RAW, 'TPEX:7584', date(2026, 6, 1))
        self.assertEqual(len(bars), 20)
        # 2026-06-23 uses the newer '成交張數' column with value '1' and all four OHLC='--'.
        self.assertEqual([d.trade_date for d in no_trade], [date(2026, 6, 23)])
        self.assertEqual(parse_daily(TPEX_7584_202606_RAW, 'TPEX:7584', date(2026, 6, 1)), bars)
        self.assertNotIn(date(2026, 6, 23), {b.trade_date for b in bars})
        raw_rows = json.loads(TPEX_7584_202606_RAW.decode('utf-8-sig'))['tables'][0]['data']
        expected_traded_vol = sum(int(r[1].replace(',', '')) * 1000 for r in raw_rows if r[3] != '--')
        self.assertEqual(sum(b.volume for b in bars), expected_traded_vol)
        self.assertEqual(no_trade[0].source_digest, sha256(TPEX_7584_202606_RAW).hexdigest())

    def test_real_tpex_4749_pre_ipo_empty_month_is_still_rejected(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            parse_daily(TPEX_4749_RAW, 'TPEX:4749', date(2021, 11, 1))
        self.assertEqual(ctx.exception.code, 'official_stock_invalid')
        with self.assertRaises(DomainError) as ctx2:
            parse_daily_month(TPEX_4749_RAW, 'TPEX:4749', date(2021, 11, 1))
        self.assertEqual(ctx2.exception.code, 'official_stock_invalid')

    def test_strict_validation_rejects_partial_dashes_invalid_volume_and_duplicates(self) -> None:
        base_twse = json.loads(TWSE_1101_RAW.decode('utf-8-sig'))
        bad_rows_cases = {
            'partial dash with zero volume': ['114/08/13', '0', '0', '--', '24.00', '--', '--', ' 0.00', '0', ''],
            'partial dash with positive volume': ['114/08/13', '1,000', '24,000', '24.00', '--', '--', '--', ' 0.00', '1', ''],
            'all dashes with invalid non-numeric volume': ['114/08/13', '--', '0', '--', '--', '--', '--', ' 0.00', '0', ''],
            'zero numeric price': ['114/08/13', '0', '0', '0.00', '0.00', '0.00', '0.00', ' 0.00', '0', ''],
            'duplicate date bar and no-trade': ['114/08/12', '0', '0', '--', '--', '--', '--', ' 0.00', '0', ''],
        }
        for label, bad_row in bad_rows_cases.items():
            mutated = json.loads(json.dumps(base_twse))
            mutated['data'][8] = bad_row
            raw = json.dumps(mutated, ensure_ascii=False).encode('utf-8')
            with self.subTest(label), self.assertRaises(DomainError) as ctx:
                parse_daily_month(raw, 'TWSE:1101', date(2025, 8, 1))
            self.assertEqual(ctx.exception.code, 'official_stock_invalid')

        # Positive volume with all four OHLC == '--' IS accepted as OfficialNoTradeDay (never a fabricated bar).
        mutated_ok = json.loads(json.dumps(base_twse))
        mutated_ok['data'][8] = ['114/08/13', '1,000', '24,000', '--', '--', '--', '--', ' 0.00', '1', '']
        bars_ok, no_trade_ok = parse_daily_month(json.dumps(mutated_ok, ensure_ascii=False).encode('utf-8'), 'TWSE:1101', date(2025, 8, 1))
        self.assertEqual(len(bars_ok), 20)
        self.assertEqual([d.trade_date for d in no_trade_ok], [date(2025, 8, 13)])

    def test_full_month_official_suspension_produces_only_no_trade_days(self) -> None:
        raw = json.dumps(
            {
                'stat': 'OK',
                'title': '114年08月 1101 台泥 各日成交資訊',
                'fields': ['日期', '成交股數', '成交金額', '開盤價', '最高價', '最低價', '收盤價', '漲跌價差', '成交筆數', '註記'],
                'data': [
                    ['114/08/01', '0', '0', '--', '--', '--', '--', ' 0.00', '0', ''],
                    ['114/08/04', '0', '0', '--', '--', '--', '--', ' 0.00', '0', ''],
                ],
            },
            ensure_ascii=False,
        ).encode('utf-8')
        bars, no_trade = parse_daily_month(raw, 'TWSE:1101', date(2025, 8, 1))
        self.assertEqual(bars, ())
        self.assertEqual([d.trade_date for d in no_trade], [date(2025, 8, 1), date(2025, 8, 4)])


class TestOfficialDailyNoTradeStorageAndCalendar(unittest.TestCase):
    def test_importer_persists_no_trade_days_and_replays_offline_for_twse_and_tpex(self) -> None:
        twse_start, twse_end = date(2025, 8, 1), date(2025, 9, 1)
        twse_ev_url = tool.daily_events_url(twse_start, twse_end, 'TWSE')
        twse_responses = {
            daily_url('TWSE:1101', twse_start): TWSE_1101_RAW,
            twse_ev_url: _empty_twse_events(twse_start, twse_end),
        }

        tpex_start, tpex_end = date(2021, 11, 1), date(2021, 12, 1)
        tpex_ev_url = tpex_events_url(tpex_start, tpex_end)
        tpex_responses = {
            daily_url('TPEX:5314', tpex_start): TPEX_5314_RAW,
            tpex_ev_url: _empty_tpex_events(tpex_start, tpex_end),
        }

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'official.sqlite3'
            res_twse = tool.import_official_daily(
                db_path,
                'TWSE:1101',
                twse_start,
                twse_end,
                consent_download=True,
                archive=Path(tmp) / 'arc_twse',
                transport=twse_responses.__getitem__,
                clock=lambda: datetime(2025, 9, 5, tzinfo=timezone.utc),
            )
            self.assertEqual((res_twse['status'], res_twse['bars'], res_twse['no_trade_days']), ('IMPORTED', 20, 1))

            res_tpex = tool.import_official_daily(
                db_path,
                'TPEX:5314',
                tpex_start,
                tpex_end,
                consent_download=True,
                archive=Path(tmp) / 'arc_tpex',
                transport=tpex_responses.__getitem__,
                clock=lambda: datetime(2021, 12, 5, tzinfo=timezone.utc),
            )
            self.assertEqual((res_tpex['status'], res_tpex['bars'], res_tpex['no_trade_days']), ('IMPORTED', 20, 2))

            with closing(KlineStore(db_path)) as store:
                b_twse = store.daily_history('TWSE:1101', twse_start, twse_end)
                b_tpex = store.daily_history('TPEX:5314', tpex_start, tpex_end)
                self.assertEqual(len(b_twse.bars), 20)
                self.assertEqual([d.trade_date for d in b_twse.no_trade_days], [date(2025, 8, 13)])
                self.assertEqual(len(b_tpex.bars), 20)
                self.assertEqual([d.trade_date for d in b_tpex.no_trade_days], [date(2021, 11, 1), date(2021, 11, 9)])

                # Reject overlapping bar + no_trade_day in store.import_daily.
                overlap = OfficialStockBatch(
                    'TWSE:1101',
                    twse_start,
                    twse_end,
                    b_twse.bars,
                    b_twse.events,
                    b_twse.payloads,
                    b_twse.arrived_at,
                    (OfficialNoTradeDay('TWSE:1101', date(2025, 8, 12), sha256(TWSE_1101_RAW).hexdigest()),),
                )
                with self.assertRaises(DomainError) as ctx:
                    store.import_daily(overlap)
                self.assertEqual(ctx.exception.code, 'official_stock_invalid')

            # Replay offline from saved archive into a fresh SQLite DB.
            replay_db = Path(tmp) / 'replay.sqlite3'
            replay = tool.import_official_daily(
                replay_db,
                'TWSE:1101',
                twse_start,
                twse_end,
                manifest=Path(tmp) / 'arc_twse' / 'manifest.json',
                clock=lambda: datetime(2025, 9, 6, tzinfo=timezone.utc),
            )
            self.assertEqual((replay['bars'], replay['no_trade_days']), (20, 1))

    def test_stock_history_sync_calendar_completeness_accepts_attested_no_trade_day_only(self) -> None:
        # 5-year range ending 2025-09-01 with one attested suspended day (2025-08-13).
        start, end = date(2020, 9, 1), date(2025, 9, 1)
        bars_aug, no_trade_aug = parse_daily_month(TWSE_1101_RAW, 'TWSE:1101', date(2025, 8, 1))
        aug_days = sorted({*(b.trade_date for b in bars_aug), *(d.trade_date for d in no_trade_aug)})

        # Minimal sparse calendar across 5 years: 2020-09-01 + all 21 August 2025 days + 2025-09-01 boundary.
        cal_days = [start, *aug_days, end]
        cal = _calendar_for(cal_days, 'twse-1101-5y')

        # Build synthetic 2020-09 monthly response with 2020-09-01 bar, plus real TWSE_1101_202508.json for 2025-08.
        sep2020_raw = json.dumps(
            {
                'stat': 'OK',
                'title': '109年09月 1101 台泥 各日成交資訊',
                'fields': ['日期', '成交股數', '成交金額', '開盤價', '最高價', '最低價', '收盤價', '漲跌價差', '成交筆數', '註記'],
                'data': [['109/09/01', '10,000,000', '400,000,000', '40.00', '40.50', '39.80', '40.20', '+0.20', '3,000', '']],
            },
            ensure_ascii=False,
        ).encode('utf-8')
        sep_bars, _ = parse_daily_month(sep2020_raw, 'TWSE:1101', date(2020, 9, 1))
        ev_url = events_url('TWSE:1101', start, end)
        ev_raw = json.dumps({'stat': 'OK', 'fields': ['股票代號', '除權息日期', '除權息前收盤價', '除權息參考價'], 'data': []}, ensure_ascii=False).encode(
            'utf-8'
        )

        payloads = (
            OfficialPayload(daily_url('TWSE:1101', date(2020, 9, 1)), sha256(sep2020_raw).hexdigest(), sep2020_raw),
            OfficialPayload(daily_url('TWSE:1101', date(2025, 8, 1)), sha256(TWSE_1101_RAW).hexdigest(), TWSE_1101_RAW),
            OfficialPayload(ev_url, sha256(ev_raw).hexdigest(), ev_raw),
        )
        batch_with_no_trade = OfficialStockBatch('TWSE:1101', start, end, sep_bars + bars_aug, (), payloads, no_trade_days=no_trade_aug)
        batch_missing_attestation = OfficialStockBatch('TWSE:1101', start, end, sep_bars + bars_aug, (), payloads, no_trade_days=())

        with TemporaryDirectory() as tmp:
            with closing(KlineStore(Path(tmp) / 'ok.sqlite3')) as store:
                store.import_daily(batch_with_no_trade)
                sync = StockHistorySync(store, StockDataSource(lambda _: b''))
                series = sync.research_prices('TWSE:1101', start, end, cal)
                self.assertEqual(len(series.bars), 21)  # 1 bar in 2020-09 + 20 real bars in 2025-08 (no fabricated bar!)

            with closing(KlineStore(Path(tmp) / 'missing.sqlite3')) as store_bad:
                store_bad.import_daily(batch_missing_attestation)
                sync_bad = StockHistorySync(store_bad, StockDataSource(lambda _: b''))
                with self.assertRaises(DomainError) as ctx:
                    sync_bad.research_prices('TWSE:1101', start, end, cal)
                self.assertEqual(ctx.exception.code, 'official_stock_coverage_missing')

    def test_official_daily_history_skips_attested_no_trade_day_and_validates_ex_div_prev_close(self) -> None:
        bars, no_trade = parse_daily_month(TWSE_1101_RAW, 'TWSE:1101', date(2025, 8, 1))
        all_days = sorted({*(b.trade_date for b in bars), *(d.trade_date for d in no_trade)})
        cal = _calendar_for(all_days, 'twse-1101-aug2025')
        # 2025-08-14 is ex-dividend immediately after suspended 2025-08-13 -> previous close is 2025-08-12 (24.75)!
        ev = CorporateAction(
            'TWSE:1101',
            date(2025, 8, 14),
            Decimal('24.75'),
            Decimal('23.75'),
            'a' * 64,
            'https://www.twse.com.tw/rwd/zh/exRight/TWT49U',
        )
        history = OfficialDailyHistory(
            'TWSE:1101',
            bars,
            (ev,),
            datetime(2025, 9, 1, tzinfo=timezone.utc),
            'b' * 64,
            no_trade_days=no_trade,
        )
        completed = history.raw_completed(cal)
        self.assertEqual(len(completed), 20)
        self.assertEqual(len(history.signal_history(cal, date(2025, 8, 29))), 20)
        history.validate_previous_closes(cal)
        trimmed = history.trim(date(2025, 8, 11), date(2025, 8, 15))
        self.assertEqual([d.trade_date for d in trimmed.no_trade_days], [date(2025, 8, 13)])

        # Without the attested no_trade_day, the gap on 2025-08-13 MUST still fail!
        unattested = OfficialDailyHistory(
            'TWSE:1101',
            bars,
            (ev,),
            datetime(2025, 9, 1, tzinfo=timezone.utc),
            'b' * 64,
        )
        with self.assertRaises(DomainError) as ctx:
            unattested.raw_completed(cal)
        self.assertEqual(ctx.exception.code, 'daily_signal_not_available')
        with self.assertRaises(DomainError) as ctx2:
            unattested.validate_previous_closes(cal)
        self.assertEqual(ctx2.exception.code, 'daily_signal_not_available')

    def test_importer_and_history_accept_real_tpex_all_dashes_with_volume(self) -> None:
        cases = (
            (
                'TPEX:5314',
                date(2021, 12, 1),
                date(2022, 1, 1),
                TPEX_5314_202112_RAW,
                datetime(2022, 1, 5, tzinfo=timezone.utc),
                [date(2021, 12, 10), date(2021, 12, 27)],
            ),
            ('TPEX:7584', date(2026, 6, 1), date(2026, 7, 1), TPEX_7584_202606_RAW, datetime(2026, 7, 5, tzinfo=timezone.utc), [date(2026, 6, 23)]),
        )
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'official_pr6.sqlite3'
            for idx, (inst_id, start, end, raw_month, now_utc, expected_no_trade) in enumerate(cases):
                ev_url = tpex_events_url(start, end)
                responses = {
                    daily_url(inst_id, start): raw_month,
                    ev_url: _empty_tpex_events(start, end),
                }
                res = tool.import_official_daily(
                    db_path,
                    inst_id,
                    start,
                    end,
                    consent_download=True,
                    archive=Path(tmp) / f'arc_{idx}',
                    transport=responses.__getitem__,
                    clock=lambda dt=now_utc: dt,
                )
                self.assertEqual((res['status'], res['bars'], res['no_trade_days']), ('IMPORTED', 20, len(expected_no_trade)))
                with closing(KlineStore(db_path)) as store:
                    batch = store.daily_history(inst_id, start, end)
                self.assertEqual(len(batch.bars), 20)
                self.assertEqual([d.trade_date for d in batch.no_trade_days], expected_no_trade)
                all_days = sorted({*(b.trade_date for b in batch.bars), *(d.trade_date for d in batch.no_trade_days)})
                cal = _calendar_for(all_days, f'cal-{idx}')
                history = OfficialDailyHistory(inst_id, batch.bars, (), now_utc, 'c' * 64, no_trade_days=batch.no_trade_days)
                self.assertEqual(len(history.raw_completed(cal)), 20)


if __name__ == '__main__':
    unittest.main()
