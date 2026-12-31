"""Offline unit vectors for the comparison only; no live or simulated orders."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import unittest
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, QuantityUnit
from quantlab.trading.runtime.roll_calendar_evidence import CatalogueCut, HistoryCut, Scope, rollover_additions


TZ = ZoneInfo('Asia/Taipei')
D = Decimal
SEALED = date(2027, 1, 20)
TARGET = date(2027, 1, 21)
OBSERVED = datetime(2027, 1, 19, 12, tzinfo=TZ)
MARCH = ('TAIFEX', 'TMF', '202703')
EMPTY = frozenset()
CALENDAR_KEY = ('automatic:2da957346e35bbc83a31a586', 'official-automatic-day-hours-v1:b9385385f9fad731b7b826db')


def _base():
    dates = [date(2027, 1, d) for d in (18, 19, 20, 21, 22, 25)]
    rows = tuple(TradingSession(d, datetime.combine(d, time(8, 45), TZ), datetime.combine(d, time(13, 45), TZ)) for d in dates)
    return TradingCalendar('fixture-calendar', 'fixture-v1', 'SYNTHETIC', rows)


def _future(root, month, expiry):
    spec = InstrumentSpec(
        root + ':' + month,
        Market.INDEX_FUTURE,
        'TWD',
        QuantityUnit.CONTRACT,
        1,
        D('10') if root == 'TMF' else D('50'),
        D('1'),
        root,
        'fixture-v1',
        'SYNTHETIC',
        OBSERVED,
        expiry=expiry,
        margin=D('50000'),
        exchange='TAIFEX',
        delivery_month=month,
    )
    return InstrumentBinding(spec, root + month)


def _stock():
    spec = InstrumentSpec(
        'TWSE:2330',
        Market.STOCK,
        'TWD',
        QuantityUnit.SHARE,
        1000,
        D('1'),
        D('1'),
        '2330',
        'fixture-v1',
        'SYNTHETIC',
        OBSERVED,
        exchange='TWSE',
    )
    return InstrumentBinding(spec, '2330')


class RolloverEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.base = _base()
        self.scope = Scope(Environment.BROKER_SIMULATION, 'sandbox-ledger', ('future-alias', 'stock-alias'), None)
        self.stock = _stock()
        first = tuple(_future(root, '202701', SEALED) for root in ('TMF', 'MXF'))
        second = tuple(_future(root, '202702', date(2027, 2, 17)) for root in ('TMF', 'MXF'))
        self.old = CatalogueCut(self.scope, SEALED, self.base, (self.stock, *first, *second))
        self.new = tuple(_future(root, '202703', date(2027, 3, 17)) for root in ('TMF', 'MXF'))
        self.now = CatalogueCut(self.scope, TARGET, self.base, (*self.old.bindings, *self.new))
        self.history = HistoryCut(self.scope, SEALED, EMPTY, EMPTY, EMPTY)

    def compare(self, *, old=None, now=None, history=None, key=CALENDAR_KEY):
        return rollover_additions(old or self.old, now or self.now, self.history if history is None else history, key)

    def test_two_supported_months_reproduce_both_pinned_identifiers(self):
        self.assertEqual(self.compare(), ('MXF:202703', 'TMF:202703'))

    def test_intraday_refresh_witness_preserves_terms_despite_observation_stamp(self):
        retained = tuple(replace(b, spec=replace(b.spec, effective_at=OBSERVED + timedelta(days=2))) for b in self.old.bindings)
        self.assertEqual(self.compare(now=replace(self.now, bindings=(*reversed(retained), self.new[0]))), ('TMF:202703',))

    def test_unrelated_or_empty_delta_is_not_an_exception(self):
        self.assertIsNone(self.compare(now=replace(self.now, bindings=self.old.bindings)))
        extra = replace(self.stock, spec=replace(self.stock.spec, instrument_id='TWSE:2412'), sdk_code='2412')
        self.assertIsNone(self.compare(now=replace(self.now, bindings=(*self.now.bindings, extra))))

    def test_all_historical_categories_must_be_known_and_exclude_added_physical_contract(self):
        for group in ('orders', 'positions', 'closing_quotes'):
            for value in (frozenset((MARCH,)), None, frozenset(('unresolved',))):
                with self.subTest(group=group, value=value):
                    self.assertIsNone(self.compare(history=replace(self.history, **{group: value})))

    def test_unchanged_older_lot_is_not_a_rollover_order(self):
        history = replace(self.history, positions=frozenset((('TAIFEX', 'TMF', '202701'),)))
        self.assertEqual(self.compare(history=history), ('MXF:202703', 'TMF:202703'))

    def test_scope_calendar_and_history_cut_must_match_exactly(self):
        for attr, value in (
            ('environment', Environment.LIVE),
            ('environment', Environment.LOCAL),
            ('ledger_id', 'different'),
            ('account_set', ('other',)),
            ('market', Market.STOCK),
        ):
            with self.subTest(attr=attr, value=value):
                self.assertIsNone(self.compare(now=replace(self.now, scope=replace(self.scope, **{attr: value}))))
                self.assertIsNone(self.compare(history=replace(self.history, scope=replace(self.scope, **{attr: value}))))
        self.assertIsNone(self.compare(history=replace(self.history, through=SEALED - timedelta(days=1))))

    def test_both_projection_identifiers_required_and_no_guessed_old_cut(self):
        self.assertIsNone(self.compare(key=(CALENDAR_KEY[0], 'other')))
        self.assertIsNone(self.compare(key=('other', CALENDAR_KEY[1])))
        self.assertIsNone(rollover_additions(None, self.now, self.history, CALENDAR_KEY))
        self.assertIsNone(rollover_additions(self.old, self.now, None, CALENDAR_KEY))

    def test_removed_or_changed_stock_binding_refused_even_when_projection_would_not_see_it(self):
        self.assertIsNone(self.compare(now=replace(self.now, bindings=self.now.bindings[1:])))
        changes = (replace(self.stock, sdk_code='real-other'), replace(self.stock, spec=replace(self.stock.spec, tick_size=D('2'))))
        for change in changes:
            with self.subTest(change=change):
                self.assertIsNone(self.compare(now=replace(self.now, bindings=(change, *self.now.bindings[1:]))))

    def test_new_alias_duplicate_sdk_and_month_mismatch_rejected(self):
        extra = self.new[0]
        alias = replace(extra, spec=replace(extra.spec, instrument_id='TAIFEX:TMF:202703'), sdk_code='alias')
        self.assertIsNone(self.compare(now=replace(self.now, bindings=(*self.now.bindings, alias))))
        wrongs = (
            replace(extra, sdk_code=self.stock.sdk_code),
            replace(extra, spec=replace(extra.spec, instrument_id='TMF:202704')),
            replace(extra, spec=replace(extra.spec, multiplier=D('50'))),
            replace(extra, spec=replace(extra.spec, instrument_id='OTHER:202703')),
        )
        for wrong in wrongs:
            with self.subTest(wrong=wrong):
                self.assertIsNone(self.compare(now=replace(self.now, bindings=(*self.old.bindings, wrong))))

    def test_backward_month_is_not_a_new_forward_contract(self):
        oldmonth = _future('TMF', '202612', date(2026, 12, 16))
        self.assertIsNone(self.compare(now=replace(self.now, bindings=(*self.now.bindings, oldmonth))))

    def test_version_source_holiday_and_raw_session_change_refused(self):
        base = self.base
        altered = replace(base.sessions[0], opens_at=base.sessions[0].opens_at + timedelta(minutes=1))
        for changed in (
            replace(base, version='v2'),
            replace(base, source='different'),
            replace(base, sessions=base.sessions[1:]),
            replace(base, sessions=(altered, *base.sessions[1:])),
        ):
            with self.subTest(changed=changed):
                self.assertIsNone(self.compare(now=replace(self.now, base=changed)))

    def test_aggregate_old_close_hour_changed_even_if_removal_recreates_both_identifiers(self):
        bindings = self.old.bindings[:3]
        old = replace(self.old, bindings=bindings)
        previous = automatic_day_calendar(self.base, tuple(b.spec for b in bindings))
        next_ = replace(self.now, bindings=(*bindings, *self.new))
        expanded = automatic_day_calendar(self.base, tuple(b.spec for b in next_.bindings))
        self.assertEqual(previous.day_session(SEALED).closes_at.time(), time(13, 30))
        self.assertEqual(expanded.day_session(SEALED).closes_at.time(), time(13, 45))
        self.assertEqual(self.compare(old=old, now=next_, key=(previous.calendar_id, previous.version)), ('MXF:202703', 'TMF:202703'))

    def test_base_hours_changed_on_sealed_day_or_today_still_refused(self):
        for target_day in (SEALED, TARGET):
            for field, delta in (('opens_at', timedelta(minutes=1)), ('closes_at', timedelta(minutes=-15))):
                sessions = tuple(replace(row, **{field: getattr(row, field) + delta}) if row.trade_date == target_day else row for row in self.base.sessions)
                changed = replace(self.base, sessions=sessions)
                reduced = automatic_day_calendar(changed, tuple(b.spec for b in self.old.bindings))
                with self.subTest(day=target_day, field=field):
                    self.assertEqual((reduced.calendar_id, reduced.version), CALENDAR_KEY)
                    self.assertIsNone(self.compare(now=replace(self.now, base=changed)))

    def test_skipped_or_same_day_not_admitted(self):
        for wrong in (SEALED, date(2027, 1, 22)):
            with self.subTest(wrong=wrong):
                self.assertIsNone(self.compare(now=replace(self.now, trade_date=wrong)))

    def test_per_account_futures_projection_not_ledger_wide_or_stock_projection(self):
        futures = replace(self.scope, account_set=('future-alias',), market=Market.INDEX_FUTURE)

        def in_scope(key):
            return self.compare(
                old=replace(self.old, scope=futures), now=replace(self.now, scope=futures), history=replace(self.history, scope=futures), key=key
            )

        key = ('automatic:4901893ecf424aab74a1a237', 'official-automatic-day-hours-v1:e9a1de2c61348e0fa3fd3d71')
        self.assertEqual(in_scope(key), ('MXF:202703', 'TMF:202703'))
        self.assertIsNone(in_scope(CALENDAR_KEY))

    def test_expiry_bound_uses_explicit_next_verified_day_not_seal_or_civil_next_day(self):
        # This deliberately sparse synthetic calendar keeps every other witness
        # valid, including the full projected old and expanded session hours.
        extra = self.new[0]
        for target, expected in ((date(2027, 3, 16), ('TMF:202703',)), (date(2027, 3, 17), None), (date(2027, 3, 18), None)):
            with self.subTest(target=target):
                dates = (SEALED - timedelta(days=1), SEALED, target, target + timedelta(days=1))
                sessions = tuple(TradingSession(d, datetime.combine(d, time(8, 45), TZ), datetime.combine(d, time(13, 45), TZ)) for d in dates)
                base = replace(self.base, sessions=sessions)
                old = replace(self.old, base=base)
                now = replace(old, trade_date=target, bindings=(*old.bindings, extra))
                before = automatic_day_calendar(base, tuple(b.spec for b in old.bindings))
                after = automatic_day_calendar(base, tuple(b.spec for b in now.bindings))
                self.assertEqual(before.advance(SEALED, 1), target)
                self.assertEqual(before.sessions, after.sessions)
                self.assertNotEqual(before.calendar_id, after.calendar_id)
                self.assertEqual(self.compare(old=old, now=now, key=(before.calendar_id, before.version)), expected)

    def test_year_zero_invalidates_whole_history_cut_in_each_category(self):
        # Malformed evidence cannot be silently discarded from mixed history.
        valid = ('TAIFEX', 'TMF', '202701')
        bad = ('TAIFEX', 'MXF', '000001')
        for field in ('orders', 'positions', 'closing_quotes'):
            with self.subTest(field=field):
                known = replace(self.history, **{field: frozenset((valid,))})
                self.assertEqual(self.compare(history=known), ('MXF:202703', 'TMF:202703'))
                mixed = replace(known, **{field: frozenset((valid, bad))})
                self.assertIsNone(self.compare(history=mixed))
