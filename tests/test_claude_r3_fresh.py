"""Claude R3 independent counterexamples. Offline, synthetic SDK objects only."""

import json
from copy import copy
from dataclasses import fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from io import BytesIO
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from test_m11a_mxf_platform import sdk_future
import test_claude_roll_counter as c
import test_claude_roll_product as p
from quantlab.product_keys import MONTH_CODES
from quantlab.trading.adapters.shioaji.stock_grid import StockGridEvidence
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.stock_future_research import third_wednesday
from quantlab.trading.runtime import roll_calendar_evidence as m, sinopac_resources
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_classification import load_classification
from quantlab.trading.runtime.stock_maintenance import official_expiry_dates

E = frozenset()
_plain, _seen = TradingCalendar.day_session, {}


def _indexed(self, day):
    """Same answer as the product's linear search, indexed: only so that hundreds of cuts fit the 400 s cap."""
    if id(self) not in _seen:
        rows = {}
        for r in self.sessions:
            if r.kind == 'DAY':
                rows.setdefault(r.trade_date, r)
        _seen[id(self)] = self, rows
    got = _seen[id(self)][1].get(day)
    return got if got is not None else _plain(self, day)


def setUpModule():
    TradingCalendar.day_session = _indexed


def tearDownModule():
    TradingCalendar.day_session = _plain
    _seen.clear()


P, N = c.P, c.N


def force(value, **changes):
    """Copy a frozen dataclass without its own validation, to change one field really alone."""
    out = copy(value)
    for k, v in changes.items():
        object.__setattr__(out, k, v)
    return out


def code(root, month):
    return root + MONTH_CODES[month[4:]] + month[3]


BASE = built_in_calendar()


def moved(month):
    """Third Wednesday, or the next listed trading day: written here, from the calendar only."""
    y, k = int(month[:4]), int(month[4:])
    usual = next(d for d in (date(y, k, 1) + timedelta(i) for i in range(14, 21)) if d.weekday() == 2 and 15 <= d.day <= 21)
    return next((d for d in BASE.days if d >= usual), usual) if usual <= BASE.days[-1] else usual


def months(first, count):
    y, k = int(first[:4]), int(first[4:])
    for _ in range(count):
        yield f'{y}{k:02d}'
        y, k = (y + 1, 1) if k == 12 else (y, k + 1)


class Real(p.Product):
    """The product's own binding, store and calendar code, fed with exchange-style codes TMFA7 / MXFA7."""

    table = {}
    roots = ('TMF', 'MXF')

    def observe(self, moment, document):
        rows = [sdk_future(code(r, k), r, k, x, {'TMF': 10, 'MXF': 50}[r]) for r in self.roots for k, x in self.table.items()]
        rows += [NS(code=r + 'R1', root=r) for r in self.roots]
        meta = {r.code: r for r in rows}
        meta['2330'] = NS(code='2330', exchange='TSE', currency='TWD', trading_suspended=False, unit=1000, limit_down=90, limit_up=110)
        facade = NS(execution_contracts=lambda kind: tuple(rows), contracts=NS(get=lambda x: meta[x], info=lambda r: r))
        owner = NS(
            accounts=self.accounts,
            configuration=SinopacConnectionSettings(),
            shared=NS(facade=facade),
            clock=NS(now=lambda: moment),
            query_ready=True,
            classifications=self.classifications,
        )
        real = lambda k, ex, now: load_classification(k, ex, now, opener=lambda *a, **kw: BytesIO(document))
        with patch.object(sinopac_resources, 'load_classification', real):
            res = tuple(sinopac_resources.generated_resources(owner, a.alias, include_next=self.include_next and a.alias == self.fut) for a in self.accounts)
        return self.store.retain(res).bindings


class RealContracts(unittest.TestCase):
    def roll_all(self, include_next):
        q = Real(self, include_next=include_next)
        q.table = {k: moved(k) for k in months('202601', 30)}
        days, log = BASE.days, []
        for x in [v for k, v in q.table.items() if v < days[-1]]:
            n = days[days.index(x) + 1]
            old, new = q.observe(p.at(x), p.page(x)), q.observe(p.at(n), p.page(n))
            added = tuple(sorted({b.spec.instrument_id for b in new} - {b.spec.instrument_id for b in old}))
            self.assertEqual(len(added), 2, (x, added))
            for ref in (q.fut, None):
                self.assertEqual(q.decide(old, new, ref, x, n), added, (x, n, ref))
            log.append((x.isoformat(), n.isoformat(), added, [b.sdk_code for b in new if b.spec.instrument_id in added]))
        return log

    def test_every_settlement_2026_2027_with_real_codes(self):
        for flag in (True, False):
            log = self.roll_all(flag)
            self.assertEqual(len(log), 24)
            print('ROLLS', flag, json.dumps(log))

    def test_the_two_days(self):
        q = Real(self)
        q.table = {k: moved(k) for k in months('202701', 6)}
        old, new = q.observe(p.at(P), p.page(P)), q.observe(p.at(N), p.page(N))
        self.assertEqual({b.sdk_code for b in new} - {b.sdk_code for b in old}, {'TMFC7', 'MXFC7'})
        self.assertEqual(q.decide(old, new, None), ('MXF:202703', 'TMF:202703'))
        # intraday a further month joins
        self.assertEqual(q.decide(old, new, q.fut), ('MXF:202703', 'TMF:202703'))

    def test_one_root_read_fails_then_joins_later(self):
        q = Real(self)
        q.table = {k: moved(k) for k in months('202701', 6)}
        a = q.observe(p.at(P), p.page(P))
        q.roots = ('TMF',)
        b = q.observe(p.at(N), p.page(N))
        self.assertEqual(q.decide(a, b, q.fut), ('TMF:202703',))
        q.roots = ('TMF', 'MXF')
        n2 = date(2027, 1, 22)
        d = q.observe(p.at(n2), p.page(n2))
        self.assertEqual(q.decide(b, d, q.fut, N, n2), ('MXF:202703',))
        self.assertEqual(q.decide(a, d, q.fut), ('MXF:202703', 'TMF:202703'))

    def test_official_table_against_calendar_and_rule(self):
        t = official_expiry_dates()
        wrong = {k: v.isoformat() for k, v in t.items() if k >= '202601' and (v not in BASE.days or v != moved(k))}
        print('TABLE', min(t), max(t), len(t), wrong, {k: v.isoformat() for k, v in t.items() if v != third_wednesday(int(k[:4]), int(k[4:]))}, BASE.days[-1])
        self.assertEqual(wrong, {})

    def test_all_letters_digits_and_unreadable_table(self):
        case = c.Counter()
        case.setUp()
        for table in (None, {}):
            with patch.object(m, 'official_expiry_dates', return_value=table) if table is not None else patch.object(m, 'P_', 1, create=True):
                for r in ('TMF', 'MXF'):
                    for k in months('202703', 34):
                        with self.subTest(root=r, month=k, table=table is None):
                            self.assertEqual(case.run_((*case.old, c.fut(r, moved(k), code(r, k)))), (f'{r}:{k}',))

    def test_month_past_the_calendar_moved_by_an_unknown_holiday_is_refused(self):
        """Documented limit, not a verdict: the product cannot know such a move before the data update."""
        case = c.Counter()
        case.setUp()
        self.assertIsNone(case.run_((*case.old, c.fut('TMF', third_wednesday(2028, 2) + timedelta(1), 'TMFB8'))))

    def test_wrong_codes_and_dates(self):
        case = c.Counter()
        case.setUp()
        for bad in ('TMFB7', 'TMFC8', 'MXFC7', 'TXFC7', 'TMFC', 'TMFC27', 'tmfc7', 'TMFO7', 'TMF1C7', 'TMFC7 ', 'TMF202704', '202703', 'TMF:202703'):
            try:
                row = c.fut('TMF', c.MAR, bad)
            except Exception:
                continue
            self.assertIsNone(case.run_((*case.old, row)), bad)
        for shift in range(-16, 15):
            if shift:
                self.assertIsNone(case.run_((*case.old, c.fut('TMF', c.MAR + timedelta(shift), 'TMFC7'))), shift)


class Grid(unittest.TestCase):
    def test_every_grid_and_stock_field_alone_and_with_the_page(self):
        q = Real(self)
        q.table = {k: moved(k) for k in months('202701', 6)}
        old, new = q.observe(p.at(P), p.page(P)), q.observe(p.at(N), p.page(N))
        s = next(b for b in new if b.stock_grid)
        put = lambda row: tuple(row if b is s else b for b in new)
        ok = {'as_of', 'source_version', 'source_sha256'}
        self.assertEqual({f.name for f in fields(StockGridEvidence)} - ok, {'sdk_code', 'exchange', 'product_class', 'isin', 'cfi_code', 'source_uri'})
        g0 = next(b for b in old if b.stock_grid).stock_grid
        for f in fields(StockGridEvidence):
            for page in (g0, s.stock_grid):  # alone, and together with the day's new date and hash
                if f.name in ok:
                    continue
                g = force(page, **{f.name: getattr(page, f.name) + 'X'})
                for ref in (q.fut, None):
                    self.assertIsNone(q.decide(old, put(force(s, stock_grid=g)), ref), f.name)
        for ref in (q.fut, None):
            self.assertIsNone(q.decide(old, put(force(s, stock_grid=None)), ref))
        for f in fields(s.spec):
            if f.name in ('effective_at',):
                continue
            v = getattr(s.spec, f.name)
            x = D(77) if isinstance(v, D) else v + 1 if type(v) is int else v + 'X' if type(v) is str else v[:-1] if type(v) is tuple else 'X'
            bad = put(force(s, spec=force(s.spec, **{f.name: x})))
            try:
                got = q.decide(old, bad, None)
            except Exception as e:
                got = repr(e)
            self.assertIsNone(got, f.name)

    def test_every_retained_future_field(self):
        case = c.Counter()
        case.setUp()
        row = case.old[2]
        for f in fields(row.spec):
            if f.name == 'effective_at':
                continue
            v = getattr(row.spec, f.name)
            x = v + timedelta(1) if type(v) is date else D(77) if isinstance(v, D) else v + 1 if type(v) is int else v + 'X' if type(v) is str else 'X'
            bad = force(row, spec=force(row.spec, **{f.name: x}))
            self.assertIsNone(case.run_((case.old[0], case.old[1], bad, *case.old[3:], *case.add)), f.name)
        self.assertIsNone(case.run_((*case.old[:2], force(row, sdk_code='TMFB7'), *case.old[3:], *case.add)))


class Hours(unittest.TestCase):
    def test_any_base_change_on_any_day_is_refused_with_the_old_seal(self):
        case = c.Counter()
        case.setUp()
        rows = BASE.sessions
        for only_jan in (False, True):
            old = case.old if not only_jan else (case.old[0], case.old[1])
            new = (*old, *case.add) if not only_jan else (*old, case.old[2])
            self.assertIsNotNone(case.run_(new, old=old))
            for d in (P, N, date(2027, 1, 22), date(2027, 2, 17), date(2027, 3, 17), date(2026, 12, 16), BASE.days[-1]):
                i = next(i for i, r in enumerate(rows) if r.trade_date == d)
                r = rows[i]
                for name, alt in dict(
                    open=(replace(r, opens_at=r.opens_at + timedelta(minutes=1)),), close=(replace(r, closes_at=r.closes_at - timedelta(minutes=1)),), gone=()
                ).items():
                    b = replace(BASE, sessions=(*rows[:i], *alt, *rows[i + 1 :]))
                    with self.subTest(d=d, name=name, jan=only_jan):
                        self.assertIsNone(case.run_(new, old=old, nowbase=b))
            extra = TradingSession(date(2027, 12, 31), *(datetime(2027, 12, 31, h, tzinfo=c.TZ) for h in (9, 13)))
            for b in (replace(BASE, sessions=(*rows, extra)), replace(BASE, version='x'), replace(BASE, source='x'), replace(BASE, calendar_id='x')):
                self.assertIsNone(case.run_(new, old=old, nowbase=b))

    def test_seal_from_other_hours_is_refused_even_when_both_cuts_agree(self):
        """The seal was made from other hours/days/expiry than both cuts now claim."""
        case = c.Counter()
        case.setUp()
        from quantlab.trading.domain.automatic_calendar import automatic_day_calendar

        gone = replace(BASE, sessions=BASE.sessions[:-1])
        alt = (case.old[0], c.fut('TMF', date(2027, 1, 19)), *case.old[2:])
        for b, rows in ((gone, case.old), (replace(BASE, version='y'), case.old), (BASE, case.old[:-1])):
            k = automatic_day_calendar(b, tuple(x.spec for x in rows))
            self.assertIsNone(case.run_(key=(k.calendar_id, k.version)))
        # one expiry: hours of that day are in the seal
        one = (case.old[0], case.old[1])
        k = automatic_day_calendar(BASE, (one[0].spec, alt[1].spec))
        self.assertIsNone(case.run_((*one, case.old[2]), old=one, key=(k.calendar_id, k.version)))
        # with two expiries the envelope hides an expiry move: only the binding comparison can refuse it
        a, b = (automatic_day_calendar(BASE, tuple(x.spec for x in r)) for r in (case.old, alt))
        print('ENVELOPE HIDES EXPIRY MOVE', (a.calendar_id, a.version) == (b.calendar_id, b.version))
        self.assertIsNone(case.run_((*alt, *case.add)))


class Contracts(unittest.TestCase):
    def test_bad_sets(self):
        case = c.Counter()
        case.setUp()
        mar = c.fut('TMF', c.MAR, 'TMFC7')
        new = (*case.old, mar)
        self.assertEqual(case.run_(new), ('TMF:202703',))
        for name, rows in {
            'removed': (*case.old[:1], *case.old[2:], mar),
            'duplicate': (*new, mar),
            'same month other id': (*new, c.fut('TMF', c.MAR, 'TMF202703', instrument_id='TAIFEX:TMF:202703')),
            'expired dec': (*new, c.fut('TMF', date(2026, 12, 16), 'TMFL6')),
            'nothing': case.old,
            'new stock': (*new, c.stock('2317')),
            'weekly': (*new, c.fut('TMF', date(2027, 3, 10), 'TMFC7')),
        }.items():
            with self.subTest(name):
                self.assertIsNone(case.run_(rows))
        for k in ('orders', 'positions', 'closing_quotes'):
            self.assertIsNone(case.run_(new, **{k: frozenset({('TAIFEX', 'TMF', '202703')})}), k)
            self.assertEqual(case.run_(new, **{k: frozenset({('TAIFEX', 'TMF', '202701')})}), ('TMF:202703',), k)
