"""Claude independent counterexamples on the 2027 product calendar. Data only."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
import unittest
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, PriceBand, QuantityUnit
from quantlab.trading.runtime.roll_calendar_evidence import CatalogueCut, HistoryCut, Scope, rollover_additions
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar

TZ = ZoneInfo('Asia/Taipei')
P, N = date(2027, 1, 20), date(2027, 1, 21)
E = frozenset()
W = datetime(2027, 1, 19, 9, tzinfo=TZ)


def fut(root, exp, sdk=None, **kw):
    m = exp.strftime('%Y%m')
    f = dict(
        instrument_id=f'{root}:{m}',
        market=Market.INDEX_FUTURE,
        currency='TWD',
        unit=QuantityUnit.CONTRACT,
        lot_size=1,
        multiplier=D(10 if root == 'TMF' else 50),
        tick_size=D(1),
        underlying=root,
        version='v',
        source='S',
        effective_at=W,
        expiry=exp,
        margin=D(35050),
        exchange='TAIFEX',
        delivery_month=m,
    )
    f.update(kw)
    return InstrumentBinding(InstrumentSpec(**f), sdk or root + m)


def stock(code='2330', **kw):
    f = dict(
        instrument_id='TWSE:' + code,
        market=Market.STOCK,
        currency='TWD',
        unit=QuantityUnit.SHARE,
        lot_size=1000,
        multiplier=D(1),
        tick_size=D(1),
        underlying=code,
        version='v',
        source='S',
        effective_at=W,
        exchange='TWSE',
    )
    f.update(kw)
    return InstrumentBinding(InstrumentSpec(**f), code)


JAN, FEB, MAR, APR = P, date(2027, 2, 17), date(2027, 3, 17), date(2027, 4, 21)


class Counter(unittest.TestCase):
    def setUp(self):
        self.base = built_in_calendar()
        self.old = (stock(), fut('TMF', JAN), fut('TMF', FEB), fut('MXF', JAN), fut('MXF', FEB))
        self.add = (fut('TMF', MAR), fut('MXF', MAR))

    def run_(self, now=None, *, old=None, day=P, target=N, base=None, nowbase=None, market=None, key=None, **hist):
        old = old or self.old
        base = base or self.base
        s = Scope(Environment.BROKER_SIMULATION, 'L', ('a',), market)
        if key is None:
            c = automatic_day_calendar(base, tuple(b.spec for b in old if market is None or b.spec.market is market))
            key = c.calendar_id, c.version
        h = HistoryCut(s, day, *(hist.get(k, E) for k in ('orders', 'positions', 'closing_quotes')))
        return rollover_additions(
            CatalogueCut(s, day, base, old), CatalogueCut(s, target, nowbase or base, now if now is not None else (*old, *self.add)), h, key
        )

    def test_control(self):
        self.assertEqual(self.run_(), ('MXF:202703', 'TMF:202703'))
        self.assertEqual(self.run_(market=Market.INDEX_FUTURE), ('MXF:202703', 'TMF:202703'))

    def test_each_single_root_and_many_months(self):
        self.assertEqual(self.run_((*self.old, self.add[0])), ('TMF:202703',))
        self.assertEqual(self.run_((*self.old, self.add[1])), ('MXF:202703',))
        self.assertEqual(len(self.run_((*self.old, *self.add, fut('TMF', APR), fut('MXF', APR), fut('TMF', date(2027, 6, 16))))), 5)

    def test_unsupported_new_contracts(self):
        bad = {
            'TXF': fut('TXF', MAR, multiplier=D(200)),
            'EXF': fut('EXF', MAR, multiplier=D(4000)),
            'exchange': fut('TMF', MAR, exchange='SGX'),
            'multiplier': fut('TMF', MAR, multiplier=D(50)),
            'lot': fut('TMF', MAR, lot_size=2),
            'stock future': fut('CDF', MAR, market=Market.STOCK_FUTURE) if hasattr(Market, 'STOCK_FUTURE') else fut('CDF', MAR),
            'weekly id': fut('TMF', MAR, instrument_id='TMF:202703W1'),
            'weekly root': fut('MX1', MAR),
            'stock': stock('2317'),
        }
        for name, b in bad.items():
            with self.subTest(name):
                self.assertIsNone(self.run_((*self.old, b)))
                self.assertIsNone(self.run_((*self.old, *self.add, b)))
                self.assertIsNone(self.run_((*self.old, *self.add, b), market=Market.INDEX_FUTURE))

    def test_new_contract_already_used_in_any_category_any_root(self):
        for root in ('TMF', 'MXF'):
            for k in ('orders', 'positions', 'closing_quotes'):
                with self.subTest(root=root, k=k):
                    self.assertIsNone(self.run_(**{k: frozenset((('TAIFEX', root, '202703'),))}))

    def test_history_not_covering_the_close_or_unknown(self):
        for k in ('orders', 'positions', 'closing_quotes'):
            for v in (None, set(), (), [], frozenset(('TMF:202703',)), frozenset((('TAIFEX', 'TMF', 202703),)), frozenset((None,))):
                with self.subTest(k=k, v=v):
                    self.assertIsNone(self.run_(**{k: v}))

    def test_expired_or_expiring_new_contract(self):
        for d in (date(2026, 12, 16), date(2027, 1, 13), date(2027, 1, 20), date(2027, 1, 21)):
            with self.subTest(d):
                self.assertIsNone(self.run_((*self.old, fut('TMF', d)), old=self.old))
        old = (stock(), fut('MXF', FEB), fut('TMF', date(2026, 12, 16)))
        for d, ok in ((date(2027, 1, 20), False), (date(2027, 1, 21), False), (date(2027, 1, 22), False)):
            with self.subTest(d, short=True):
                self.assertIsNone(self.run_((*old, fut('TMF', d)), old=old))

    def test_duplicate_months_and_codes(self):
        for b in (
            fut('TMF', MAR, sdk='X', instrument_id='TMF202703'),
            fut('TMF', MAR, sdk='Y', instrument_id='TAIFEX:TMF:202703'),
            fut('TMF', APR, sdk='TMF202702'),
            fut('TMF', date(2027, 2, 24), sdk='Z', instrument_id='TMF202702'),
            self.add[0],
            self.old[1],
        ):
            with self.subTest(b.spec.instrument_id, sdk=b.sdk_code):
                self.assertIsNone(self.run_((*self.old, *self.add, b)))

    def test_removed_or_altered_retained_contract_with_new_one(self):
        for i in range(5):
            rows = list(self.old)
            del rows[i]
            self.assertIsNone(self.run_((*rows, *self.add)), i)
        for i in range(5):
            for kw in (
                dict(margin=D(1)),
                dict(source='q'),
                dict(version='q'),
                dict(tick_size=D('0.5')),
                dict(tick_rule_id='q'),
                dict(calendar_id='q'),
                dict(price_bands=(PriceBand(D(0), None, D(1)),)),
                dict(corporate_action_version='q'),
                dict(underlying='q'),
            ):
                rows = list(self.old)
                rows[i] = replace(rows[i], spec=replace(rows[i].spec, **kw))
                with self.subTest(i=i, kw=kw):
                    self.assertIsNone(self.run_((*rows, *self.add)))
            rows = list(self.old)
            rows[i] = replace(rows[i], sdk_code='q')
            self.assertIsNone(self.run_((*rows, *self.add)), i)
        rows = list(self.old)
        rows[2] = fut('TMF', date(2027, 2, 24))
        self.assertIsNone(self.run_((*rows, *self.add)))

    def test_swap_front_for_new_month_same_count(self):
        self.assertIsNone(self.run_((self.old[0], *self.old[2:], self.add[0])))

    def test_calendar_changes_with_a_new_contract(self):
        b = self.base
        rows = b.sessions
        i = next(k for k, r in enumerate(rows) if r.trade_date == date(2027, 3, 2))
        j = next(k for k, r in enumerate(rows) if r.trade_date == P)
        holiday = TradingSession(date(2027, 3, 1), datetime(2027, 3, 1, 8, 45, tzinfo=TZ), datetime(2027, 3, 1, 13, 45, tzinfo=TZ))
        early = replace(rows[j], closes_at=rows[j].closes_at - timedelta(minutes=30))
        later = replace(rows[i], closes_at=rows[i].closes_at + timedelta(minutes=1))
        night = TradingSession(rows[-1].trade_date, rows[-1].closes_at + timedelta(hours=1), rows[-1].closes_at + timedelta(hours=2), 'NIGHT')
        variants = dict(
            version=replace(b, version='v2'),
            id=replace(b, calendar_id='other'),
            source=replace(b, source='other'),
            less=replace(b, sessions=rows[:i] + rows[i + 1 :]),
            more=replace(b, sessions=rows[:i] + (holiday,) + rows[i:]),
            early=replace(b, sessions=rows[:j] + (early,) + rows[j + 1 :]),
            later=replace(b, sessions=rows[:i] + (later,) + rows[i + 1 :]),
            next_year=replace(b, sessions=(*rows, night)),
            truncated=replace(b, sessions=rows[:-1]),
        )
        for name, v in variants.items():
            with self.subTest(name):
                self.assertIsNone(self.run_(nowbase=v))
                key = automatic_day_calendar(self.base, tuple(x.spec for x in self.old))
                self.assertIsNone(self.run_(base=v, nowbase=self.base, key=(key.calendar_id, key.version)))

    def test_consistent_wrong_calendar_on_both_sides_is_caught_by_the_sealed_id(self):
        key = automatic_day_calendar(self.base, tuple(x.spec for x in self.old))
        v = replace(self.base, sessions=self.base.sessions[:-1])
        self.assertIsNone(self.run_(base=v, nowbase=v, key=(key.calendar_id, key.version)))

    def test_a_wrong_old_cut_cannot_hide_an_earlier_addition(self):
        key = automatic_day_calendar(self.base, tuple(x.spec for x in self.old))
        wrong = (*self.old, self.add[0])
        self.assertIsNone(self.run_((*wrong, self.add[1]), old=wrong, key=(key.calendar_id, key.version)))

    def test_sealed_with_the_new_contract_already_inside(self):
        full = (*self.old, *self.add)
        c = automatic_day_calendar(self.base, tuple(x.spec for x in full))
        self.assertIsNone(self.run_(key=(c.calendar_id, c.version)))
        self.assertIsNone(self.run_(full, old=full))

    def test_malformed_sealed_key(self):
        for key in ((), ('a',), 'x', ['a', 'b'], ('', '')):
            self.assertIsNone(self.run_(key=key), key)
        c = automatic_day_calendar(self.base, tuple(x.spec for x in self.old))
        self.assertIsNone(self.run_(key=[c.calendar_id, c.version]))

    def test_year_change(self):
        old = (stock(), fut('TMF', date(2026, 12, 16)), fut('TMF', JAN))
        now = (*old, fut('TMF', FEB))
        self.assertEqual(self.run_(now, old=old, day=date(2026, 12, 31), target=date(2027, 1, 4)), ('TMF:202702',))
        self.assertIsNone(self.run_(now, old=old, day=date(2026, 12, 31), target=date(2027, 1, 1)))
        old = (stock(), fut('TMF', date(2027, 11, 17)), fut('TMF', date(2027, 12, 15)), fut('MXF', date(2028, 2, 16)))
        self.assertEqual(self.run_((*old, fut('TMF', date(2028, 1, 19))), old=old, day=date(2027, 12, 16), target=date(2027, 12, 17)), ('TMF:202801',))
        self.assertIsNone(self.run_((*old, fut('TMF', date(2028, 1, 19))), old=old, day=date(2027, 12, 30), target=date(2027, 12, 31)))

    def test_long_holiday_next_day_is_the_verified_one(self):
        self.assertEqual(self.run_(day=date(2027, 2, 1), target=date(2027, 2, 11)), ('MXF:202703', 'TMF:202703'))
        for t in (date(2027, 2, 2), date(2027, 2, 3), date(2027, 2, 12)):
            self.assertIsNone(self.run_(day=date(2027, 2, 1), target=t))

    def test_b3_intraday_two_steps_from_the_same_baseline(self):
        one = (*self.old, self.add[0])
        self.assertEqual(self.run_(one), ('TMF:202703',))
        self.assertEqual(self.run_((*one, self.add[1])), ('MXF:202703', 'TMF:202703'))
        fresh = tuple(replace(b, spec=replace(b.spec, effective_at=W + timedelta(days=2, minutes=5 * i))) for i, b in enumerate((*one, self.add[1])))
        self.assertEqual(self.run_(fresh), ('MXF:202703', 'TMF:202703'))

    def test_settlement_day_hours_differ_when_only_the_front_was_known(self):
        """TMF Jan only at the seal: its hours end 13:30. The rule of 2.2 (hours equal) is judged; see report for the B1 meaning."""
        old = (stock(), fut('TMF', JAN))
        now = (*old, fut('TMF', FEB))
        a, b = (automatic_day_calendar(self.base, tuple(x.spec for x in r)) for r in (old, now))
        self.assertEqual((a.day_session(P).closes_at.time(), b.day_session(P).closes_at.time()), (time(13, 30), time(13, 45)))
        self.assertEqual(self.run_(now, old=old), ('TMF:202702',))

    def test_new_contract_whose_own_facts_are_strange(self):
        """ADVISORY, stricter than the spec text: broker code of another product, weekly expiry inside the month, other calendar id."""
        for name, b in dict(
            sdk=fut('TMF', MAR, sdk='MXFC7'),
            option=fut('TMF', MAR, sdk='TXO20000C7'),
            weekly=fut('TMF', date(2027, 3, 3)),
            holiday=fut('TMF', date(2027, 3, 1)),
            underlying=fut('TMF', MAR, underlying='2330'),
            calendar=fut('TMF', MAR, calendar_id='x'),
        ).items():
            with self.subTest(name):
                self.assertIsNone(self.run_((*self.old, b)))

    def test_scope_and_types(self):
        for a in ((), ('b', 'a'), ('a', 'a'), ['a'], ('',)):
            s = Scope(Environment.BROKER_SIMULATION, 'L', a, None)
            o = CatalogueCut(s, P, self.base, self.old)
            c = automatic_day_calendar(self.base, tuple(x.spec for x in self.old))
            self.assertIsNone(
                rollover_additions(o, replace(o, trade_date=N, bindings=(*self.old, *self.add)), HistoryCut(s, P, E, E, E), (c.calendar_id, c.version))
            )
        self.assertIsNone(self.run_([*self.old, *self.add]))
        self.assertIsNone(self.run_(target=datetime(2027, 1, 21, 9)))


class SpecLiteralHours(unittest.TestCase):
    """2.2: the trade dates and the opening/closing hours of the SEALED day and of TODAY must be equal; nothing about other days."""

    setUp, run_ = Counter.setUp, Counter.run_

    def judge(self, old, new, day, target):
        a, b = (automatic_day_calendar(self.base, tuple(x.spec for x in r)) for r in (old, (*old, *new)))
        for d in (day, target):
            self.assertEqual(a.day_session(d), b.day_session(d), 'both days have equal hours, so 2.2 applies')
        c = automatic_day_calendar(self.base, tuple(x.spec for x in old))
        self.assertEqual((c.calendar_id, c.version), (a.calendar_id, a.version))
        return self.run_((*old, *new), old=old, day=day, target=target)

    def test_next_month_joins_mid_month_while_only_the_front_was_known(self):
        """The first futures strategy is created: include_next brings Feb on Jan 11; only Jan 20 (future) changes in the envelope."""
        old = (stock(), fut('TMF', JAN), fut('MXF', JAN))
        self.assertEqual(self.judge(old, (fut('TMF', FEB), fut('MXF', FEB)), date(2027, 1, 8), date(2027, 1, 11)), ('MXF:202702', 'TMF:202702'))

    def test_only_a_past_expiry_day_differs(self):
        old = (stock(), fut('TMF', JAN))
        self.assertEqual(self.judge(old, (fut('TMF', FEB),), date(2027, 1, 21), date(2027, 1, 22)), ('TMF:202702',))
