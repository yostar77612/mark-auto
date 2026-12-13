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
    """A session whose first minute opens at o, one minute prints h, one prints l and the last closes at c.

    Every other minute trades one point either side of a straight path from o to c, so the median one-minute range is
    2 points, as on a real day; the session's extremes stay h and l."""
    n = minutes or (SETTLEMENT_MINUTES if settlement else NORMAL_MINUTES)
    o, h, l, c = D(o), D(h), D(l), D(c)
    rows = []
    for i in range(n):
        price = (o + (c - o) * i / (n - 1)).to_integral_value()
        first, last = (o if i == 0 else price), (c if i == n - 1 else price)
        hi, lo = min(max(first, last) + 1, h), max(min(first, last) - 1, l)
        if i == n // 3:
            hi = h
        if i == 2 * n // 3:
            lo = l
        rows.append(Minute(i, first, max(hi, first, last), min(lo, first, last), last, volume))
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


def _stop(fill, distance):
    return (fill - distance).to_integral_value(rounding='ROUND_FLOOR')


class SessionBuildingTests(unittest.TestCase):
    def test_night_minutes_ignored_and_settlement_cut_at_1330(self):
        day = date(2026, 3, 18)
        # Day minute 100 is missing; a NIGHT row stamped at the same clock minute must not fill the hole.
        minutes = [bar(day, i, 100, 101, 99, 100) for i in range(300) if i != 100] + [bar(day, 100, 1, 2, 1, 1, session='NIGHT')]
        built = build_sessions(minutes, frozenset({day}))
        self.assertEqual(len(built.sessions), 1)
        self.assertTrue(built.sessions[0].settlement)
        self.assertEqual(len(built.sessions[0].minutes), 284)  # 08:45-13:29 is 285 minutes, minus the hole
        self.assertEqual(built.sessions[0].minutes[-1].index, 284)
        self.assertNotIn(100, [m.index for m in built.sessions[0].minutes])
        self.assertEqual(built.settlement_days, frozenset({day}))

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

    def test_gap_is_removed_when_the_settlement_session_is_missing(self):
        ds = days(3)
        s = [session(ds[0], 100, 110, 90, 100), session(ds[2], 155, 160, 150, 158)]  # ds[1] (settlement) not stored
        self.assertEqual(_Daily(s).adj(_Daily(s).C, 0, 1), D('100'))  # without the settlement date: no roll known
        d = _Daily(s, frozenset({ds[1]}))
        self.assertEqual(d.adj(d.C, 0, 1), D('155'))
        self.assertEqual(d.adj(d.C, 1, 1), D('158'))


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
        self.assertEqual((trade.reason, trade.exit_minute), ('settlement_forced_close', 280))  # the 13:25 minute
        self.assertEqual(trade.exit_fill, settle.minutes[280].open - 1)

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

    def held_setup(self, flats=0):
        """A leg-1 long opened on a quiet session that neither stops out nor exits by rule, then ``flats`` quiet sessions."""
        sessions, weak, _entry, _after = self.leg1_setup()
        base = sessions[: sessions.index(weak) + 1]
        dates = days(91 + 2 + flats + 3)[91:]
        price = weak.close + 5
        quiet = [session(dates[i], price, price + 5, price - 5, price) for i in range(1 + flats)]
        return base, quiet, dates[1 + flats :]

    def test_skipped_session_in_between_voids_a_pending_entry(self):
        base, quiet, _rest = self.held_setup()
        control = run_model(SessionSet(tuple(base + quiet), ()), 'ES10')
        self.assertIsNotNone(control.position)  # without the gap the entry fills
        late = session(quiet[0].trade_date + timedelta(days=1), quiet[0].open, quiet[0].high, quiet[0].low, quiet[0].close)
        voided = run_model(SessionSet(tuple(base + [late]), (quiet[0].trade_date,)), 'ES10')
        self.assertIsNone(voided.position)
        self.assertEqual(voided.trades, ())

    def test_skipped_session_in_between_flattens_a_position(self):
        base, quiet, rest = self.held_setup()
        later = session(rest[1], quiet[0].close, quiet[0].close + 5, quiet[0].close - 5, quiet[0].close)
        result = run_model(SessionSet(tuple(base + quiet + [later]), (rest[0],)), 'ES10')
        trade = result.trades[0]
        self.assertEqual((trade.reason, trade.exit_date, trade.exit_minute), ('skipped_session_exit', rest[1], 0))
        self.assertEqual(trade.exit_fill, later.open - 1)
        self.assertIsNone(result.position)

    def test_missing_settlement_session_flattens_a_position(self):
        base, quiet, rest = self.held_setup()
        later = session(rest[1], quiet[0].close, quiet[0].close + 5, quiet[0].close - 5, quiet[0].close)
        held = run_model(SessionSet(tuple(base + quiet + [later]), ()), 'ES10')
        self.assertIsNotNone(held.position)  # nothing known between them: the position is simply held
        rolled = run_model(SessionSet(tuple(base + quiet + [later]), (), frozenset({rest[0]})), 'ES10')
        self.assertEqual(rolled.trades[0].reason, 'skipped_session_exit')
        self.assertEqual(rolled.trades[0].exit_fill, later.open - 1)

    def test_max_hold_exit_and_the_action_the_evening_before(self):
        base, quiet, _rest = self.held_setup(flats=3)  # entry session plus three quiet sessions: held 4 of 4
        before = run_model(SessionSet(tuple(base + quiet), ()), 'ES10')
        self.assertEqual((before.position.sessions_held, before.position.max_hold), (4, 4))
        self.assertEqual((before.action.kind, before.action.reason), ('EXIT', 'max_hold'))
        one_less = run_model(SessionSet(tuple(base + quiet[:-1]), ()), 'ES10')
        self.assertEqual(one_less.action.kind, 'HOLD')
        nxt = days(91 + 2 + 3 + 3)[91 + 4]
        last = session(nxt, quiet[-1].close, quiet[-1].close + 5, quiet[-1].close - 5, quiet[-1].close)
        trade = run_model(SessionSet(tuple(base + quiet + [last]), ()), 'ES10').trades[0]
        self.assertEqual((trade.reason, trade.exit_date, trade.exit_fill), ('max_hold', nxt, last.open - 1))

    def test_signal_session_without_a_median_range_refuses_the_entry(self):
        base, quiet, _rest = self.held_setup()
        weak = base[-1]
        thin = Session(weak.trade_date, False, tuple(m for m in weak.minutes if m.index < 210 or m.index == 299))
        self.assertEqual((thin.close, thin.high, thin.low), (weak.close, weak.high, weak.low))
        self.assertIsNone(thin.median_range())
        result = run_model(SessionSet(tuple(base[:-1] + [thin] + quiet), ()), 'ES10')
        self.assertIsNone(result.position)
        self.assertEqual(result.trades, ())

    def test_zero_median_range_refuses_the_entry(self):
        base, quiet, _rest = self.held_setup()
        weak = base[-1]
        self.assertGreater(weak.median_range(), 0)
        # A limit-locked close: the last hour trades at one price, so the median one-minute range is 0.
        locked = Session(
            weak.trade_date,
            False,
            tuple(m if m.index < 240 else Minute(m.index, weak.close, weak.close, weak.close, weak.close, m.volume) for m in weak.minutes),
        )
        self.assertEqual((locked.close, locked.high, locked.low), (weak.close, weak.high, weak.low))
        self.assertEqual(locked.median_range(), 0)
        self.assertIsNotNone(run_model(SessionSet(tuple(base + quiet), ()), 'ES10').position)
        result = run_model(SessionSet(tuple(base[:-1] + [locked] + quiet), ()), 'ES10')
        self.assertIsNone(result.position)
        self.assertEqual(result.trades, ())

    def test_run_model_neutralises_a_roll_whose_settlement_session_is_missing(self):
        s = rising(90)
        prev = s[-1]
        settle, weak_day, entry_day = days(93)[-3:]
        gap = 500  # the new contract opens 500 points above the old one; the settlement session itself is not stored
        weak = session(weak_day, prev.close + gap + 150, prev.close + gap + 160, prev.close + gap - 20, prev.close + gap - 10)
        quiet = session(entry_day, weak.close + 5, weak.close + 10, weak.close, weak.close + 5)
        ss = tuple(s + [weak, quiet])
        position = run_model(SessionSet(ss, (), frozenset({settle})), 'ES10').position
        k = len(s)
        adjusted, raw = 2 * _Daily(ss, frozenset({settle})).atr14(k), 2 * _Daily(ss).atr14(k)
        self.assertNotEqual(_stop(position.entry_fill, raw), _stop(position.entry_fill, adjusted))
        self.assertEqual(position.stop, _stop(position.entry_fill, adjusted))

    def test_margin_cap_limits_contracts_when_risk_would_allow_more(self):
        base, quiet, _rest = self.held_setup()
        result = run_model(SessionSet(tuple(base + quiet), ()), 'ES10', risk_fraction=D('0.05'))
        cap = int(D('500000') / (D('0.15') * quiet[0].open * 10))
        self.assertEqual(result.position.quantity, cap)
        loss = (
            abs(quiet[0].open - result.position.stop) * 10 * (cap + 1)
            + fee_tax(quiet[0].open, cap + 1)
            + fee_tax(result.position.stop, cap + 1)
            + 20 * (cap + 1)
        )
        self.assertLessEqual(loss, D('50000'))  # risk alone would have allowed one more

    def test_warmup_needs_80_sessions_before_a_signal(self):
        for count, expected in ((79, 'NONE'), (80, 'ENTER')):
            s = rising(count)
            prev = s[-1]
            weak = session(days(count + 1)[-1], prev.close + 150, prev.close + 160, prev.close - 20, prev.close - 10)
            self.assertEqual(run_model(SessionSet(tuple(s + [weak]), ()), 'ES10').action.kind, expected, count)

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
