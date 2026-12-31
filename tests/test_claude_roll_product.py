"""Claude independent: candidate against the REAL product identifiers. Offline, synthetic SDK and synthetic web page only."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from test_m11a_mxf_platform import sdk_future
import test_m12_minute_only_days as days
from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.application import daily_closes
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.manual_book import CAPACITY_SOURCE
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import sinopac_resources
from quantlab.trading.runtime.manual_resources import ManualResourceStore
from quantlab.trading.runtime.roll_calendar_evidence import CatalogueCut, HistoryCut, Scope, rollover_additions
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_classification import load_classification

TZ = ZoneInfo('Asia/Taipei')
SIM = Environment.BROKER_SIMULATION
P, N = date(2027, 1, 20), date(2027, 1, 21)
E = frozenset()
EXP = {'202701': P, '202702': date(2027, 2, 17), '202703': date(2027, 3, 17), '202704': date(2027, 4, 21)}
ROW = b'<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>ESVUFR</td></tr></table>'


def page(day, extra=b''):
    return b'Date Stock Updated:' + day.strftime('%Y/%m/%d').encode() + ROW + extra


class Product:
    """generated_resources + ManualResourceStore + _account_calendar, exactly as the product composes them."""

    def __init__(self, case, include_next=True, mxf=True):
        initialize()
        temp = TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.bundle = NS(launch=NS(root=Path(temp.name)), journals=())
        case.addCleanup(lambda: [j.close() for j in self.bundle.journals])
        self.store = ManualResourceStore(self.bundle)
        self.include_next, self.mxf = include_next, mxf
        self.classifications = {}
        key = b'fake-account-alias-key-for-tests!'
        raw = [NS(account_type=t, broker_id='F002000', account_id='1234567', signed=True) for t in 'FS']
        self.accounts = tuple(discover_accounts([r], SIM, alias_key=key)[0] for r in raw)
        self.fut, self.stk = (a.alias for a in self.accounts)
        self.base = built_in_calendar()

    def observe(self, moment, document):
        rows = [sdk_future(r + m, r, m, x, k) for r, k in (('TMF', 10), ('MXF', 50)) for m, x in EXP.items() if r == 'TMF' or self.mxf]
        meta = {r.code: r for r in rows}
        meta['2330'] = NS(code='2330', exchange='TSE', currency='TWD', trading_suspended=False, unit=1000, limit_down=90, limit_up=110)
        facade = NS(execution_contracts=lambda kind: tuple(rows), contracts=NS(get=lambda c: meta[c], info=lambda r: r))
        owner = NS(
            accounts=self.accounts,
            configuration=SinopacConnectionSettings(),
            shared=NS(facade=facade),
            clock=NS(now=lambda: moment),
            query_ready=True,
            classifications=self.classifications,
        )
        real = lambda code, ex, now: load_classification(code, ex, now, opener=lambda *a, **k: BytesIO(document))
        with patch.object(sinopac_resources, 'load_classification', real):
            res = tuple(sinopac_resources.generated_resources(owner, a.alias, include_next=self.include_next and a.alias == self.fut) for a in self.accounts)
        return self.store.retain(res).bindings

    def engine(self, bindings):
        books = tuple(NS(account_ref=a.alias, source=CAPACITY_SOURCE, market=a.market) for a in self.accounts)
        return NS(catalog=Catalog(tuple(b.spec for b in bindings)), calendar=self.base, state=NS(manual_books=books))

    def ids(self, bindings, ref=None):
        engine = self.engine(bindings)
        c = daily_closes._account_calendar(engine, ref) if ref else automatic_day_calendar(engine.calendar, daily_closes._supported(engine))
        return c.calendar_id, c.version

    def decide(self, old, now, ref, day=P, target=N, key=None):
        s = Scope(SIM, 'ledger', tuple(sorted((self.fut, self.stk))) if ref is None else (ref,), None if ref is None else Market.INDEX_FUTURE)
        return rollover_additions(
            CatalogueCut(s, day, self.base, old), CatalogueCut(s, target, self.base, now), HistoryCut(s, day, E, E, E), key or self.ids(old, ref)
        )


def at(d, h=9, m=10):
    return datetime.combine(d, time(h, m), TZ)


class RealProductRollover(unittest.TestCase):
    ADDED = ('MXF:202703', 'TMF:202703')

    def both(self, product, old, now):
        return product.decide(old, now, product.fut), product.decide(old, now, None)

    def test_b1_real_catalogue_when_the_public_page_did_not_change(self):
        p = Product(self)
        old = p.observe(at(P), page(P))
        now = p.observe(at(N), page(P))
        self.assertEqual({b.spec.instrument_id for b in now} - {b.spec.instrument_id for b in old}, set(self.ADDED))
        self.assertNotEqual(p.ids(old, p.fut), p.ids(now, p.fut))
        kept = tuple(b for b in now if b.spec.instrument_id not in self.ADDED)
        self.assertEqual((p.ids(kept, p.fut), p.ids(kept)), (p.ids(old, p.fut), p.ids(old)))
        self.assertEqual(self.both(p, old, now), (self.ADDED, self.ADDED))

    def test_b1_real_catalogue_when_the_public_page_is_dated_the_next_day(self):
        """Same security, ISIN, class, tick table and lot; the daily page only carries a new date (hence a new hash)."""
        p = Product(self)
        old = p.observe(at(P), page(P))
        now = p.observe(at(N), page(N))
        kept = tuple(b for b in now if b.spec.instrument_id not in self.ADDED)
        self.assertEqual((p.ids(kept, p.fut), p.ids(kept)), (p.ids(old, p.fut), p.ids(old)), 'spec 2.2 condition holds')
        self.assertEqual(self.both(p, old, now), (self.ADDED, self.ADDED))

    def test_b1_real_catalogue_when_another_listing_changes_the_page_hash_only(self):
        p = Product(self)
        old = p.observe(at(P), page(P))
        now = p.observe(at(N), page(P, b'<p>another listing</p>'))
        kept = tuple(b for b in now if b.spec.instrument_id not in self.ADDED)
        self.assertEqual((p.ids(kept, p.fut), p.ids(kept)), (p.ids(old, p.fut), p.ids(old)))
        self.assertEqual(self.both(p, old, now), (self.ADDED, self.ADDED))

    def test_b1_stock_strategies_only_front_month_catalogue_on_the_settlement_day(self):
        """include_next=False: Jan only at the seal (13:30), Feb joins. Removing Feb reproduces the identity exactly."""
        p = Product(self, include_next=False)
        old, now = p.observe(at(P), page(P)), p.observe(at(N), page(P))
        added = ('MXF:202702', 'TMF:202702')
        self.assertEqual({b.spec.instrument_id for b in now} - {b.spec.instrument_id for b in old}, set(added))
        kept = tuple(b for b in now if b.spec.instrument_id not in added)
        self.assertEqual((p.ids(kept, p.fut), p.ids(kept)), (p.ids(old, p.fut), p.ids(old)))
        self.assertEqual(self.both(p, old, now), (added, added))

    def test_mxf_absent_at_the_seal_then_both_months_join(self):
        p = Product(self, mxf=False)
        old = p.observe(at(date(2027, 1, 18)), page(P - timedelta(days=2)))
        p.mxf = True
        now = p.observe(at(date(2027, 1, 19)), page(P - timedelta(days=2)))
        got = p.decide(old, now, p.fut, date(2027, 1, 18), date(2027, 1, 19))
        self.assertIsNone(got)

    def test_restart_can_reproduce_the_old_cut_from_the_append_only_resource_journal(self):
        from quantlab.trading.application.codec import loads

        p = Product(self)
        old = p.observe(at(P), page(P))
        now = p.observe(at(N), page(P))
        states = [loads(e.payload).bindings for e in p.store.journal.replay()]
        self.assertEqual(states, [old, now])
        self.assertEqual(p.decide(states[0], states[1], p.fut), self.ADDED)

    def test_expired_months_stay_and_every_settlement_of_2027_quarter_rolls(self):
        p = Product(self)
        cuts = [p.observe(at(d), page(P if d < date(2027, 1, 28) else d)) for d in (P, N)]
        self.assertIn('TMF:202701', {b.spec.instrument_id for b in cuts[1]})
        f, g = date(2027, 2, 17), date(2027, 2, 18)
        a, b = p.observe(at(f), page(f)), p.observe(at(g), page(f))
        self.assertEqual(p.decide(a, b, p.fut, f, g), ('MXF:202704', 'TMF:202704'))
        self.assertIn('TMF:202701', {x.spec.instrument_id for x in b})

    def test_an_old_seal_is_not_reusable_after_its_next_day(self):
        p = Product(self)
        old, now = p.observe(at(P), page(P)), p.observe(at(N), page(P))
        for target in (date(2027, 1, 22), date(2027, 1, 25), P, date(2027, 1, 23)):
            self.assertIsNone(p.decide(old, now, p.fut, P, target), target)

    def test_stock_account_identity_is_unchanged_so_the_ordinary_exact_path_must_serve_it(self):
        p = Product(self)
        old, now = p.observe(at(P), page(P)), p.observe(at(N), page(P))
        self.assertEqual(p.ids(old, p.stk), p.ids(now, p.stk))
        s = Scope(SIM, 'ledger', (p.stk,), Market.STOCK)
        self.assertIsNone(rollover_additions(CatalogueCut(s, P, p.base, old), CatalogueCut(s, N, p.base, now), HistoryCut(s, P, E, E, E), p.ids(old, p.stk)))


class RealSealedClose(unittest.TestCase):
    """The ledger's own sealed row and the product's own judge."""

    def test_product_refuses_candidate_accepts_and_the_reduced_calendars_satisfy_the_real_judge(self):
        host = days.StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        engine, sealed_day = host.engine, host.engine.state.trading_day
        adapter = host.fixture.case.adapter
        old = tuple(adapter.bindings[s.instrument_id] for s in engine.catalog.instruments)
        front = next(b for b in old if b.spec.market is Market.INDEX_FUTURE)
        spec = replace(front.spec, instrument_id='TMF:202612', delivery_month='202612', expiry=date(2026, 12, 16))
        joined = replace(front, spec=spec, sdk_code='TMF202612')
        close = host.closes()['future-alias']
        engine.catalog = Catalog((*engine.catalog.instruments, spec))
        engine.quotes[spec.instrument_id] = replace(engine.quotes[front.spec.instrument_id], instrument_id=spec.instrument_id)
        host.next_morning()
        today = engine.state.trading_day
        with self.assertRaises(DomainError):
            daily_closes.daily_close_evidence(engine, today)
        kept = {b.spec.instrument_id for b in old}
        history = lambda s: HistoryCut(s, sealed_day, E, E, E)
        for scope, key in ((Scope(SIM, 'x', ('future-alias',), Market.INDEX_FUTURE), (close.calendar_id, close.calendar_version)),):
            got = rollover_additions(
                CatalogueCut(scope, sealed_day, engine.calendar, old), CatalogueCut(scope, today, engine.calendar, (*old, joined)), history(scope), key
            )
            self.assertEqual(got, ('TMF:202612',))
        whole = engine.catalog
        engine.catalog = Catalog(tuple(s for s in whole.instruments if s.instrument_id in kept))
        reduced = automatic_day_calendar(engine.calendar, daily_closes._supported(engine))
        accounts = {r: daily_closes._account_calendar(engine, r) for r in engine.gateways}
        engine.catalog = whole
        evidence = daily_closes.sealed_close_evidence(engine, today, reduced, tuple(sorted(engine.gateways)), accounts.__getitem__)
        self.assertEqual(evidence.previous_trade_date, sealed_day)
        from quantlab.trading.application.automatic_baseline import automatic_baseline_rows

        with self.assertRaises(DomainError):  # integration still missing in validate_baseline
            automatic_baseline_rows(engine, evidence, trusted_sources=frozenset((evidence.source_id,)))

    def test_the_named_existing_scenario_of_spec_section_0_becomes_recoverable(self):
        """test_a_contract_that_joins_the_catalogue_overnight_costs_the_next_day: only a new month joined, hours of both days equal."""
        host = days.StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        engine, day = host.engine, host.engine.state.trading_day
        old = tuple(host.fixture.case.adapter.bindings[s.instrument_id] for s in engine.catalog.instruments)
        front = next(b for b in old if b.spec.market is Market.INDEX_FUTURE)
        joined = replace(
            front,
            sdk_code='TMF202612',
            spec=replace(front.spec, instrument_id='TMF:202612', delivery_month='202612', expiry=front.spec.expiry + timedelta(days=28)),
        )
        target = host.fixture.next_session().trade_date
        close = host.closes()['future-alias']
        before = daily_closes._account_calendar(engine, 'future-alias')
        self.assertEqual((close.calendar_id, close.calendar_version), (before.calendar_id, before.version))
        engine.catalog = Catalog((*engine.catalog.instruments, joined.spec))
        after = daily_closes._account_calendar(engine, 'future-alias')
        differing = [a.trade_date for a, b in zip(before.sessions, after.sessions) if a != b]
        self.assertEqual(differing, [front.spec.expiry])
        self.assertNotIn(front.spec.expiry, (day, target))
        s = Scope(SIM, 'x', ('future-alias',), Market.INDEX_FUTURE)
        got = rollover_additions(
            CatalogueCut(s, day, engine.calendar, old),
            CatalogueCut(s, target, engine.calendar, (*old, joined)),
            HistoryCut(s, day, E, E, E),
            (close.calendar_id, close.calendar_version),
        )
        self.assertEqual(got, ('TMF:202612',))
