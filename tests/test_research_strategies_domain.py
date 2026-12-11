"""Research strategy models (ES10, ES18) on synthetic TMF day sessions: session building, fills, sizing and exits."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest

from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.research_strategies import (
    NORMAL_MINUTES,
    SETTLEMENT_MINUTES,
    Minute,
    Session,
    SessionSet,
    _Daily,
    build_sessions,
    contracts_for,
    fee_tax,
    run_model,
    session_closed,
)
from quantlab.trading.domain.validation import DomainError

D = Decimal
UTC = timezone.utc


def bar(day, minute, o, h, l, c, *, session='DAY', volume=10):
    start = datetime(day.year, day.month, day.day, 0, 45, tzinfo=UTC) + timedelta(minutes=minute)
    return LiveBar('TAIFEX:TMFR1', start, start + timedelta(minutes=1), day, session, D(o), D(h), D(l), D(c), volume, True)


def session(day, o, h, l, c, *, settlement=False, volume=10, minutes=None):
    """A session whose first minute opens at o, one minute prints h, one prints l and the last closes at c."""
    n = minutes or (SETTLEMENT_MINUTES if settlement else NORMAL_MINUTES)
    o, h, l, c = D(o), D(h), D(l), D(c)
    rows = []
    for i in range(n):
        price = (o + (c - o) * i / (n - 1)).to_integral_value()
        hi, lo = max(price, o if i == 0 else price), min(price, o if i == 0 else price)
        if i == n // 3:
            hi = h
        if i == 2 * n // 3:
            lo = l
        rows.append(Minute(i, price if i else o, max(hi, price), min(lo, price), price if i < n - 1 else c, volume))
    return Session(day, settlement, tuple(rows))


def days(count, start=date(2026, 1, 5)):
    out, day = [], start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def rising(count, *, base=20000, step=10, width=80):
    """count sessions drifting up, each closing in the upper half of its range (no mean-reversion signal)."""
    out = []
    for i, day in enumerate(days(count)):
        o = base + i * step
        out.append(session(day, o, o + width, o - width // 2, o + width // 2))
    return out


class SessionBuildingTests(unittest.TestCase):
    def test_night_minutes_ignored_and_settlement_cut_at_1330(self):
        day, settle = date(2026, 3, 18), date(2026, 3, 18)
        minutes = [bar(day, i, 100, 101, 99, 100) for i in range(NORMAL_MINUTES)] + [bar(day, 0, 1, 2, 1, 1, session='NIGHT')]
        built = build_sessions(minutes, frozenset({settle}))
        self.assertEqual(len(built.sessions), 1)
        self.assertTrue(built.sessions[0].settlement)
        self.assertEqual(len(built.sessions[0].minutes), SETTLEMENT_MINUTES)

    def test_session_under_60_percent_is_skipped(self):
        a, b = date(2026, 3, 2), date(2026, 3, 3)
        minutes = [bar(a, i, 100, 101, 99, 100) for i in range(NORMAL_MINUTES)] + [bar(b, i, 100, 101, 99, 100) for i in range(179)]
        built = build_sessions(minutes, frozenset())
        self.assertEqual([s.trade_date for s in built.sessions], [a])
        self.assertEqual(built.skipped, (b,))
        exactly = [bar(b, i, 100, 101, 99, 100) for i in range(180)]
        self.assertEqual(len(build_sessions(exactly, frozenset()).sessions), 1)


class CostAndSizingTests(unittest.TestCase):
    def test_fee_tax_rounds_up_per_side(self):
        # 30 TWD + 22,000 x 10 x 0.00002 = 34.4 -> 35 for one contract; 3 contracts -> 90 + 13.2 -> 104
        self.assertEqual(fee_tax(D('22000'), 1), D('35'))
        self.assertEqual(fee_tax(D('22000'), 3), D('104'))

    def test_contracts_for_respects_risk_and_margin(self):
        self.assertEqual(contracts_for(D('1000000'), D('5000'), D('22000')), 6)  # 30,000 / 5,000
        self.assertEqual(contracts_for(D('1000000'), D('100'), D('22000')), 15)  # margin: 500,000 / 33,000
        self.assertEqual(contracts_for(D('0'), D('100'), D('22000')), 0)

    def test_session_closed_uses_settlement_close(self):
        day = date(2026, 12, 16)
        at = datetime(2026, 12, 16, 5, 35, tzinfo=UTC)  # 13:35 Taipei
        self.assertTrue(session_closed(day, True, at))
        self.assertFalse(session_closed(day, False, at))


class RollNeutralisationTests(unittest.TestCase):
    def test_gap_after_settlement_is_removed_only_from_then_on(self):
        ds = days(3)
        s = [session(ds[0], 100, 110, 90, 100), session(ds[1], 100, 110, 90, 105, settlement=True), session(ds[2], 155, 160, 150, 158)]
        d = _Daily(s)
        # At the settlement day itself the next day's gap is not known yet.
        self.assertEqual(d.adj(d.C, 0, 1), D('100'))
        # After the roll, earlier prices move by the gap 155 - 105 = 50 and the current contract stays real.
        self.assertEqual(d.adj(d.C, 1, 2), D('155'))
        self.assertEqual(d.adj(d.C, 2, 2), D('158'))
        self.assertEqual(d.tr(2, 2), D('10'))  # true range sees no artificial gap


class ModelTests(unittest.TestCase):
    def leg1_setup(self):
        s = rising(90)
        prev = s[-1]
        d1, d2, d3 = days(93)[-3:]
        # A weak close at the bottom of a wide range, still above the 20-day average: leg 1 long.
        weak = session(d1, prev.close + 150, prev.close + 160, prev.close - 20, prev.close - 10)
        entry = session(d2, weak.close + 5, weak.close + 200, weak.close, weak.close + 190)  # closes above the weak day's high
        after = session(d3, entry.close + 3, entry.close + 30, entry.close - 10, entry.close + 10)
        return s + [weak, entry, after], weak, entry, after

    def test_leg1_entry_next_open_stop_and_rule_exit(self):
        sessions, weak, entry, after = self.leg1_setup()
        result = run_model(SessionSet(tuple(sessions), ()), 'ES10')
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual((trade.leg, trade.side, trade.entry_date), ('leg1', 1, entry.trade_date))
        self.assertEqual(trade.entry_fill, entry.open + 1)
        d = _Daily(sessions)
        k = len(sessions) - 3
        self.assertEqual(trade.stop, (trade.entry_fill - 2 * d.atr14(k)).to_integral_value(rounding='ROUND_FLOOR'))
        # Rule exit (close above the previous high) fills at the next open minus one point.
        self.assertEqual((trade.exit_date, trade.exit_minute, trade.reason), (after.trade_date, 0, 'rule_exit'))
        self.assertEqual(trade.exit_fill, after.open - 1)
        loss = lambda q: abs(entry.open - trade.stop) * 10 * q + fee_tax(entry.open, q) + fee_tax(trade.stop, q) + 20 * q
        self.assertLessEqual(loss(trade.quantity), D('30000'))
        self.assertGreater(loss(trade.quantity + 1), D('30000'))
        gross = (trade.exit_fill - trade.entry_fill) * 10 * trade.quantity
        self.assertEqual(trade.net_pnl, gross - fee_tax(trade.entry_fill, trade.quantity) - fee_tax(trade.exit_fill, trade.quantity))

    def test_next_action_reports_entry_before_it_happens(self):
        sessions, weak, _entry, _after = self.leg1_setup()
        cut = sessions[: sessions.index(weak) + 1]
        result = run_model(SessionSet(tuple(cut), ()), 'ES10')
        self.assertEqual(result.trades, ())
        self.assertIsNone(result.position)
        self.assertEqual((result.action.kind, result.action.side, result.action.leg), ('ENTER', 1, 'leg1'))
        self.assertGreater(result.action.risk_per_contract, 0)

    def test_settlement_day_flattens_at_the_1325_minute(self):
        sessions, weak, entry, _after = self.leg1_setup()
        settle = session(entry.trade_date, entry.open, entry.open + 40, entry.open - 20, entry.open + 30, settlement=True)
        cut = sessions[: sessions.index(weak) + 1] + [settle]
        result = run_model(SessionSet(tuple(cut), ()), 'ES10')
        trade = result.trades[0]
        self.assertEqual((trade.reason, trade.exit_minute), ('settlement_forced_close', SETTLEMENT_MINUTES - 5))
        self.assertEqual(trade.exit_fill, settle.minutes[SETTLEMENT_MINUTES - 5].open - 1)

    def test_stop_gap_and_intraday_stop(self):
        sessions, weak, entry, _after = self.leg1_setup()
        base = sessions[: sessions.index(weak) + 1]
        flat = session(entry.trade_date, entry.open, entry.open + 5, entry.open - 5, entry.open)
        crash = session(days(94)[-1], entry.open - 2000, entry.open - 1990, entry.open - 2100, entry.open - 2050)
        trade = run_model(SessionSet(tuple(base + [flat, crash]), ()), 'ES10').trades[0]
        self.assertEqual((trade.reason, trade.exit_fill), ('stop_gap', crash.open - 1))
        # The minutes keep opening above the stop; one minute's low trades through it.
        slide = session(entry.trade_date, entry.open, entry.open + 5, entry.open - 3000, entry.open)
        trade = run_model(SessionSet(tuple(base + [slide]), ()), 'ES10').trades[0]
        self.assertEqual((trade.reason, trade.exit_fill), ('stop', trade.stop - 1))

    def test_skipped_session_in_between_flattens_and_voids_entry(self):
        sessions, weak, entry, after = self.leg1_setup()
        base = sessions[: sessions.index(weak) + 1]
        skipped_day = weak.trade_date + timedelta(days=1)
        later = session(entry.trade_date + timedelta(days=1), entry.open, entry.high, entry.low, entry.close)
        result = run_model(SessionSet(tuple(base + [later]), (skipped_day,)), 'ES10')
        self.assertEqual(result.trades, ())  # the pending entry is void when a low-data session lies in between

    def test_es18_volume_climax_leg_comes_first(self):
        s = rising(90)
        prev = s[-1]
        d1, d2 = days(92)[-2:]
        # Long black candle on 3x volume that also closes weak above the average (leg 1 would fire too).
        climax = session(d1, prev.close + 150, prev.close + 160, prev.close - 20, prev.close - 10, volume=30)
        nxt = session(d2, climax.close, climax.close + 10, climax.close - 10, climax.close + 5)
        es18 = run_model(SessionSet(tuple(s + [climax, nxt]), ()), 'ES18')
        es10 = run_model(SessionSet(tuple(s + [climax, nxt]), ()), 'ES10')
        self.assertEqual(es18.position.leg, 'leg5')
        self.assertEqual(es18.position.max_hold, 2)
        self.assertEqual(es10.position.leg, 'leg1')

    def test_no_signal_during_warmup_and_unknown_id_refused(self):
        self.assertEqual(run_model(SessionSet(tuple(rising(60)), ()), 'ES10').action.kind, 'NONE')
        with self.assertRaises(DomainError):
            run_model(SessionSet((), ()), 'ES99')
        with self.assertRaises(DomainError):
            run_model(SessionSet((), ()), 'ES10', risk_fraction=D('0.2'))


if __name__ == '__main__':
    unittest.main()
