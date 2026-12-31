"""R3 ruling tests: D1 grid fields, D2 expiry counts and base hours, late MXF, stricter sdk_code/expiry, and mutants m27/m33."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
import unittest
from zoneinfo import ZoneInfo

import test_m12_minute_only_days as days
from quantlab.product_keys import MONTH_CODES
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.adapters.shioaji.stock_grid import (
    COMMON_STOCK_BANDS,
    COMMON_STOCK_RULE,
    StockGridEvidence,
    TWD_ETF_BANDS,
    TWD_ETF_RULE,
)
from quantlab.trading.application import daily_closes
from quantlab.trading.application.context import Catalog
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, QuantityUnit
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.roll_calendar_evidence import CatalogueCut, HistoryCut, Scope, rollover_additions
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar

TZ = ZoneInfo('Asia/Taipei')
SIM = Environment.BROKER_SIMULATION
STAMP = datetime(2027, 1, 19, 9, 0, tzinfo=TZ)
EMPTY = frozenset()
SEALED = date(2027, 1, 20)
TARGET = date(2027, 1, 21)
TSE_URI = 'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2'
OTC_URI = 'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=4'


def _fut(root, expiry, *, sdk=None, grid=None, **spec_kw):
    month = expiry.strftime('%Y%m')
    fields = dict(
        instrument_id=f'{root}:{month}',
        market=Market.INDEX_FUTURE,
        currency='TWD',
        unit=QuantityUnit.CONTRACT,
        lot_size=1,
        multiplier=D('10') if root == 'TMF' else D('50'),
        tick_size=D('1'),
        underlying=root,
        version='r3-v1',
        source='SYNTHETIC',
        effective_at=STAMP,
        expiry=expiry,
        margin=D('35050') if root == 'TMF' else D('175250'),
        exchange='TAIFEX',
        delivery_month=month,
    )
    fields.update(spec_kw)
    code = sdk if sdk is not None else f'{root}{MONTH_CODES[month[4:]]}{month[3]}'
    return InstrumentBinding(InstrumentSpec(**fields), code, grid)


def _stock(code='2330', *, product_class='COMMON_STOCK', cfi='ESVUFR', isin='TW0002330008', exchange='TSE', uri=TSE_URI,
           version='2027-01-20', digest='a' * 64, as_of=STAMP, with_grid=True, **spec_kw):
    rule = COMMON_STOCK_RULE if product_class == 'COMMON_STOCK' else TWD_ETF_RULE
    bands = COMMON_STOCK_BANDS if product_class == 'COMMON_STOCK' else TWD_ETF_BANDS
    fields = dict(
        instrument_id='TWSE:' + code,
        market=Market.STOCK,
        currency='TWD',
        unit=QuantityUnit.SHARE,
        lot_size=1000,
        multiplier=D('1'),
        tick_size=bands[0].tick,
        underlying=code,
        version='r3-v1',
        source='SYNTHETIC',
        effective_at=STAMP,
        exchange=exchange,
        tick_rule_id=rule,
        price_bands=bands,
    )
    fields.update(spec_kw)
    grid = StockGridEvidence(code, exchange, product_class, isin, cfi, uri, version, digest, as_of) if with_grid else None
    return InstrumentBinding(InstrumentSpec(**fields), code, grid)


def _key(base, bindings, market=None):
    specs = tuple(
        b.spec for b in bindings
        if (market is None or b.spec.market is market)
        and (b.spec.market is Market.STOCK or b.spec.exchange == 'TAIFEX' and b.spec.instrument_id.startswith(('TMF:', 'MXF:')))
    )
    cal = automatic_day_calendar(base, specs)
    return cal.calendar_id, cal.version


def _decide(base, old_bindings, new_bindings, *, day=SEALED, target=TARGET, now_base=None, market=None, key=None):
    accounts = ('future-alias',) if market is Market.INDEX_FUTURE else ('future-alias', 'stock-alias')
    scope = Scope(SIM, 'r3-ledger', accounts, market)
    old_cut = CatalogueCut(scope, day, base, old_bindings)
    now_cut = CatalogueCut(scope, target, now_base or base, new_bindings)
    history = HistoryCut(scope, day, EMPTY, EMPTY, EMPTY)
    return rollover_additions(old_cut, now_cut, history, key or _key(base, old_bindings, market))


class RulingD1StockGridTests(unittest.TestCase):
    def setUp(self):
        self.base = built_in_calendar()
        self.stock = _stock()
        self.etf = _stock('0050', product_class='TWD_ETF', cfi='CEOGEU', isin='TW0000050004')
        self.old = (
            self.stock,
            _fut('TMF', date(2027, 1, 20)),
            _fut('TMF', date(2027, 2, 17)),
            _fut('MXF', date(2027, 1, 20)),
            _fut('MXF', date(2027, 2, 17)),
        )
        self.added = (_fut('TMF', date(2027, 3, 17)), _fut('MXF', date(2027, 3, 17)))

    def _swap_stock(self, base_old, new_stock):
        return (new_stock, *base_old[1:], *self.added)

    def test_only_three_provenance_fields_ignored_individually_and_together(self):
        grid = self.stock.stock_grid
        variants = (
            ('as_of', replace(grid, as_of=STAMP + timedelta(days=1))),
            ('source_version', replace(grid, source_version='2027-01-21')),
            ('source_sha256', replace(grid, source_sha256='b' * 64)),
            ('version_and_hash', replace(grid, source_version='2027-01-21', source_sha256='c' * 64)),
            ('all_three', replace(grid, as_of=STAMP + timedelta(days=1), source_version='2027-01-21', source_sha256='d' * 64)),
        )
        for name, changed in variants:
            with self.subTest(name):
                now = self._swap_stock(self.old, replace(self.stock, stock_grid=changed))
                self.assertEqual(_decide(self.base, self.old, now), ('MXF:202703', 'TMF:202703'))
                self.assertEqual(_decide(self.base, self.old, now, market=Market.INDEX_FUTURE), ('MXF:202703', 'TMF:202703'))

    def test_each_remaining_grid_and_spec_field_changed_alone_is_refused(self):
        grid = self.stock.stock_grid
        # Non-provenance StockGridEvidence fields: isin, product_class, exchange+source_uri, sdk_code, missing grid.
        cases = (
            ('isin', replace(self.stock, stock_grid=replace(grid, isin='TW0002330007'))),
            ('product_class', replace(self.stock, stock_grid=replace(grid, product_class='TWD_ETF', cfi_code='CEOGEU'))),
            ('exchange_and_source_uri', replace(self.stock, stock_grid=replace(grid, exchange='OTC', source_uri=OTC_URI))),
            ('sdk_code', replace(self.stock, sdk_code='2331', stock_grid=replace(grid, sdk_code='2331'))),
            ('missing_grid', replace(self.stock, stock_grid=None)),
            ('tick_rule_id', replace(self.stock, spec=replace(self.stock.spec, tick_rule_id=TWD_ETF_RULE))),
            ('price_bands', replace(self.stock, spec=replace(self.stock.spec, price_bands=TWD_ETF_BANDS, tick_size=TWD_ETF_BANDS[0].tick))),
            ('lot_size', replace(self.stock, spec=replace(self.stock.spec, lot_size=500))),
            ('spec_exchange', replace(self.stock, spec=replace(self.stock.spec, exchange='TPEX'))),
            ('calendar_id', replace(self.stock, spec=replace(self.stock.spec, calendar_id='other-cal'))),
            ('settlement_rule_id', replace(self.stock, spec=replace(self.stock.spec, settlement_rule_id='other-settle'))),
            ('corporate_action_version', replace(self.stock, spec=replace(self.stock.spec, corporate_action_version='split-v2'))),
        )
        for name, altered in cases:
            with self.subTest(name):
                self.assertIsNone(_decide(self.base, self.old, self._swap_stock(self.old, altered)))

        # CFI changed alone on an ETF where product_class and every other grid/spec field stay identical.
        etf_old = (self.etf, *self.old[1:])
        cfi_only = replace(self.etf, stock_grid=replace(self.etf.stock_grid, cfi_code='CEOIEU'))
        self.assertIsNone(_decide(self.base, etf_old, self._swap_stock(etf_old, cfi_only)))

        # Tick size changed alone on a stock without price bands.
        plain = _stock(with_grid=False, price_bands=(), tick_size=D('1'))
        plain_old = (plain, *self.old[1:])
        self.assertIsNone(_decide(self.base, plain_old, self._swap_stock(plain_old, replace(plain, spec=replace(plain.spec, tick_size=D('0.5'))))))

        # Missing grid in old appearing in current is also refused.
        self.assertIsNone(_decide(self.base, plain_old, self._swap_stock(plain_old, replace(plain, stock_grid=grid))))

    def test_date_and_hash_changed_together_with_another_field_is_refused(self):
        grid = replace(self.stock.stock_grid, source_version='2027-01-21', source_sha256='f' * 64, as_of=STAMP + timedelta(days=1))
        cases = (
            ('isin', replace(self.stock, stock_grid=replace(grid, isin='TW0002330007'))),
            ('product_class', replace(self.stock, stock_grid=replace(grid, product_class='TWD_ETF', cfi_code='CEOGEU'))),
            ('exchange_and_source_uri', replace(self.stock, stock_grid=replace(grid, exchange='OTC', source_uri=OTC_URI))),
            ('tick_rule_id', replace(self.stock, stock_grid=grid, spec=replace(self.stock.spec, tick_rule_id=TWD_ETF_RULE))),
            ('price_bands', replace(self.stock, stock_grid=grid, spec=replace(self.stock.spec, price_bands=TWD_ETF_BANDS, tick_size=TWD_ETF_BANDS[0].tick))),
            ('lot_size', replace(self.stock, stock_grid=grid, spec=replace(self.stock.spec, lot_size=2000))),
            ('missing_grid', replace(self.stock, stock_grid=None)),
        )
        for name, altered in cases:
            with self.subTest(name):
                self.assertIsNone(_decide(self.base, self.old, self._swap_stock(self.old, altered)))

        etf_old = (self.etf, *self.old[1:])
        etf_both = replace(
            self.etf,
            stock_grid=replace(self.etf.stock_grid, source_version='2027-01-21', source_sha256='f' * 64, cfi_code='CEOIEU'),
        )
        self.assertIsNone(_decide(self.base, etf_old, self._swap_stock(etf_old, etf_both)))


class RulingD2HoursAndExpiryCountTests(unittest.TestCase):
    def setUp(self):
        self.base = built_in_calendar()
        self.stock = _stock()

    def test_one_two_and_several_expiries_in_old_catalogue(self):
        jan_t, feb_t, mar_t, apr_t, may_t = (
            _fut('TMF', date(2027, 1, 20)),
            _fut('TMF', date(2027, 2, 17)),
            _fut('TMF', date(2027, 3, 17)),
            _fut('TMF', date(2027, 4, 21)),
            _fut('TMF', date(2027, 5, 19)),
        )
        jan_m, feb_m, mar_m = (
            _fut('MXF', date(2027, 1, 20)),
            _fut('MXF', date(2027, 2, 17)),
            _fut('MXF', date(2027, 3, 17)),
        )
        # One expiry in old catalogue: sealed day IS the settlement day (13:30 -> 13:45 in expanded).
        old_one = (self.stock, jan_t, jan_m)
        self.assertEqual(_decide(self.base, old_one, (*old_one, feb_t, feb_m)), ('MXF:202702', 'TMF:202702'))
        self.assertEqual(_decide(self.base, old_one, (*old_one, feb_t, feb_m), market=Market.INDEX_FUTURE), ('MXF:202702', 'TMF:202702'))

        # One expiry in old catalogue: sealed day precedes settlement day (mid-month roll).
        self.assertEqual(
            _decide(self.base, old_one, (*old_one, feb_t, feb_m), day=date(2027, 1, 8), target=date(2027, 1, 11)),
            ('MXF:202702', 'TMF:202702'),
        )

        # One expiry in old catalogue: today IS the settlement day (reduced closes 13:30, expanded 13:45).
        self.assertEqual(
            _decide(self.base, (self.stock, feb_t), (self.stock, feb_t, mar_t), day=date(2027, 2, 16), target=date(2027, 2, 17)),
            ('TMF:202703',),
        )

        # One expiry in old catalogue: sealed day follows settlement day (past expiry day changes 13:30 -> 13:45).
        self.assertEqual(
            _decide(self.base, (self.stock, jan_t), (self.stock, jan_t, feb_t), day=date(2027, 1, 21), target=date(2027, 1, 22)),
            ('TMF:202702',),
        )

        # Two expiries in old catalogue.
        old_two = (self.stock, jan_t, feb_t, jan_m, feb_m)
        self.assertEqual(_decide(self.base, old_two, (*old_two, mar_t, mar_m)), ('MXF:202703', 'TMF:202703'))

        # Several (four) expiries in old catalogue.
        old_many = (self.stock, jan_t, feb_t, mar_t, apr_t)
        self.assertEqual(_decide(self.base, old_many, (*old_many, may_t)), ('TMF:202705',))

    def test_real_base_hour_change_on_sealed_day_today_or_other_day_refused(self):
        old = (self.stock, _fut('TMF', date(2027, 1, 20)), _fut('TMF', date(2027, 2, 17)))
        now = (*old, _fut('TMF', date(2027, 3, 17)))
        for day in (SEALED, TARGET, date(2027, 3, 2)):
            for field, delta in (('opens_at', timedelta(minutes=5)), ('closes_at', timedelta(minutes=-5))):
                sessions = tuple(
                    replace(row, **{field: getattr(row, field) + delta}) if row.trade_date == day else row
                    for row in self.base.sessions
                )
                changed = replace(self.base, sessions=sessions)
                with self.subTest(day=day, field=field):
                    self.assertIsNone(_decide(self.base, old, now, now_base=changed))

    def test_real_engine_sealed_close_and_spec_section_0_with_valid_sdk_code(self):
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
        scope = Scope(SIM, 'r3-engine', ('future-alias',), Market.INDEX_FUTURE)
        got = rollover_additions(
            CatalogueCut(scope, sealed_day, engine.calendar, old),
            CatalogueCut(scope, today, engine.calendar, (*old, joined)),
            HistoryCut(scope, sealed_day, EMPTY, EMPTY, EMPTY),
            (close.calendar_id, close.calendar_version),
        )
        self.assertEqual(got, ('TMF:202612',))
        # Also verify the real TAIFEX short code TMFL6 when the prior contract carries TMFK6.
        old_short = tuple(replace(b, sdk_code='TMFK6') if b is front else b for b in old)
        joined_short = replace(front, spec=spec, sdk_code='TMFL6')
        got_short = rollover_additions(
            CatalogueCut(scope, sealed_day, engine.calendar, old_short),
            CatalogueCut(scope, today, engine.calendar, (*old_short, joined_short)),
            HistoryCut(scope, sealed_day, EMPTY, EMPTY, EMPTY),
            (close.calendar_id, close.calendar_version),
        )
        self.assertEqual(got_short, ('TMF:202612',))
        # Reduced calendars without the added contract satisfy the real sealed_close_evidence judge.
        kept = {b.spec.instrument_id for b in old}
        whole = engine.catalog
        engine.catalog = Catalog(tuple(s for s in whole.instruments if s.instrument_id in kept))
        reduced = automatic_day_calendar(engine.calendar, daily_closes._supported(engine))
        accounts = {r: daily_closes._account_calendar(engine, r) for r in engine.gateways}
        engine.catalog = whole
        evidence = daily_closes.sealed_close_evidence(engine, today, reduced, tuple(sorted(engine.gateways)), accounts.__getitem__)
        self.assertEqual(evidence.previous_trade_date, sealed_day)


class RulingLateFamilyAndStricterContractTests(unittest.TestCase):
    def setUp(self):
        self.base = built_in_calendar()
        self.stock = _stock()
        self.old = (
            self.stock,
            _fut('TMF', date(2027, 1, 20)),
            _fut('TMF', date(2027, 2, 17)),
            _fut('MXF', date(2027, 1, 20)),
            _fut('MXF', date(2027, 2, 17)),
        )

    def test_missing_product_family_appearing_next_day_stays_refused(self):
        tmf_only = (self.stock, _fut('TMF', date(2027, 1, 20)), _fut('TMF', date(2027, 2, 17)))
        self.assertIsNone(_decide(self.base, tmf_only, (*tmf_only, _fut('MXF', date(2027, 3, 17)))))
        self.assertIsNone(
            _decide(
                self.base,
                tmf_only,
                (*tmf_only, _fut('MXF', date(2027, 1, 20)), _fut('MXF', date(2027, 2, 17))),
                day=date(2027, 1, 18),
                target=date(2027, 1, 19),
            )
        )
        mxf_only = (self.stock, _fut('MXF', date(2027, 1, 20)), _fut('MXF', date(2027, 2, 17)))
        self.assertIsNone(_decide(self.base, mxf_only, (*mxf_only, _fut('TMF', date(2027, 3, 17)))))

    def test_added_sdk_code_must_belong_to_product_and_month(self):
        # Valid real TAIFEX short codes and canonical root+YYYYMM codes are accepted.
        for code in ('TMFC7', 'TMF202703'):
            with self.subTest(valid=code):
                self.assertEqual(_decide(self.base, self.old, (*self.old, _fut('TMF', date(2027, 3, 17), sdk=code))), ('TMF:202703',))
        for code in ('MXFC7', 'MXF202703'):
            with self.subTest(valid=code):
                self.assertEqual(_decide(self.base, self.old, (*self.old, _fut('MXF', date(2027, 3, 17), sdk=code))), ('MXF:202703',))

        # Wrong product, wrong month, wrong year digit, option, weekly, alias prefix, or synthetic code are refused.
        for bad_root, bad_code in (
            ('TMF', 'MXFC7'),
            ('TMF', 'MXF202703'),
            ('TMF', 'TXO20000C7'),
            ('TMF', 'TMFD7'),
            ('TMF', 'TMFC8'),
            ('TMF', 'TMF202704'),
            ('TMF', 'TMF1C7'),
            ('TMF', 'TMFM7'),
            ('TMF', 'tmfc7'),
            ('TMF', 'SYNDEC6'),
            ('TMF', 'SYNMAR7'),
            ('MXF', 'TMFC7'),
            ('MXF', 'MTXC7'),
            ('MXF', 'MXFD7'),
            ('MXF', 'MXF202704'),
        ):
            with self.subTest(root=bad_root, bad=bad_code):
                self.assertIsNone(_decide(self.base, self.old, (*self.old, _fut(bad_root, date(2027, 3, 17), sdk=bad_code))))

        # Mismatched underlying or calendar_id on an added contract is refused.
        self.assertIsNone(_decide(self.base, self.old, (*self.old, _fut('TMF', date(2027, 3, 17), underlying='2330'))))
        self.assertIsNone(_decide(self.base, self.old, (*self.old, _fut('TMF', date(2027, 3, 17), calendar_id='other-cal'))))

    def test_added_expiry_must_be_product_settlement_day_and_trading_day(self):
        # Regular official 2027-03 settlement day accepted; weekly or holiday dates refused.
        self.assertEqual(_decide(self.base, self.old, (*self.old, _fut('TMF', date(2027, 3, 17)))), ('TMF:202703',))
        for bad_expiry in (date(2027, 3, 1), date(2027, 3, 3), date(2027, 3, 10), date(2027, 3, 18), date(2027, 3, 24)):
            with self.subTest(bad_expiry=bad_expiry):
                self.assertIsNone(_decide(self.base, self.old, (*self.old, _fut('TMF', bad_expiry))))

        # Holiday postponement from official TAIFEX schedule: 2027-09 third Wednesday is 09-15 (holiday), settles 09-16.
        self.assertIsNone(_decide(self.base, self.old, (*self.old, _fut('TMF', date(2027, 9, 15)))))
        self.assertEqual(_decide(self.base, self.old, (*self.old, _fut('TMF', date(2027, 9, 16)))), ('TMF:202709',))

        # Emergency holiday removing the official settlement day from the base calendar must refuse it.
        closed_mar17 = replace(self.base, sessions=tuple(s for s in self.base.sessions if s.trade_date != date(2027, 3, 17)))
        self.assertIsNone(_decide(closed_mar17, self.old, (*self.old, _fut('TMF', date(2027, 3, 17)))))

        # Night-only session on the settlement date is not a DAY trading day.
        night_only = TradingSession(
            date(2027, 3, 17),
            datetime(2027, 3, 17, 15, 0, tzinfo=TZ),
            datetime(2027, 3, 17, 18, 0, tzinfo=TZ),
            'NIGHT',
        )
        sessions = tuple(night_only if s.trade_date == date(2027, 3, 17) else s for s in self.base.sessions)
        night_cal = replace(self.base, sessions=sessions)
        self.assertIsNone(_decide(night_cal, self.old, (*self.old, _fut('TMF', date(2027, 3, 17)))))

        # Beyond bundled taifex_expiries.json: 2028-01 uses third_wednesday (2028-01-19), postponed if holiday in base.
        old_late = (self.stock, _fut('TMF', date(2027, 11, 17)), _fut('TMF', date(2027, 12, 15)))
        self.assertEqual(
            _decide(self.base, old_late, (*old_late, _fut('TMF', date(2028, 1, 19))), day=date(2027, 12, 16), target=date(2027, 12, 17)),
            ('TMF:202801',),
        )
        for bad_2028 in (date(2028, 1, 12), date(2028, 1, 20), date(2028, 1, 22)):
            with self.subTest(bad_2028=bad_2028):
                self.assertIsNone(
                    _decide(self.base, old_late, (*old_late, _fut('TMF', bad_2028)), day=date(2027, 12, 16), target=date(2027, 12, 17))
                )

        # Synthetic 2028-01 calendar where third Wednesday 2028-01-19 is closed and 2028-01-20 is next trading day.
        jan28 = tuple(
            TradingSession(d, datetime.combine(d, time(8, 45), TZ), datetime.combine(d, time(13, 45), TZ))
            for d in (date(2027, 12, 16), date(2027, 12, 17), date(2028, 1, 18), date(2028, 1, 20), date(2028, 1, 21))
        )
        cal28 = TradingCalendar('cal-2028', 'v1', 'SYNTHETIC', jan28)
        self.assertIsNone(_decide(cal28, old_late, (*old_late, _fut('TMF', date(2028, 1, 19))), day=date(2027, 12, 16), target=date(2027, 12, 17)))
        self.assertEqual(
            _decide(cal28, old_late, (*old_late, _fut('TMF', date(2028, 1, 20))), day=date(2027, 12, 16), target=date(2027, 12, 17)),
            ('TMF:202801',),
        )


class MutantKillTests(unittest.TestCase):
    def setUp(self):
        self.base = built_in_calendar()
        self.stock = _stock()
        self.old = (
            self.stock,
            _fut('TMF', date(2027, 1, 20)),
            _fut('TMF', date(2027, 2, 17)),
        )
        self.added = (_fut('TMF', date(2027, 3, 17)),)

    def test_m27_unsupported_old_future_in_both_cuts_is_refused(self):
        unsupported = (
            ('TXF', _fut('TXF', date(2027, 1, 20), sdk='TXFA7', multiplier=D('200'))),
            ('EXF', _fut('EXF', date(2027, 1, 20), sdk='EXFA7', multiplier=D('4000'))),
            ('weekly_root', _fut('MX1', date(2027, 1, 20), sdk='MX1A7')),
            ('wrong_exchange', _fut('TMF', date(2027, 1, 20), sdk='TMFA7X', instrument_id='TMF:202701', exchange='SGX')),
            ('wrong_multiplier', _fut('TMF', date(2027, 4, 21), sdk='TMFD7', multiplier=D('50'))),
            ('wrong_lot_size', _fut('TMF', date(2027, 4, 21), sdk='TMFD7', lot_size=2)),
        )
        for name, bad_old in unsupported:
            old = (*self.old, bad_old) if bad_old.spec.instrument_id != 'TMF:202701' else (self.stock, bad_old, _fut('TMF', date(2027, 2, 17)))
            key_all = _key(self.base, self.old if bad_old.spec.instrument_id != 'TMF:202701' else (self.stock, _fut('TMF', date(2027, 2, 17))))
            key_fut = _key(
                self.base,
                self.old if bad_old.spec.instrument_id != 'TMF:202701' else (_fut('TMF', date(2027, 2, 17)),),
                Market.INDEX_FUTURE,
            )
            with self.subTest(name):
                self.assertIsNone(_decide(self.base, old, (*old, *self.added), key=key_all))
                self.assertIsNone(_decide(self.base, old, (*old, *self.added), market=Market.INDEX_FUTURE, key=key_fut))

    def test_m33_future_carrying_stock_grid_is_refused_in_old_and_added(self):
        added_grid = StockGridEvidence('TMFC7', 'TSE', 'COMMON_STOCK', 'TW0002330008', 'ESVUFR', TSE_URI, '2027-01-20', 'a' * 64, STAMP)
        bad_added = _fut('TMF', date(2027, 3, 17), sdk='TMFC7', grid=added_grid)
        self.assertIsNone(_decide(self.base, self.old, (*self.old, bad_added)))
        self.assertIsNone(_decide(self.base, self.old, (*self.old, bad_added), market=Market.INDEX_FUTURE))

        old_grid = StockGridEvidence('TMFA7', 'TSE', 'COMMON_STOCK', 'TW0002330008', 'ESVUFR', TSE_URI, '2027-01-20', 'a' * 64, STAMP)
        bad_old = (self.stock, _fut('TMF', date(2027, 1, 20), sdk='TMFA7', grid=old_grid), _fut('TMF', date(2027, 2, 17)))
        self.assertIsNone(_decide(self.base, bad_old, (*bad_old, *self.added)))
        self.assertIsNone(_decide(self.base, bad_old, (*bad_old, *self.added), market=Market.INDEX_FUTURE))
