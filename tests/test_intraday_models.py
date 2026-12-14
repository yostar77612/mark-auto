"""Unit tests for M9-A DS18 intraday domain model (pure Decimal functions, synthetic 1m bars)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from quantlab.trading.domain.intraday_models import (
    DEFAULT_CAPITAL,
    DEFAULT_RISK_FRACTION,
    DS18_MORNING_MAX_HOLD,
    IntradayBar,
    IntradaySession,
    ds18_contracts_for,
    ds18_loss_at_stop,
    ds18_signal,
    ds18_stop_price,
    rolling_median_range,
    run_ds18,
)
from quantlab.trading.domain.research_strategies import NORMAL_MINUTES, POINT_VALUE, SETTLEMENT_MINUTES, SLIPPAGE_POINTS, fee_tax
from quantlab.trading.domain.validation import DomainError

D = Decimal


def _bar(minute_idx: int, o: int | str | Decimal, h: int | str | Decimal, lo: int | str | Decimal, c: int | str | Decimal) -> IntradayBar:
    return IntradayBar(minute_idx, D(str(o)), D(str(h)), D(str(lo)), D(str(c)))


def _make_flat_bars(
    start_min: int,
    end_min_exclusive: int,
    *,
    price: Decimal = D('20000'),
    half_range: Decimal = D('10'),
) -> list[IntradayBar]:
    """Build steady 1m bars with exact high - low == 2 * half_range."""
    return [IntradayBar(m, price, price + half_range, price - half_range, price) for m in range(start_min, end_min_exclusive)]


class RollingMedianRangeTests(unittest.TestCase):
    def test_min_periods_odd_even_window_and_causality(self):
        # Ranges: 1, 2, 3, ..., 12
        bars = [_bar(i, 20000, 20000 + i + 1, 20000, 20000) for i in range(12)]
        for t in range(9):
            self.assertIsNone(rolling_median_range(bars, t))
        # t = 9 -> 10 values [1..10], even -> (5 + 6) / 2 = 5.5
        self.assertEqual(rolling_median_range(bars, 9), D('5.5'))
        # t = 10 -> 11 values [1..11], odd -> 6
        self.assertEqual(rolling_median_range(bars, 10), D('6'))
        # t = 11 -> 12 values [1..12], even -> (6 + 7) / 2 = 6.5
        self.assertEqual(rolling_median_range(bars, 11), D('6.5'))

        # Window caps at 60 bars: first 5 bars have range 1000, next 60 have range 12.
        wide = [_bar(i, 20000, 21000, 20000, 20000) for i in range(5)]
        narrow = [_bar(5 + i, 20000, 20012, 20000, 20000) for i in range(60)]
        series = wide + narrow
        # At t = 64 (65th bar), window is indices 5..64 (all 12).
        self.assertEqual(rolling_median_range(series, 64), D('12'))

        # Strict causality: mutating bar t+1 cannot change median at t.
        mutated = list(bars)
        mutated[10] = _bar(10, 20000, 29999, 20000, 20000)
        self.assertEqual(rolling_median_range(mutated, 9), D('5.5'))


class Ds18SignalTests(unittest.TestCase):
    def _morning_session(
        self,
        *,
        half_range: Decimal = D('10'),
        bar45_open: Decimal = D('20110'),
        bar45_high: Decimal = D('20125'),
        bar45_low: Decimal = D('20105'),
        bar45_close: Decimal = D('20120'),
        extra_high: Decimal | None = None,
        extra_low: Decimal | None = None,
    ) -> IntradaySession:
        # 0..44 flat at 20000 with range = 2 * half_range (default 20 -> med_bps = 20/20120*10000 = 9.94 >= 5.5).
        bars = _make_flat_bars(0, 45, price=D('20000'), half_range=half_range)
        if extra_high is not None:
            bars[20] = IntradayBar(20, D('20000'), extra_high, D('20000') - half_range, D('20000'))
        if extra_low is not None:
            bars[20] = IntradayBar(20, D('20000'), D('20000') + half_range, extra_low, D('20000'))
        bars.append(IntradayBar(45, bar45_open, bar45_high, bar45_low, bar45_close))
        return IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars))

    def test_morning_long_and_short_and_filter_rejections(self):
        # Morning LONG: o0=20000, med=20, drift=120 >= 5.5*20=110, run_lo=19990, run_hi=20125, pos=130/135=0.963 >= 0.75.
        sess_l = self._morning_session()
        sig_l = ds18_signal(sess_l, 45)
        self.assertIsNotNone(sig_l)
        self.assertEqual(sig_l.side, 1)
        self.assertEqual(sig_l.leg, 'ds18_morn_L')
        self.assertEqual(sig_l.stop_distance, D('200'))
        self.assertEqual(sig_l.max_hold_bars, DS18_MORNING_MAX_HOLD)
        # Wrong minute_idx != 45 -> None
        self.assertIsNone(ds18_signal(sess_l, 44))

        # Morning SHORT: o0=20000, med=20, close=19880 -> drift=-120 <= -110, run_hi=20010, run_lo=19875, pos=5/135=0.037 <= 0.25.
        sess_s = self._morning_session(bar45_open=D('19890'), bar45_high=D('19895'), bar45_low=D('19875'), bar45_close=D('19880'))
        sig_s = ds18_signal(sess_s, 45)
        self.assertIsNotNone(sig_s)
        self.assertEqual(sig_s.side, -1)
        self.assertEqual(sig_s.leg, 'ds18_morn_S')
        self.assertEqual(sig_s.stop_distance, D('200'))
        self.assertEqual(sig_s.max_hold_bars, DS18_MORNING_MAX_HOLD)

        # med_bps < 5.5: half_range=5 -> med=10, med_bps = 10/20120*10000 = 4.97 < 5.5 -> None.
        sess_low_vol = self._morning_session(half_range=D('5'))
        self.assertIsNone(ds18_signal(sess_low_vol, 45))

        # pos < 0.75: earlier spike high=20300 -> span=310, pos=(20120-19990)/310=0.419 < 0.75 -> None.
        sess_bad_pos = self._morning_session(extra_high=D('20300'))
        self.assertIsNone(ds18_signal(sess_bad_pos, 45))

        # drift < 5.5 * med (109 < 110) -> None.
        sess_weak_drift = self._morning_session(bar45_open=D('20100'), bar45_high=D('20115'), bar45_low=D('20095'), bar45_close=D('20109'))
        self.assertIsNone(ds18_signal(sess_weak_drift, 45))

    def test_warmup_blocks_t_under_10(self):
        # Only 10 bars (t=0..9) with missing leading minutes so bar t=9 has minute_idx=45.
        bars = _make_flat_bars(36, 45, price=D('20000'), half_range=D('10'))
        bars.append(IntradayBar(45, D('20110'), D('20125'), D('20105'), D('20120')))
        sess = IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars))
        self.assertEqual(sess.bars[9].minute_idx, 45)
        self.assertIsNone(ds18_signal(sess, 9))

    def test_afternoon_short_window_strict_drift_once_per_day_and_settlement(self):
        # Normal day (300m): m_rem in [120, 150] -> minute_idx in [150, 180].
        bars = _make_flat_bars(0, 185, price=D('20000'), half_range=D('10'))
        # Put weak close at minute 149 (m_rem=151 > 150 -> outside window -> None).
        bars[149] = IntradayBar(149, D('19950'), D('19960'), D('19940'), D('19945'))
        # At minute 150 (m_rem=150): close == o0 - 2*med = 19960 (not strictly < -> None).
        bars[150] = IntradayBar(150, D('19960'), D('19970'), D('19950'), D('19960'))
        # At minute 151 (m_rem=149): close = 19955 < 19960, run_lo=19940, run_hi=20010, pos=15/70=0.214 <= 0.30 -> triggers!
        bars[151] = IntradayBar(151, D('19955'), D('19965'), D('19945'), D('19955'))
        # At minute 152: also meets condition, but afternoon leg is once-per-day -> None!
        bars[152] = IntradayBar(152, D('19950'), D('19960'), D('19940'), D('19950'))
        sess = IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars))

        self.assertIsNone(ds18_signal(sess, 149))
        self.assertIsNone(ds18_signal(sess, 150))
        sig = ds18_signal(sess, 151)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, -1)
        self.assertEqual(sig.leg, 'ds18_aft_S')
        self.assertEqual(sig.stop_distance, D('200'))
        self.assertIsNone(sig.max_hold_bars)
        self.assertIsNone(ds18_signal(sess, 152))

        # Causality: mutating future bar 160 does not change bar 151 signal.
        mutated = list(bars)
        mutated[160] = IntradayBar(160, D('25000'), D('26000'), D('15000'), D('25000'))
        self.assertEqual(ds18_signal(IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(mutated)), 151), sig)

        # Settlement day (285m): minute 142 has m_rem = 143 (in [120, 150]) -> triggers; minute 166 has m_rem = 119 -> None.
        settle_bars = _make_flat_bars(0, 170, price=D('20000'), half_range=D('10'))
        settle_bars[142] = IntradayBar(142, D('19955'), D('19965'), D('19945'), D('19955'))
        settle_sess = IntradaySession(date(2026, 4, 15), True, SETTLEMENT_MINUTES, tuple(settle_bars))
        settle_sig = ds18_signal(settle_sess, 142)
        self.assertIsNotNone(settle_sig)
        self.assertEqual(settle_sig.leg, 'ds18_aft_S')

        late_bars = _make_flat_bars(0, 170, price=D('20000'), half_range=D('10'))
        late_bars[166] = IntradayBar(166, D('19955'), D('19965'), D('19945'), D('19955'))
        late_sess = IntradaySession(date(2026, 4, 15), True, SETTLEMENT_MINUTES, tuple(late_bars))
        self.assertIsNone(ds18_signal(late_sess, 166))


class SizingAndStopRoundingTests(unittest.TestCase):
    def test_stop_price_rounds_outward_for_long_and_short(self):
        self.assertEqual(ds18_stop_price(D('20001'), D('155.5'), 1), D('19845'))
        self.assertEqual(ds18_stop_price(D('19999'), D('155.5'), -1), D('20155'))
        self.assertEqual(ds18_stop_price(D('20001'), D('200'), 1), D('19801'))

    def test_contracts_for_1pct_risk_and_margin_cap(self):
        # Capital 1,000,000 -> 1% budget = 10,000. entry_ref=20000, stop=19801 (dist=199).
        # Per contract loss at stop = 199*10 + 2*1*10 + fee_tax(20000,1) + fee_tax(19801,1) = 1990 + 20 + 34 + 34 = 2078.
        # q=4 -> dist=7960, slip=80, fee_tax(20000,4)=ceil(120+16)=136, fee_tax(19801,4)=ceil(120+15.8408)=136 -> total=8312 <= 10000.
        # q=5 -> dist=9950, slip=100, fees=170+170=340 -> total=10390 > 10000 -> contracts = 4.
        q = ds18_contracts_for(D('1000000'), D('20000'), D('19801'), 1, risk_fraction=DEFAULT_RISK_FRACTION)
        self.assertEqual(q, 4)
        self.assertLessEqual(ds18_loss_at_stop(D('20000'), D('19801'), q), D('10000'))
        self.assertGreater(ds18_loss_at_stop(D('20000'), D('19801'), q + 1), D('10000'))

        # Tight stop where margin cap (50% of 1,000,000 / (15% * 20000 * 10) = 500,000 / 30,000 = 16) caps below risk cap.
        q_margin = ds18_contracts_for(D('1000000'), D('20000'), D('19990'), 1, risk_fraction=DEFAULT_RISK_FRACTION)
        self.assertEqual(q_margin, 16)

        # Very wide stop where 1 contract exceeds 1% budget -> 0 contracts.
        self.assertEqual(ds18_contracts_for(D('1000000'), D('20000'), D('18500'), 1, risk_fraction=DEFAULT_RISK_FRACTION), 0)


class RunDs18ExecutionTests(unittest.TestCase):
    def _morning_long_day(self, day: date = date(2026, 4, 7)) -> list[IntradayBar]:
        bars = _make_flat_bars(0, NORMAL_MINUTES, price=D('20000'), half_range=D('10'))
        # Signal bar at minute 45: med=20, close=20120 -> ds18_morn_L, stop_distance=200.
        bars[45] = IntradayBar(45, D('20110'), D('20125'), D('20105'), D('20120'))
        # Keep subsequent bars safe above stop (19921) until time_exit at bar 141.
        for m in range(46, NORMAL_MINUTES):
            bars[m] = IntradayBar(m, D('20120'), D('20130'), D('20110'), D('20120'))
        return bars

    def test_morning_entry_slippage_stop_and_95_bar_time_exit(self):
        bars = self._morning_long_day()
        # Entry at bar 46 open = 20120 -> entry_fill = 20121, stop = 20121 - 200 = 19921.
        # 95 bars held: entry_idx=46 -> bars_held = i - 46 + 1 == 95 at i=140 -> exits at bar 141 open.
        bars[141] = IntradayBar(141, D('20250'), D('20260'), D('20240'), D('20250'))
        sess = IntradaySession(day := date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars))
        res = run_ds18((sess,), capital=DEFAULT_CAPITAL)

        self.assertEqual(len(res.trades), 1)
        tr = res.trades[0]
        expected_qty = ds18_contracts_for(DEFAULT_CAPITAL, D('20120'), D('19921'), 1)
        expected_entry = D('20120') + SLIPPAGE_POINTS
        expected_exit = D('20250') - SLIPPAGE_POINTS
        expected_pnl = (
            (expected_exit - expected_entry) * POINT_VALUE * expected_qty - fee_tax(expected_entry, expected_qty) - fee_tax(expected_exit, expected_qty)
        )

        self.assertEqual(tr.leg, 'ds18_morn_L')
        self.assertEqual(tr.side, 1)
        self.assertEqual(tr.quantity, expected_qty)
        self.assertEqual(tr.entry_date, day)
        self.assertEqual(tr.exit_date, day)
        self.assertEqual(tr.entry_minute, 46)
        self.assertEqual(tr.exit_minute, 141)
        self.assertEqual(tr.entry_fill, expected_entry)
        self.assertEqual(tr.stop, D('19921'))
        self.assertEqual(tr.exit_fill, expected_exit)
        self.assertEqual(tr.reason, 'time_exit')
        self.assertEqual(tr.net_pnl, expected_pnl)
        self.assertEqual(tr.points, expected_exit - expected_entry)
        self.assertEqual(res.final_capital, DEFAULT_CAPITAL + expected_pnl)
        self.assertEqual(res.net_pnl, expected_pnl)
        self.assertEqual(res.max_drawdown, D('0'))

    def test_stop_touch_on_entry_bar_and_gap_through_on_later_bar(self):
        # Case 1: Entry bar itself touches stop -> fills at stop - 1, reason='stop'.
        bars_entry_stop = self._morning_long_day()
        bars_entry_stop[46] = IntradayBar(46, D('20120'), D('20125'), D('19921'), D('20000'))
        res1 = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars_entry_stop)),))
        self.assertEqual(len(res1.trades), 1)
        self.assertEqual(res1.trades[0].exit_minute, 46)
        self.assertEqual(res1.trades[0].exit_fill, D('19920'))
        self.assertEqual(res1.trades[0].reason, 'stop')

        # Case 2: Subsequent bar gaps below stop (open=19850 <= 19921) -> fills at open - 1 = 19849, reason='stop'.
        bars_gap = self._morning_long_day()
        bars_gap[50] = IntradayBar(50, D('19850'), D('19900'), D('19840'), D('19880'))
        res2 = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars_gap)),))
        self.assertEqual(len(res2.trades), 1)
        self.assertEqual(res2.trades[0].exit_minute, 50)
        self.assertEqual(res2.trades[0].exit_fill, D('19849'))
        self.assertEqual(res2.trades[0].reason, 'stop')
        self.assertGreater(res2.max_drawdown, D('0'))

    def test_forced_close_normal_settlement_and_tail_missing(self):
        # Afternoon short triggers at minute 150 -> enters at 151 -> held to forced close at minute 295 (m_rem=5).
        bars = _make_flat_bars(0, NORMAL_MINUTES, price=D('20000'), half_range=D('10'))
        bars[150] = IntradayBar(150, D('19955'), D('19965'), D('19945'), D('19955'))
        for m in range(151, NORMAL_MINUTES):
            bars[m] = IntradayBar(m, D('19955'), D('19965'), D('19945'), D('19955'))
        bars[295] = IntradayBar(295, D('19900'), D('19910'), D('19890'), D('19900'))

        res_norm = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars)),))
        self.assertEqual(len(res_norm.trades), 1)
        tr = res_norm.trades[0]
        self.assertEqual(tr.leg, 'ds18_aft_S')
        self.assertEqual(tr.side, -1)
        self.assertEqual(tr.entry_minute, 151)
        self.assertEqual(tr.exit_minute, 295)
        self.assertEqual(tr.entry_fill, D('19954'))
        self.assertEqual(tr.exit_fill, D('19901'))
        self.assertEqual(tr.reason, 'forced_close')

        # Settlement day (285m): forced close at minute 280 (m_rem=5).
        settle_bars = list(bars[:SETTLEMENT_MINUTES])
        settle_bars[280] = IntradayBar(280, D('19910'), D('19920'), D('19900'), D('19910'))
        res_settle = run_ds18((IntradaySession(date(2026, 4, 15), True, SETTLEMENT_MINUTES, tuple(settle_bars)),))
        self.assertEqual(len(res_settle.trades), 1)
        self.assertEqual(res_settle.trades[0].exit_minute, 280)
        self.assertEqual(res_settle.trades[0].exit_fill, D('19911'))
        self.assertEqual(res_settle.trades[0].reason, 'forced_close')

        # Tail missing (session ends at minute 290, no bar with m_rem <= 5) -> forced_close_tail_missing at last close.
        tail_bars = list(bars[:291])
        tail_bars[-1] = IntradayBar(290, D('19920'), D('19930'), D('19910'), D('19915'))
        res_tail = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(tail_bars)),))
        self.assertEqual(len(res_tail.trades), 1)
        self.assertEqual(res_tail.trades[0].exit_minute, 290)
        self.assertEqual(res_tail.trades[0].exit_fill, D('19916'))
        self.assertEqual(res_tail.trades[0].reason, 'forced_close_tail_missing')
        self.assertEqual(res_tail.forced_close_missing, 1)

    def test_missing_entry_bar_no_entry_last_30_min_and_single_position(self):
        # Missing bar 46 voids market entry from bar 45 signal.
        bars_missing = [b for b in self._morning_long_day() if b.minute_idx != 46]
        res_miss = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars_missing)),))
        self.assertEqual(len(res_miss.trades), 0)
        self.assertEqual(res_miss.entry_bar_missing, 1)

        # Single position: drop 20 bars between 60..79 so morning trade (entered at 46) is still open at minute 150
        # when afternoon short conditions occur; afternoon signal must NOT open a second trade.
        bars_overlap = [b for b in self._morning_long_day() if not (60 <= b.minute_idx < 80)]
        # Make minute 150 weak (close 19955 < o0 - 2*med = 19960 while staying above morning stop 19921).
        for idx, b in enumerate(bars_overlap):
            if b.minute_idx == 150:
                bars_overlap[idx] = IntradayBar(150, D('19955'), D('19965'), D('19945'), D('19955'))
            elif b.minute_idx > 150:
                bars_overlap[idx] = IntradayBar(b.minute_idx, D('19955'), D('19965'), D('19945'), D('19955'))
        res_single = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars_overlap)),))
        self.assertEqual(len(res_single.trades), 1)
        self.assertEqual(res_single.trades[0].leg, 'ds18_morn_L')

        # No new entry within last 30 min: bar 45 has m_rem=31 so entry bar 46 has m_rem=30 (not > 30) -> blocked.
        short_sess_bars = self._morning_long_day()[:76]
        res_late = run_ds18((IntradaySession(date(2026, 4, 7), False, 76, tuple(short_sess_bars)),))
        self.assertEqual(len(res_late.trades), 0)

    def test_validation_errors(self):
        with self.assertRaises(DomainError):
            run_ds18((), capital=D('0'))
        with self.assertRaises(DomainError):
            run_ds18((), capital=D('-1000'))
        with self.assertRaises(DomainError):
            run_ds18((), capital=DEFAULT_CAPITAL, risk_fraction=D('0'))
        with self.assertRaises(DomainError):
            run_ds18((), capital=DEFAULT_CAPITAL, risk_fraction=D('0.06'))

    def test_qa_mutations_non_gap_stop_exact_boundaries_sizing_ref_compounding_and_warmup(self):
        # M5: Subsequent bar (not entry bar) touches stop WITHOUT gap-through -> fills at stop - side * 1.
        bars_touch = self._morning_long_day()
        bars_touch[55] = IntradayBar(55, D('20050'), D('20060'), D('19910'), D('20000'))  # open > 19921 >= low
        res_touch = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(bars_touch)),))
        self.assertEqual(len(res_touch.trades), 1)
        self.assertEqual(res_touch.trades[0].exit_minute, 55)
        self.assertEqual(res_touch.trades[0].exit_fill, D('19920'))  # 19921 - 1
        self.assertEqual(res_touch.trades[0].reason, 'stop')

        # M12 & M19: Exact boundaries med_bps == 5.5 and pos == 0.75 trigger morning LONG.
        # Set med = 11 (half_range = 5.5), close = 20000 -> med_bps = (11 / 20000) * 10000 = 5.5 exact.
        # Set o0 = 19939 -> drift = 20000 - 19939 = 61 >= 5.5 * 11 = 60.5.
        # Set run_lo = 19925, run_hi = 20025 (span = 100) -> pos = (20000 - 19925) / 100 = 0.75 exact.
        exact_bars = [IntradayBar(m, D('19939'), D('19944.5'), D('19933.5'), D('19939')) for m in range(45)]
        exact_bars[10] = IntradayBar(10, D('19939'), D('19944.5'), D('19925'), D('19939'))  # sets run_lo = 19925
        exact_bars[20] = IntradayBar(20, D('19939'), D('20025'), D('19939'), D('19939'))  # sets run_hi = 20025
        exact_bars.append(IntradayBar(45, D('19995'), D('20005.5'), D('19994.5'), D('20000')))
        exact_sess = IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(exact_bars))
        sig_exact = ds18_signal(exact_sess, 45)
        self.assertIsNotNone(sig_exact)
        self.assertEqual(sig_exact.leg, 'ds18_morn_L')
        # Just below pos == 0.75 (run_hi = 20026 -> pos = 75/101 < 0.75) -> None.
        below_pos_bars = list(exact_bars)
        below_pos_bars[20] = IntradayBar(20, D('19939'), D('20026'), D('19939'), D('19939'))
        self.assertIsNone(ds18_signal(IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(below_pos_bars)), 45))
        # Just below med_bps == 5.5 (close = 20001 -> med_bps = 11/20001*10000 < 5.5) -> None.
        below_vol_bars = list(exact_bars)
        below_vol_bars[45] = IntradayBar(45, D('19995'), D('20006.5'), D('19995.5'), D('20001'))
        self.assertIsNone(ds18_signal(IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(below_vol_bars)), 45))

        # M23: Settlement day (285m) at minute_idx == 141 (m_rem == 144, inside [120, 150], but mi < 142) -> None.
        settle_141 = _make_flat_bars(0, 170, price=D('20000'), half_range=D('10'))
        settle_141[141] = IntradayBar(141, D('19955'), D('19965'), D('19945'), D('19955'))
        self.assertIsNone(ds18_signal(IntradaySession(date(2026, 4, 15), True, SETTLEMENT_MINUTES, tuple(settle_141)), 141))

        # M16: Engine warmup i >= 10 inside run_ds18: bars[9] at minute 45 does NOT enter; bars[10] at minute 45 DOES enter.
        base_morn = self._morning_long_day()
        warmup_blocked = [b for b in base_morn if b.minute_idx >= 36]  # minute 45 sits at index i == 9 (< 10)
        self.assertEqual(warmup_blocked[9].minute_idx, 45)
        self.assertEqual(len(run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(warmup_blocked)),)).trades), 0)
        warmup_allowed = [b for b in base_morn if b.minute_idx >= 35]  # minute 45 sits at index i == 10 (>= 10)
        self.assertEqual(warmup_allowed[10].minute_idx, 45)
        self.assertEqual(len(run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(warmup_allowed)),)).trades), 1)

        # M7: Position sizing uses bar open (ref_entry = 20120), NOT entry_fill (20121).
        # At stop = 19921: loss(20120, 19921, 1) = 199*10 + 20 + fee_tax(20120,1) + fee_tax(19921,1) = 2010 + 35 + 34 = 2079.
        # Whereas loss(20121, 19921, 1) = 200*10 + 20 + 35 + 34 = 2089.
        # Choose capital = 208,000 -> 1% budget = 2,080: fits at ref_entry=20120 (2079 <= 2080 -> qty=1)
        # but would yield qty=0 if erroneously sized with entry_fill=20121 (2089 > 2080).
        self.assertEqual(ds18_loss_at_stop(D('20120'), D('19921'), 1), D('2079'))
        self.assertEqual(ds18_loss_at_stop(D('20121'), D('19921'), 1), D('2089'))
        res_ref = run_ds18((IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(base_morn)),), capital=D('208000'))
        self.assertEqual(len(res_ref.trades), 1)
        self.assertEqual(res_ref.trades[0].quantity, 1)

        # M8: Multi-session equity compounding increases day-2 contract count after day-1 profit.
        day1_bars = self._morning_long_day()
        day1_bars[141] = IntradayBar(141, D('23000'), D('23010'), D('22990'), D('23000'))  # large day-1 profit
        day2_bars = self._morning_long_day()
        res_comp = run_ds18(
            (
                IntradaySession(date(2026, 4, 7), False, NORMAL_MINUTES, tuple(day1_bars)),
                IntradaySession(date(2026, 4, 8), False, NORMAL_MINUTES, tuple(day2_bars)),
            ),
            capital=D('1000000'),
        )
        self.assertEqual(len(res_comp.trades), 2)
        q1 = ds18_contracts_for(D('1000000'), D('20120'), D('19921'), 1)
        q2 = ds18_contracts_for(D('1000000') + res_comp.trades[0].net_pnl, D('20120'), D('19921'), 1)
        self.assertGreater(q2, q1)
        self.assertEqual(res_comp.trades[0].quantity, q1)
        self.assertEqual(res_comp.trades[1].quantity, q2)


if __name__ == '__main__':
    unittest.main()
