"""Fresh offline consumer-side controls. No process, account or broker operations."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
import unittest
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.adapters.shioaji.stock_grid import StockGridEvidence
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, QuantityUnit
from quantlab.trading.runtime.roll_calendar_evidence import CatalogueCut, HistoryCut, Scope, rollover_additions

TZ = ZoneInfo('Asia/Taipei')
STAMP = datetime(2027, 1, 18, 9, 25, tzinfo=TZ)
P = date(2027, 1, 20)
N = date(2027, 1, 21)
MAR = ('TAIFEX', 'TMF', '202703')
JAN = ('TAIFEX', 'TMF', '202701')
F = frozenset


def fut(root, expiry):
    month = expiry.strftime('%Y%m')
    return InstrumentBinding(
        InstrumentSpec(
            root + ':' + month,
            Market.INDEX_FUTURE,
            'TWD',
            QuantityUnit.CONTRACT,
            1,
            D(10 if root == 'TMF' else 50),
            D(1),
            root,
            '1',
            'TEST',
            STAMP,
            expiry=expiry,
            margin=D(50000),
            exchange='TAIFEX',
            delivery_month=month,
        ),
        root + month,
    )


def dates(*ds):
    return TradingCalendar(
        'ind-base', 'ind-1', 'SYNTHETIC', tuple(TradingSession(d, datetime.combine(d, time(8, 45), TZ), datetime.combine(d, time(13, 45), TZ)) for d in ds)
    )


def sealed(c):
    s = [r.spec for r in c.bindings if c.scope.market is None or r.spec.market is c.scope.market]
    a = automatic_day_calendar(c.base, tuple(s))
    return a.calendar_id, a.version


class IndependentRollover(unittest.TestCase):
    def setUp(self):
        s = Scope(Environment.BROKER_SIMULATION, 'paper-ledger', ('A', 'B'), None)
        g = StockGridEvidence(
            '2330', 'TSE', 'COMMON_STOCK', 'TW0002330008', 'ESVUFR', 'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2', '2027-01-18', 'a' * 64, STAMP
        )
        self.stock = InstrumentBinding(
            InstrumentSpec('TWSE:2330', Market.STOCK, 'TWD', QuantityUnit.SHARE, 1000, D(1), D(1), '2330', 'test-1', 'TEST', STAMP, exchange='TWSE'), '2330', g
        )
        self.jan = fut('TMF', P)
        self.feb = fut('MXF', date(2027, 2, 17))
        self.mar = fut('TMF', date(2027, 3, 17))
        self.apr = fut('MXF', date(2027, 4, 21))
        self.o = CatalogueCut(s, P, dates(date(2027, 1, 19), P, N, date(2027, 1, 22)), (self.stock, self.jan, self.feb))
        self.n = replace(self.o, trade_date=N, bindings=(self.mar, self.stock, self.feb, self.apr, self.jan))
        self.h = HistoryCut(s, P, F(), F(), F())

    def decide(self, o=None, n=None, h=None, key=None):
        o = self.o if o is None else o
        return rollover_additions(o, self.n if n is None else n, self.h if h is None else h, sealed(o) if key is None else key)

    def swap(self, b, b2):
        return replace(self.n, bindings=tuple(b2 if r is b else r for r in self.n.bindings))

    def test_multiple_sparse_forward_months_with_old_debt_remain_data_only(self):
        h = replace(self.h, orders=F([JAN]), positions=F([JAN]), closing_quotes=F([JAN]))
        inputs = (repr(self.o), repr(self.n), repr(h))
        got = self.decide(h=h)
        self.assertIs(type(got), tuple)
        self.assertEqual(got, ('MXF:202704', 'TMF:202703'))
        self.assertEqual(inputs, (repr(self.o), repr(self.n), repr(h)))

    def test_lone_known_delinquent_extra_invalidates_whole_delta_in_every_history_category(self):
        for name in ('orders', 'positions', 'closing_quotes'):
            self.assertIsNone(self.decide(h=replace(self.h, **{name: F([JAN, MAR])})), name)

    def test_old_stock_grid_substitution_even_same_projected_keys(self):
        stock = self.stock
        for g in (replace(stock.stock_grid, isin='TW0002330007'), None):
            other = replace(stock, stock_grid=g)
            self.assertEqual(sealed(self.swap(stock, other)), sealed(self.n))
            self.assertIsNone(self.decide(n=self.swap(stock, other)))
        for g in (replace(stock.stock_grid, as_of=STAMP + timedelta(days=1)), replace(stock.stock_grid, source_sha256='b' * 64)):
            fresh = replace(stock, stock_grid=g)
            self.assertEqual(self.decide(n=self.swap(stock, fresh)), ('MXF:202704', 'TMF:202703'))

    def test_retained_future_terms_bind_more_than_calendar_digest(self):
        for kw in ({'margin': D(90000)}, {'settlement_rule_id': 'new-1'}, {'tick_size': D(2)}, {'source': 'OTHER'}):
            fork = self.swap(self.jan, replace(self.jan, spec=replace(self.jan.spec, **kw)))
            self.assertEqual(sealed(self.n), sealed(fork))
            self.assertIsNone(self.decide(n=fork), kw)

    def test_raw_night_offset_edit_invisible_in_day_projection(self):
        d = date(2027, 1, 19)
        night = TradingSession(d, datetime.combine(d, time(15), TZ), datetime.combine(d, time(17), TZ), 'NIGHT')
        s = self.o.base.sessions
        left = replace(self.o.base, sessions=(s[0], night, *s[1:]))
        right = replace(
            left, sessions=(s[0], replace(night, opens_at=night.opens_at.astimezone(timezone.utc), closes_at=night.closes_at.astimezone(timezone.utc)), *s[1:])
        )
        self.assertNotEqual(left.sessions[1].opens_at.isoformat(), right.sessions[1].opens_at.isoformat())
        o = replace(self.o, base=left)
        n = replace(self.n, base=left)
        self.assertEqual(self.decide(o, n), ('MXF:202704', 'TMF:202703'))
        self.assertEqual(sealed(n), sealed(replace(self.n, base=right)))
        self.assertIsNone(self.decide(o, replace(n, base=right)))

    def test_physical_alias_replacement_even_if_old_contract_has_debt(self):
        alias = replace(self.jan, spec=replace(self.jan.spec, instrument_id='TAIFEX:TMF202701'), sdk_code='OTHER-JAN')
        self.assertIsNone(self.decide(n=self.swap(self.jan, alias), h=replace(self.h, positions=F([JAN]))))
        alias = replace(self.mar, spec=replace(self.mar.spec, instrument_id='TMF202703'), sdk_code='ALIASMAR')
        self.assertIsNone(self.decide(n=replace(self.n, bindings=(*self.n.bindings, alias))))

    def test_native_code_replacement_and_reuse_refused_even_for_future_only_scope(self):
        s = replace(self.o.scope, account_set=('A',), market=Market.INDEX_FUTURE)
        o = replace(self.o, scope=s)
        h = replace(self.h, scope=s)
        n = replace(self.n, scope=s)
        self.assertEqual(self.decide(o, n, h), ('MXF:202704', 'TMF:202703'))
        for new in (
            self.swap(self.mar, replace(self.mar, sdk_code=self.stock.sdk_code)),
            self.swap(self.stock, replace(self.stock, sdk_code='other-stock', stock_grid=replace(self.stock.stock_grid, sdk_code='other-stock'))),
        ):
            self.assertIsNone(self.decide(o, replace(new, scope=s), h))

    def test_account_ledger_market_and_day_scope_cannot_evidence_history_for_another_cut(self):
        for hs in (replace(self.h.scope, account_set=('B',)), replace(self.h.scope, market=Market.INDEX_FUTURE), replace(self.h.scope, ledger_id='old-ledger')):
            self.assertIsNone(self.decide(h=replace(self.h, scope=hs)))
        for when in (P - timedelta(days=1), N, datetime.combine(P, time.min, TZ)):
            self.assertIsNone(self.decide(h=replace(self.h, through=when)))

    def test_no_projection_substitution_for_prior_and_inclusive_known_history(self):
        self.assertNotEqual(sealed(self.o), sealed(self.n))
        for key in (sealed(self.n), (sealed(self.o)[0], sealed(self.n)[1]), (sealed(self.n)[0], sealed(self.o)[1])):
            self.assertIsNone(self.decide(key=key))
        self.assertIsNone(self.decide(h=replace(self.h, closing_quotes=None)))
        self.assertIsNone(self.decide(h=replace(self.h, orders=F(['ambiguous-history']))))

    def test_unresolvable_year_zero_key_does_not_prove_clean_history(self):
        # Python datetime/InstrumentSpec cannot represent this physical delivery month.
        self.assertIsNone(self.decide(h=replace(self.h, orders=F([('TAIFEX', 'TMF', '000001')]))))

    def test_already_expired_on_current_verified_date_is_not_an_added_future_month(self):
        # Deliberate synthetic long closure, not an assertion about any actual TAIFEX date.
        p, n = date(2027, 1, 29), date(2027, 2, 22)
        base = dates(date(2027, 1, 28), p, n, date(2027, 2, 23))
        older = replace(self.o, trade_date=p, base=base, bindings=(self.stock, self.jan, self.apr))
        target = replace(older, trade_date=n, bindings=(*older.bindings, fut('TMF', date(2027, 2, 17))))
        self.assertLess(target.bindings[-1].spec.expiry, n)
        self.assertIsNone(self.decide(older, target, replace(self.h, through=p)))

    def test_skipped_open_day_cannot_be_laundered_by_adding_future_months(self):
        self.assertIsNone(self.decide(n=replace(self.n, trade_date=date(2027, 1, 22))))

    def test_unknown_or_unordered_scope_selections_even_when_all_cuts_identical(self):
        for a in ((), ('B', 'A'), ('A', 'A'), ('A', '')):
            s = replace(self.o.scope, account_set=a)
            self.assertIsNone(self.decide(replace(self.o, scope=s), replace(self.n, scope=s), replace(self.h, scope=s)))
