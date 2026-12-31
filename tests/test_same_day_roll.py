from datetime import date
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch
import test_m15_roll_calendar_evidence as fixture
from quantlab.trading.runtime import roll_calendar_evidence as r
from quantlab.trading.runtime.same_day_roll import same_day_additions as check
from quantlab.trading.domain.models import Market


class SameDay(TestCase):
    def setUp(self):
        x = fixture.RolloverEvidenceTests()
        x.setUp()
        self.old = x.old
        self.now = replace(x.now, trade_date=x.old.trade_date)
        self.hist = x.history
        self.key = fixture.CALENDAR_KEY

    def test_current_two_products_never_relabels_cross_day(self):
        self.assertEqual(check(self.old, self.now, self.hist, self.key), ('MXF:202703', 'TMF:202703'))
        self.assertIsNone(r.rollover_additions(self.old, self.now, self.hist, self.key))
        self.assertIsNone(check(self.old, replace(self.now, trade_date=fixture.TARGET), self.hist, self.key))
        self.assertIsNone(check(self.old, self.now, replace(self.hist, through=fixture.TARGET), self.key))

    def test_complete_current_history_required(self):
        for key in ('orders', 'positions', 'closing_quotes'):
            for value in (None, frozenset([fixture.MARCH]), frozenset([('TAIFEX', 'MXF', '202703')])):
                with self.subTest(key=key, value=value):
                    self.assertIsNone(check(self.old, self.now, replace(self.hist, **{key: value}), self.key))

    def test_scope_seal_and_retained_terms(self):
        self.assertIsNone(check(self.old, self.now, self.hist, list(self.key)))
        self.assertIsNone(check(self.old, self.now, self.hist, (self.key[0], 'unverified')))
        for market in (Market.STOCK, Market.INDEX_FUTURE):
            self.assertIsNone(check(self.old, replace(self.now, scope=replace(self.old.scope, market=market)), self.hist, self.key))
        self.assertIsNone(check(self.old, replace(self.now, bindings=self.now.bindings[1:]), self.hist, self.key))
        self.assertIsNone(check(self.old, replace(self.now, base=replace(self.old.base, source='other')), self.hist, self.key))
        self.assertIsNone(check(self.old, self.old, self.hist, self.key))

    def test_official_table_wins_over_computed_wednesday(self):
        new_day = date(2027, 3, 18)
        changed = tuple(replace(x, spec=replace(x.spec, expiry=new_day)) if x.spec.delivery_month == '202703' else x for x in self.now.bindings)
        with patch.object(r, 'official_expiry_dates', return_value={'202703': new_day}):
            self.assertIsNone(check(self.old, self.now, self.hist, self.key))
            self.assertEqual(check(self.old, replace(self.now, bindings=changed), self.hist, self.key), ('MXF:202703', 'TMF:202703'))

    def test_expansion_cannot_change_current_close(self):
        front = tuple(b for b in self.old.bindings if b.spec.delivery_month != '202702')
        old = replace(self.old, bindings=front)
        actual = r._projection(old.base, front, old.scope.market)
        full = r._projection(self.old.base, self.old.bindings, old.scope.market)
        self.assertNotEqual(r._day_hours(actual, old.trade_date), r._day_hours(full, old.trade_date))
        self.assertIsNone(check(old, self.old, self.hist, r._ids(actual)))
