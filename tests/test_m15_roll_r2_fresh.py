"""Additional independent pure-data vectors. No SDK calls or account operations."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
import unittest

import test_m15_roll_independent as prior
from quantlab.trading.domain.calendar import TradingSession
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.runtime.roll_calendar_evidence import rollover_additions


class IndependentR2(unittest.TestCase):
    def setUp(self):
        # Reuse the reviewed immutable test data only; no inherited test methods.
        self.f = prior.IndependentRollover()
        self.f.setUp()

    def test_night_only_date_is_not_the_next_verified_day(self):
        f = self.f
        day_after = date(2027, 1, 22)
        night = TradingSession(prior.N, datetime.combine(prior.N, time(15), prior.TZ), datetime.combine(prior.N, time(18), prior.TZ), 'NIGHT')
        base = replace(f.o.base, sessions=(*f.o.base.sessions[:2], night, f.o.base.sessions[-1]))
        o = replace(f.o, base=base)
        n = replace(f.n, base=base)
        self.assertIn(prior.N, base.days)
        projected = automatic_day_calendar(base, tuple(b.spec for b in o.bindings))
        self.assertNotIn(prior.N, projected.days)
        self.assertEqual(projected.advance(prior.P, 1), day_after)
        self.assertIsNone(f.decide(o, n))
        self.assertEqual(f.decide(o, replace(n, trade_date=day_after)), ('MXF:202704', 'TMF:202703'))

    def test_one_expired_addition_blocks_valid_sibling_without_reclassifying_old_debt(self):
        f = self.f
        same = f.mar.spec.expiry
        base = prior.dates(prior.P, same, same + timedelta(days=1))
        o = replace(f.o, base=base)
        n = replace(f.n, base=base, trade_date=same)
        h = replace(f.h, orders=frozenset((prior.JAN,)), positions=frozenset((prior.JAN,)))
        self.assertEqual(automatic_day_calendar(base, tuple(b.spec for b in o.bindings)).advance(prior.P, 1), same)
        self.assertEqual(f.decide(o, replace(n, bindings=(*o.bindings, f.apr)), h), ('MXF:202704',))
        self.assertIsNone(f.decide(o, n, h))
        self.assertIsNone(f.decide(o, replace(n, bindings=tuple(reversed(n.bindings))), h))

    def test_identical_yyyymm_other_root_history_is_not_debt_of_this_root(self):
        f = self.f
        n = replace(f.n, bindings=(*f.o.bindings, f.mar))
        for field in ('orders', 'positions', 'closing_quotes'):
            with self.subTest(field=field):
                h = replace(f.h, **{field: frozenset((('TAIFEX', 'MXF', '202703'), prior.JAN))})
                self.assertEqual(f.decide(n=n, h=h), ('TMF:202703',))
                h = replace(h, **{field: getattr(h, field) | {prior.MAR}})
                self.assertIsNone(f.decide(n=n, h=h))

    def test_interleaved_two_future_additions_must_both_advance_same_root_maximum(self):
        f = self.f
        may = prior.fut('TMF', date(2027, 5, 19))
        jun = prior.fut('TMF', date(2027, 6, 16))
        newer = prior.fut('TMF', date(2027, 8, 18))
        o = replace(f.o, bindings=(f.jan, f.stock, may, f.feb))
        n = replace(f.n, bindings=(newer, f.stock, f.jan, jun, f.feb, may))
        self.assertEqual(f.decide(o, n), ('TMF:202706', 'TMF:202708'))
        self.assertIsNone(f.decide(o, replace(n, bindings=(*n.bindings, f.mar))))
        self.assertIsNone(f.decide(o, replace(n, bindings=tuple(x for x in n.bindings if x is not may))))

    def test_cross_root_introduction_not_evidence_of_roll_of_known_root(self):
        f = self.f
        o = replace(f.o, bindings=(f.feb, f.stock))
        n = replace(f.n, bindings=(*o.bindings, f.apr))
        self.assertEqual(f.decide(o, n), ('MXF:202704',))
        self.assertIsNone(f.decide(o, replace(n, bindings=(f.mar, *n.bindings))))

    def test_changing_unselected_account_stock_economics_vetoes_futures_only_delta(self):
        f = self.f
        scope = replace(f.o.scope, market=Market.INDEX_FUTURE, account_set=('A',))
        o, n, h = replace(f.o, scope=scope), replace(f.n, scope=scope), replace(f.h, scope=scope)
        changed = replace(f.stock, spec=replace(f.stock.spec, corporate_action_version='unexpected'))
        bad = replace(n, bindings=tuple(changed if r is f.stock else r for r in n.bindings))
        self.assertEqual(prior.sealed(n), prior.sealed(bad))
        self.assertEqual(f.decide(o, n, h), ('MXF:202704', 'TMF:202703'))
        self.assertIsNone(f.decide(o, bad, h))

    def test_invalid_contaminating_month_keys_are_not_clean_even_with_only_one_valid_sibling(self):
        f = self.f
        for root, month in (('TXF', '202705'), ('TMF', '202700'), ('MXF', '202713'), ('MXF', '2027\u0660\u0665')):
            for field in ('orders', 'positions', 'closing_quotes'):
                with self.subTest(root=root, month=month, field=field):
                    h = replace(f.h, **{field: frozenset((prior.JAN, ('TAIFEX', root, month)))})
                    self.assertIsNone(f.decide(h=h))

    def test_matching_all_three_cuts_cannot_turn_live_or_stock_only_scope_into_rollover(self):
        f = self.f
        for s in (
            replace(f.o.scope, environment=Environment.LIVE),
            replace(f.o.scope, environment=Environment.LOCAL),
            replace(f.o.scope, market=Market.STOCK, account_set=('B',)),
        ):
            with self.subTest(scope=s):
                o, n, h = replace(f.o, scope=s), replace(f.n, scope=s), replace(f.h, scope=s)
                self.assertIsNone(rollover_additions(o, n, h, prior.sealed(o)))
