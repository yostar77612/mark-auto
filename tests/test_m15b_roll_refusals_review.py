"""Second independent review: try to make the D1 relaxation (drop `not today_matches`) accept something it must refuse."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
import test_m15b_roll_b1 as b1
import test_m15b_roll_review as rv
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.manual_book import manual_day_ready
from quantlab.trading.runtime import rollover_runtime
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from test_m12_preparation import failed
from test_m15b_roll_b1 import D1, D2, RolloverRehearsal
from test_m15b_roll_b3_and_rulings import _add_month_to_resources

D = Decimal


def change_tick(app, instrument_id, then=None):
    def transform(ref, res):
        if then is not None:
            res = then(ref, res)
        rows = tuple(replace(b, spec=replace(b.spec, tick_size=D('2'))) if b.spec.instrument_id == instrument_id else b for b in res.bindings)
        return replace(res, catalog=Catalog(tuple(b.spec for b in rows)), bindings=rows)

    return transform


def morning(case, app):
    app.restart(rehearsal.taipei(D2, 9, 10), wait_rollover=True, run_diagnostic=False)
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.cycle()
    app.resume_manual_all()
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.diagnostic()
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.cycle()
    view = case.assert_ready_rolled(app, 'morning')
    case.assertTrue(app.confirm(view).accepted)


class Base(rv.Base):
    def assert_refused(self, app, label, orders_mark):
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        app.wait_rollover()
        view = app.prepare()
        item = app.baseline_item(view)
        self.state_line(app, f'{label} baseline={item.state}/{item.code} ready={view.ready} failed={failed(view)}')
        self.assertNotEqual(item.state, 'PASS', (label, failed(view)))
        self.assertFalse(view.ready)
        self.assertFalse(any(manual_day_ready(app.engine, b) for b in app.engine.state.manual_books))
        self.assertTrue(app.engine.state.automatic.auto_paused)
        self.assertEqual(app.broker.requests, orders_mark)


class MorningThenForbiddenChange(Base):
    def _join_with(self, transform_factory, label, base=None):
        app = self.running_d2()
        morning(self, app)
        mark = app.broker.requests
        app.resource_transform = transform_factory(app)
        if base is not None:
            app.base_calendar_override = base
        app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=True)
        self.assertIn('TMF:202704', {s.instrument_id for s in app.engine.catalog.instruments})
        self.assert_refused(app, label, mark)

    def test_tick_of_kept_contract_changes_with_the_new_month(self):
        self._join_with(lambda app: change_tick(app, 'TMF:202702', _add_month_to_resources(app, offset=2)), 'tick')

    def test_later_holiday_appears_with_the_new_month(self):
        base = built_in_calendar()
        rows = tuple(s for s in base.sessions if s.trade_date != date(2027, 2, 1))
        self._join_with(lambda app: _add_month_to_resources(app, offset=2), 'holiday', replace(base, sessions=rows))

    def test_kept_contract_changed_in_the_morning_and_stays_changed(self):
        app = self.running_d2()
        app.resource_transform = change_tick(app, 'TMF:202702')
        app.restart(rehearsal.taipei(D2, 9, 10), wait_rollover=True, run_diagnostic=False)
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        first = app.baseline_item(app.prepare())
        mark = app.broker.requests
        april = _add_month_to_resources(app, offset=2)
        app.resource_transform = change_tick(app, 'TMF:202702', april)
        app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=True)
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        view = app.prepare()
        item = app.baseline_item(view)
        self.state_line(app, f'morning-tick-persists first={first.state}/{first.code} now={item.state}/{item.code}')
        self.assertEqual(app.broker.requests, mark)


class WholeProductLate(Base):
    def test_mxf_joins_mid_morning_after_a_morning_login(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=False, start_day=D1)
        app.broker.months = ('202702', '202703', '202704')
        app.setup_day0()
        app.seal_day(D1, fut_price=D('29000'))
        app.advance_and_renew(rehearsal.taipei(D2, 9, 5), wait_rollover=True)
        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertTrue(app.confirm(view).accepted)
        app.restart(rehearsal.taipei(D2, 9, 10), wait_rollover=True, run_diagnostic=False)
        app.broker.mxf = True
        mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=True)
        self.assertIn('MXF:202702', {s.instrument_id for s in app.engine.catalog.instruments})
        self.assert_refused(app, 'mxf-late', mark)


class SecondJoinAfterTrade(Base):
    def test_join_trade_second_join_then_restart(self):
        with patch.dict(b1.EXP, {'202705': date(2027, 5, 19)}), patch.dict(b1.CODES, {('TMF', '202705'): 'TMFE7', ('MXF', '202705'): 'MXFE7'}):
            app = self.running_d2()
            morning(self, app)
            app.resource_transform = _add_month_to_resources(app, offset=2)
            app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=True)
            view = self.assert_ready_rolled(app, 'april')
            self.assertTrue(app.confirm(view).accepted)
            rv.manual_round_trip(self, app, 'TMF:202704', 'TMFD7')
            app.broker.months = ('202702', '202703', '202704', '202705')
            first, second = _add_month_to_resources(app, offset=2), _add_month_to_resources(app, offset=3)
            app.resource_transform = lambda ref, res: second(ref, first(ref, res))
            mark = app.broker.requests
            app.advance_and_renew(rehearsal.taipei(D2, 11, 0), wait_rollover=True)
            self.assertIn('TMF:202705', {s.instrument_id for s in app.engine.catalog.instruments})
            self.assert_ready_rolled(app, 'may-after-trade')
            self.assertEqual(app.broker.requests, mark)
            app.restart(rehearsal.taipei(D2, 11, 30), wait_rollover=True, run_diagnostic=False)
            rv.relogin_and_check(self, app, 'may-restart')


class SyntheticActivity(Base):
    """The comparison is a pure function of one captured snapshot: vary only the ledger history in it."""

    def test_activity_matrix(self):
        app = self.running_d2()
        morning(self, app)
        app.resource_transform = _add_month_to_resources(app, offset=2)
        app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=True)
        coordinator = app.bundle.manual_runtime.rollover
        coordinator.wait()
        coordinator.reset()
        snap, _ = coordinator._capture()
        self.assertIsNotNone(snap)
        states = rollover_runtime._read_resource_journal(snap.journal_path)
        seen = rollover_runtime._first_seen_time(states, 'TMF:202704')
        account = app.fut_alias
        order = snap.orders[-1]
        second = timedelta(seconds=1)

        def order_at(moment, **extra):
            return replace(
                order,
                order_id='synthetic',
                plan=replace(order.plan, instrument_id='TMF:202704', decision_at=moment, deadline=moment + timedelta(minutes=5)),
                **extra,
            )

        def request_at(moment):
            return SimpleNamespace(
                scope=SimpleNamespace(account_ref=account), plan=SimpleNamespace(instrument_id='TMF:202704', decision_at=moment), order_id=''
            )

        def quote(day, moment):
            return SimpleNamespace(
                account_ref=account,
                trade_date=day,
                quote=SimpleNamespace(instrument_id='TMF:202704', source_at=moment),
                bar=SimpleNamespace(instrument_id='TMF:202704'),
            )

        def lot(day):
            return SimpleNamespace(account_ref=account, instrument_id='TMF:202704', holding_origin=day, entry_trade_date=day, quantity=1, lot_id='synthetic')

        yesterday = rehearsal.taipei(D1, 10, 0)
        cases = {
            'control': ({}, ['PREVIOUS_DAY', 'SAME_DAY']),
            'order after listing': (dict(orders=(*snap.orders, order_at(seen + second))), ['PREVIOUS_DAY']),
            'order before listing': (dict(orders=(*snap.orders, order_at(seen - second))), []),
            'order on sealed day': (dict(orders=(*snap.orders, order_at(yesterday))), []),
            'request after listing': (dict(manual_requests=(*snap.manual_requests, request_at(seen + second))), ['PREVIOUS_DAY']),
            'request before listing': (dict(manual_requests=(*snap.manual_requests, request_at(seen - second))), []),
            'request on sealed day': (dict(manual_requests=(*snap.manual_requests, request_at(yesterday))), []),
            'quote after listing': (dict(closing_quotes=(*snap.closing_quotes, quote(D2, seen + second))), ['PREVIOUS_DAY']),
            'quote before listing': (dict(closing_quotes=(*snap.closing_quotes, quote(D2, seen - second))), []),
            'quote on sealed day': (dict(closing_quotes=(*snap.closing_quotes, quote(D1, yesterday))), []),
            'lot from sealed day': (dict(positions=(*snap.positions, lot(D1))), []),
            'lot today without order': (dict(positions=(*snap.positions, lot(D2))), ['PREVIOUS_DAY']),
            'order before listing and after': (dict(orders=(*snap.orders, order_at(seen - second), order_at(seen + second))), []),
        }
        for name, (change, expected) in cases.items():
            with self.subTest(name):
                account_rows = rollover_runtime.compute_rollover_witnesses(replace(snap, **change))
                envelope = [w.kind.value for w in account_rows if w.account_ref is None]
                print('STATE matrix', name, '->', envelope, 'account', [w.kind.value for w in account_rows if w.account_ref], flush=True)
                self.assertEqual(envelope, expected)


if __name__ == '__main__':
    unittest.main()
