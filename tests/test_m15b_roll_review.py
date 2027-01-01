"""Counterexamples from the independent review of the M15-B rollover integration (fake SDK, synthetic data)."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
import test_m15b_roll_b1 as b1
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_book import manual_day_ready
from quantlab.trading.application.manual_contracts import ManualOrderForm
from quantlab.trading.domain.models import OrderPlan, Side
from quantlab.trading.runtime import rollover_runtime
from test_m12_preparation import failed
from test_m15b_roll_b1 import D0, D1, D2, RolloverRehearsal
from test_m15b_roll_b3_and_rulings import _add_month_to_resources

D = Decimal


class Base(unittest.TestCase):
    def state_line(self, app, label):
        engine = app.engine
        print(
            'STATE',
            label,
            'orders_sent=',
            app.broker.requests,
            'broker=',
            app.broker.broker_positions(),
            'ledger=',
            app.ledger_positions(),
            'logins=',
            app.broker.login_count(),
            'paused=',
            engine.state.automatic.auto_paused,
            'stopped=',
            engine.state.stopped,
            'pending=',
            getattr(engine, 'rollover_pending', None),
            'witnesses=',
            [(w.kind.value, w.account_ref is None, w.added_instrument_ids) for w in getattr(engine, 'rollover_witnesses', ())],
            'day_ready=',
            [manual_day_ready(engine, b) for b in engine.state.manual_books],
            flush=True,
        )

    def assert_ready_rolled(self, app, label):
        view = app.prepare()
        item = app.baseline_item(view)
        self.state_line(app, label + f' baseline={item.state}/{item.code} ready={view.ready} failed={failed(view)}')
        self.assertTrue(view.ready, (label, failed(view)))
        return view

    def running_d2(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D1)
        app.broker.months = ('202702', '202703', '202704')
        app.setup_day0()
        app.seal_day(D1, fut_price=D('29000'))
        app.advance_and_renew(rehearsal.taipei(D2, 9, 5), wait_rollover=True)
        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertTrue(app.confirm(view).accepted)
        return app

    def join_april_at(self, app, moment):
        app.resource_transform = _add_month_to_resources(app, offset=2)
        app.advance_and_renew(moment, wait_rollover=True)

    def open_position(self, app, instrument_id, code, moment):
        app.clock.value = moment
        app.broker.prices[code] = D('29000')
        app.emit_all_quotes()
        app.cycle()
        record = next(row for row in app.engine.state.strategies if row.parameters is not None)
        spec = app.engine.catalog.resolve(instrument_id)
        plan = OrderPlan(
            'review-open',
            app.fut_alias,
            rehearsal.Environment.BROKER_SIMULATION if hasattr(rehearsal, 'Environment') else b1.SIM,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            Side.BUY,
            1,
            spec.unit,
            D('29000'),
            D('28900'),
            False,
            app.clock.now(),
            app.clock.now() + timedelta(minutes=5),
            app.engine.state.version,
        )
        app.engine.submit(plan, record.policy, key='review-open-key')
        app.broker.fill(app.broker.trades[-1], 1, D('29000'), occurred_at=app.clock.now())
        app.clock.value += timedelta(seconds=2)
        app.emit_all_quotes()
        app.cycle()


def manual_leg(case, app, instrument_id, code, side, exit_lot_id=''):
    app.broker.prices[code] = D('29000')
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.cycle()
    scope = app.state().manual.scope
    price = D('29000') if side is Side.BUY else D('28999')
    stop = D('28900')
    form = ManualOrderForm(scope, 'rv-' + side.value + instrument_id[-6:], instrument_id, side, 1, price, stop, exit_lot_id=exit_lot_id)
    from quantlab.trading.application import manual_trading as service_module

    orig_context = service_module.manual_risk_context

    def traced(engine, request, plan):
        try:
            return orig_context(engine, request, plan)
        except Exception as error:
            print(
                'STATE manual context',
                getattr(error, 'code', ''),
                getattr(error, 'detail', ''),
                'stopped',
                engine.state.stopped,
                'reconciled',
                engine.state.reconciled,
                [(b.halted, b.reasons, b.capital) for b in engine.state.manual_books],
                engine.state.automatic.reasons,
                engine.state.issues,
                flush=True,
            )
            raise

    service_module.manual_risk_context = traced
    case.addCleanup(setattr, service_module, 'manual_risk_context', orig_context)
    print(
        'STATE pre-preview stopped',
        app.engine.state.stopped,
        app.engine.state.automatic.reasons,
        app.engine.state.issues,
        [(b.halted, b.reasons, b.capital) for b in app.engine.state.manual_books],
        flush=True,
    )
    answer = app.request(rehearsal.Operation.COMMAND, app.command(UiAction.PREVIEW_MANUAL, manual_order=form))
    print('STATE preview', answer.receipt.accepted, answer.receipt.code, getattr(answer.state.manual.preview, 'reason', None), flush=True)
    case.assertTrue(answer.receipt.accepted, answer.receipt)
    preview = answer.state.manual.preview
    case.assertTrue(preview.allowed, preview)
    before = app.broker.requests
    receipt = app.do(UiAction.SUBMIT_MANUAL, manual_order=replace(form, confirmed=True, preview_id=preview.preview_id))
    case.assertTrue(receipt.accepted, receipt)
    case.assertEqual(app.broker.requests, before + 1)
    app.broker.fill(app.broker.trades[-1], 1, price, occurred_at=app.clock.now())
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.cycle()


def manual_round_trip(case, app, instrument_id, code):
    app.resume_manual_all()
    manual_leg(case, app, instrument_id, code, Side.BUY)
    lot = next(row for row in app.engine.state.positions if row.quantity and row.instrument_id == instrument_id)
    manual_leg(case, app, instrument_id, code, Side.SELL, exit_lot_id=lot.lot_id)
    case.assertEqual(app.broker.broker_positions(), {})
    case.assertEqual(app.ledger_positions(), {})


def relogin_and_check(case, app, label):
    """Owner flow after a new login: look at the rolled baseline, release books, test order, look again."""
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.cycle()
    view = app.prepare()
    item = app.baseline_item(view)
    case.state_line(app, label + f' first-look baseline={item.state}/{item.code} failed={failed(view)}')
    case.assertEqual(item.state, 'PASS', (label, failed(view)))
    app.resume_manual_all()
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.diagnostic()
    app.clock.value += timedelta(seconds=3)
    app.emit_all_quotes()
    app.cycle()
    return case.assert_ready_rolled(app, label)


class PendingWindowStopTests(Base):
    def test_r_b1_stop_fires_while_rollover_pending(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.open_feb_position(rehearsal.taipei(D0, 11, 0), price=D('29000'), stop_price=D('28900'))
        app.seal_day(D0, fut_price=D('29050'))
        entered, release = Event(), Event()
        orig = rollover_runtime.roll.rollover_additions

        def gated(*a, **k):
            entered.set()
            release.wait(30.0)
            return orig(*a, **k)

        mark = app.broker.requests
        with patch.object(rollover_runtime.roll, 'rollover_additions', side_effect=gated):
            try:
                app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=False)
                self.assertTrue(entered.wait(5.0))
                self.assertTrue(app.engine.rollover_pending)
                app.broker.prices['TMFB7'] = D('28850')
                for _ in range(3):
                    app.clock.value += timedelta(seconds=3)
                    app.emit_all_quotes()
                    app.cycle()
                self.state_line(app, 'pending-after-stop-trigger')
                self.assertTrue(app.engine.rollover_pending)
                self.assertEqual(app.broker.requests - mark, 1, 'stop must be sent exactly once while pending')
                order = app.engine.state.orders[-1]
                self.assertEqual((order.plan.instrument_id, order.plan.side, order.plan.reduce_only), ('TMF:202702', Side.SELL, True))
                self.assertEqual(app.broker.broker_positions(), {})
                self.assertEqual(app.ledger_positions(), {})
            finally:
                release.set()
        for _ in range(4):
            app.wait_rollover()
            app.clock.value += timedelta(seconds=3)
            app.emit_all_quotes()
            app.cycle()
        app.wait_rollover()
        self.state_line(app, 'published')
        self.assertFalse(app.engine.rollover_pending, 'pending must not stick after the stop changed the history')
        self.assertEqual(app.broker.requests - mark, 1)

    def test_r_b3_stop_fires_while_same_day_pending(self):
        app = self.running_d2()
        self.open_position(app, 'TMF:202703', 'TMFC7', rehearsal.taipei(D2, 9, 30))
        entered, release = Event(), Event()
        orig = rollover_runtime.same_day_additions

        def gated(*a, **k):
            entered.set()
            release.wait(30.0)
            return orig(*a, **k)

        mark = app.broker.requests
        app.resource_transform = _add_month_to_resources(app, offset=2)
        with patch.object(rollover_runtime, 'same_day_additions', side_effect=gated):
            try:
                app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=False)
                self.assertTrue(entered.wait(5.0))
                app.broker.prices['TMFC7'] = D('28850')
                for _ in range(3):
                    app.clock.value += timedelta(seconds=3)
                    app.emit_all_quotes()
                    app.cycle()
                self.state_line(app, 'b3-pending-after-stop')
                self.assertEqual(app.broker.requests - mark, 1, 'stop must be sent exactly once while pending')
                self.assertEqual(app.broker.broker_positions(), {})
                self.assertEqual(app.ledger_positions(), {})
            finally:
                release.set()
        app.wait_rollover()


class MorningLoginThenJoinTests(Base):
    """B3 on an ordinary day where the program was (re)started this morning, before the new month appeared."""

    def _morning_login_then_join(self, trade):
        app = self.running_d2()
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
        view = self.assert_ready_rolled(app, 'morning-before-join')
        self.assertTrue(app.confirm(view).accepted)
        self.join_april_at(app, rehearsal.taipei(D2, 10, 0))
        view = self.assert_ready_rolled(app, 'april-joined')
        self.assertTrue(app.confirm(view).accepted)
        if trade:
            manual_round_trip(self, app, 'TMF:202704', 'TMFD7')
        self.state_line(app, 'before-second-restart trade=%s' % trade)
        app.restart(rehearsal.taipei(D2, 10, 30), wait_rollover=True, run_diagnostic=False)
        relogin_and_check(self, app, 'after-second-restart trade=%s' % trade)

    def test_r_b3_morning_login_join_restart_control(self):
        self._morning_login_then_join(False)

    def test_r_b3_morning_login_join_trade_restart(self):
        self._morning_login_then_join(True)


class StalePublishTests(Base):
    def test_r_result_computed_from_old_catalogue_is_never_published(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        first_in, first_go, second_in, second_go = Event(), Event(), Event(), Event()
        calls = []
        orig = rollover_runtime.compute_rollover_witnesses

        def controlled(snap):
            index = len(calls)
            calls.append(snap)
            if index == 0:
                first_in.set()
                first_go.wait(30.0)
            else:
                second_in.set()
                second_go.wait(30.0)
            return orig(snap)

        with patch.object(rollover_runtime, 'compute_rollover_witnesses', side_effect=controlled):
            try:
                app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=False)
                self.assertTrue(first_in.wait(5.0))
                app.resource_transform = _add_month_to_resources(app, offset=2)
                app.advance_and_renew(rehearsal.taipei(D1, 9, 11), wait_rollover=False)
                self.assertIn('TMF:202704', {s.instrument_id for s in app.engine.catalog.instruments})
                first_go.set()
                self.assertTrue(second_in.wait(10.0))
                with app.engine.lock:
                    self.assertEqual(app.engine.rollover_witnesses, (), 'result of the old catalogue was published')
                    self.assertTrue(app.engine.rollover_pending, 'old result cleared the pending flag')
            finally:
                first_go.set()
                second_go.set()
            app.wait_rollover()


class SecondJoinWithoutRestartTests(Base):
    def test_r_b3_second_join_control_without_trade(self):
        self._second_join(False)

    def test_r_b3_morning_login_join_trade_second_join_same_process(self):
        self._second_join(True)

    def _second_join(self, trade):
        with patch.dict(b1.EXP, {'202705': date(2027, 5, 19)}), patch.dict(b1.CODES, {('TMF', '202705'): 'TMFE7', ('MXF', '202705'): 'MXFE7'}):
            app = self.running_d2()
            app.restart(rehearsal.taipei(D2, 9, 10), wait_rollover=True, run_diagnostic=False)
            relogin_and_check(self, app, 'morning')
            view = app.prepare()
            self.assertTrue(app.confirm(view).accepted)
            self.join_april_at(app, rehearsal.taipei(D2, 10, 0))
            view = self.assert_ready_rolled(app, 'april')
            self.assertTrue(app.confirm(view).accepted)
            if trade:
                manual_round_trip(self, app, 'TMF:202704', 'TMFD7')
            app.broker.months = ('202702', '202703', '202704', '202705')
            first = _add_month_to_resources(app, offset=2)
            second = _add_month_to_resources(app, offset=3)
            app.resource_transform = lambda ref, res: second(ref, first(ref, res))
            app.advance_and_renew(rehearsal.taipei(D2, 11, 0), wait_rollover=True)
            self.assertIn('TMF:202705', {s.instrument_id for s in app.engine.catalog.instruments})
            view = app.prepare()
            item = app.baseline_item(view)
            self.state_line(app, f'may-after-trade logins={app.broker.login_count()} baseline={item.state}/{item.code} failed={failed(view)}')
            self.assertEqual(item.state, 'PASS', failed(view))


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
