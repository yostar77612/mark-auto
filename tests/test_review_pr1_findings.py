"""Regression cases from the PR 1 review."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import test_review_pr1_owner_and_forced_reject as owner
from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic, daily_state
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.runtime.notice_exits import ExitWatch


class ReviewFindings(ReviewSimHarness):
    def test_same_instrument_wait_defers_stop_and_force(self):
        for hour, minute in ((9, 5), (13, 35)):
            with self.subTest(hour=hour):
                self.setup_sim()
                _, lot = self.open_and_fill(intraday=True)
                self.at(hour, minute)
                state = self.engine.state
                diagnostic = state.orders[0]
                plan = replace(diagnostic.plan, decision_at=self.clock.now(), deadline=self.clock.now() + timedelta(seconds=5))
                pending = replace(diagnostic, order_id='pending', key='pending', broker_ref='sdk-pending', plan=plan, status=OrderStatus.SUBMITTING)
                self.assertTrue(pending.broker_ref)
                self.assertEqual(pending.plan.instrument_id, lot.instrument_id)
                self.engine._persist('fixture_pending_test', replace(state, orders=(*state.orders, pending)))
                self.set_quote(lot.instrument_id, D('24974'), D('24975'), D('24974'))
                self.pump()
                self.assertFalse(self.exit_orders())
                self.assertFalse(self.engine.state.automatic.forced_attempts)
                self.assertNotIn('reconciliation_required', self.engine.state.automatic.reasons)
                if hour == 9:
                    self.assertFalse(self.engine.state.stopped)
                    self.assertFalse(self.engine.state.automatic.auto_paused)

    def test_mid_pump_wait_retains_minute_bar(self):
        for daily in (False, True):
            with self.subTest(daily=daily):
                self.setup_sim(stock=True)
                record = self.deploy(interval='1d' if daily else '1m', name='futures')
                self.deploy(stock=True, name='stock')
                automatic.resume_automatic(self.engine)
                if daily:
                    state = self.engine.state
                    spec = self.case.spec
                    calendar = calendar_for_instrument(self.engine.calendar, spec)
                    close = next(s.closes_at for s in reversed(calendar.sessions) if s.kind == 'DAY' and s.trade_date < state.trading_day)
                    cursor = EvaluationCursor(record.strategy_id, record.version, spec.instrument_id, '1d', close)
                    intent = daily_state.create_intent(cursor, 'future-alias', 'ENTRY', spec.instrument_id, '', record.evidence_hash, calendar, close)
                    run = daily_state.append_batch(state.automatic.daily, (intent,))
                    auto = replace(state.automatic, daily=replace(run, waiting_session=False))
                    self.engine._persist('fixture_daily_open', replace(state, automatic=auto))
                self.at(9, 1)
                self.case.native.place_mode = 'PendingSubmit'
                before = self.placed()
                self.pump((self.bar(), self.bar(stock=True)))
                self.assertEqual(self.placed(), before + 1)
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
                if daily:
                    self.assertEqual(self.engine.state.orders[-1].key, intent.key)
                self.case.native.trades[-1].status.status = 'Submitted'
                self.case.native.place_mode = 'Submitted'
                self.at(9, 1, 2)
                self.pump()
                self.assertEqual(self.placed(), before + 2)
                self.pump()
                self.assertEqual(self.placed(), before + 2)

    def test_working_owner_exit_is_not_unsent_at_stop(self):
        _, lot = self.open_and_fill()
        self.at(9, 5)
        receipt = owner.OwnerExitAndForcedLateRejectTests._submit_owner_exit(self, lot, request_id='owner-stop', mode='Submitted')
        self.assertTrue(receipt.accepted, receipt)
        self.step_time(self.clock.now() + timedelta(seconds=1), bid=D('24965'), ask=D('24966'), last=D('24965'))
        self.pump()
        self.assertEqual(self.exit_orders()[0].status, OrderStatus.ACCEPTED)
        watch = ExitWatch(self.bundle.kline_store, frozenset)
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), '')

    def _start_pending_entry(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.case.native.place_mode = 'PendingSubmit'
        self.pump((self.bar(),))
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)

    def test_unconfirmed_entry_unknown_is_not_a_failed_cancel(self):
        self._start_pending_entry()
        self.at(9, 1, 10, tolerate_error=True)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)
        self.assertNotIn('entry_cancel_unknown', self.engine.state.automatic.reasons)

    def test_restarted_pending_entry_is_not_a_failed_cancel(self):
        self._start_pending_entry()
        self.clock.value += timedelta(seconds=2)
        self.restart_engine(reconcile=False)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)
        self.assertNotIn('entry_cancel_unknown', self.engine.state.automatic.reasons)

    def test_halted_owner_exit_shows_submitting(self):
        from PySide6.QtWidgets import QApplication
        from test_m2_manual_ui import ManualFacade

        from desktop_app.features.trading import TradingWindow
        from desktop_app.strings.catalog import ui_text

        _, lot = self.open_and_fill()
        self.at(9, 5)
        receipt = owner.OwnerExitAndForcedLateRejectTests._submit_owner_exit(self, lot, request_id='owner-wait', mode='PendingSubmit')
        self.assertTrue(receipt.accepted, receipt)
        self.refresh()
        manual = self.case.service.snapshot(self.case.scope)
        self.assertTrue(manual.halted)
        self.assertEqual(manual.pending.status, 'SUBMITTING')
        app = QApplication.instance() or QApplication([])
        facade = ManualFacade()
        window = TradingWindow(facade, replace(facade.state, manual=manual))
        window.poll.stop()
        window.setProperty('allow_close_for_tests', True)
        self.addCleanup(app.processEvents)
        self.addCleanup(window.close)
        self.assertIn(ui_text('m2m.submitting'), window.manual_controls.form.status.text())
