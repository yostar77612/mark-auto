from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import test_review_pr1_transient as transient
from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import OrderStatus, Side


class LateReportTests(ReviewSimHarness):
    def test_numbered_forced_exit_resumes_after_healthy_confirmation_without_owner(self):
        self.open_and_fill(intraday=True)
        self.case.native.place_mode = 'PendingSubmit'
        self.at(13, 35)
        self.pump()
        counts = self.placed(), self.cancels()
        self.at(13, 35, 11, tolerate_error=True)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.UNKNOWN)
        self.assertEqual((self.placed(), self.cancels()), counts)
        self.case.native.trades[-1].status.status = 'Submitted'
        self.case.native.place_mode = 'Submitted'
        self.at(13, 35, 12)
        self.pump()
        self.assertEqual(self.exit_orders()[0].status, OrderStatus.ACCEPTED)
        self.assertEqual((self.placed(), self.cancels()), counts)
        for second in (31, 32):
            self.at(13, 35, second)
            self.pump()
        self.assertEqual([order.status for order in self.exit_orders()], [OrderStatus.CANCELED, OrderStatus.ACCEPTED])
        self.assertEqual((self.placed(), self.cancels()), (counts[0] + 1, counts[1] + 1))

    def test_third_late_exit_rejection_blocks_same_pump_entry(self):
        self.setup_sim(stock=True)
        self.open_and_fill(stock=False)
        self.deploy(stock=True, name='other')
        for minute, second in ((5, 0), (5, 30), (6, 0)):
            self.at(9, minute, second)
            self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
            self.pump()
            self.case.native.trades[-1].status.status = 'Failed'
        self.at(9, 6, 1)
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.REJECTED] * 3)
        before = self.placed()
        self.pump((self.bar(stock=True),))
        self.assertEqual(self.placed(), before)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)

    def test_pending_manual_unknown_resolves_on_broker_report(self):
        for diagnostic in (False, True):
            with self.subTest(diagnostic=diagnostic):
                self.setup_sim(confirm_test=not diagnostic)
                self.at(9, 5)
                form = self.case.prepare_test() if diagnostic else self.case.normal('pending')[0]
                action = UiAction.TEST_SIM_ORDER if diagnostic else UiAction.SUBMIT_MANUAL
                self.case.native.place_mode = 'PendingSubmit'
                self.assertTrue(self.case.service.execute(self.case.command(action, manual_order=form)).accepted)
                trade = self.case.native.trades[-1]
                trade.status.status = 'Inactive'
                self.at(9, 5, 1, tolerate_error=True)
                view = self.case.service.snapshot(self.case.scope)
                self.assertEqual(view.pending.status, 'UNKNOWN')
                self.assertEqual(view.pending.reason, 'outcome_unknown')
                self.assertIn('outcome_unknown', self.engine.state.issues)
                if diagnostic:
                    self.assertEqual(view.test_status, 'UNKNOWN')
                cancels = self.cancels()
                trade.status.status = 'Submitted'
                self.at(9, 5, 2, tolerate_error=True)
                self.assertEqual(self.cancels(), cancels)
                if diagnostic:
                    trade.status.status = 'Cancelled'
                    self.at(9, 5, 3, tolerate_error=True)
                self.assertIsNone(self.case.service.snapshot(self.case.scope).pending)

    def test_pending_automatic_unknown_resolves_on_broker_report(self):
        for daily, expired in ((True, False), (False, False), (False, True)):
            with self.subTest(daily=daily, expired=expired):
                self.setup_sim()
                if daily:
                    transient.TransientExitTests.daily_exit(self, Side.BUY)
                    self.at(9, 5)
                else:
                    self.deploy()
                    automatic.resume_automatic(self.engine)
                    self.at(9, 1)
                self.case.native.place_mode = 'PendingSubmit'
                self.pump(() if daily else (self.bar(),))
                trade = self.case.native.trades[-1]
                trade.status.status = 'PendingSubmit' if expired else 'Inactive'
                self.clock.value += timedelta(seconds=11 if expired else 1)
                self.refresh(tolerate_error=True)
                self.pump()
                auto = self.engine.state.automatic
                if daily:
                    self.assertEqual(auto.daily.intents[-1].phase, 'UNKNOWN')
                else:
                    row = auto.evaluations[-1]
                    self.assertEqual((row.phase, row.order_result), ('COMPLETED', OrderStatus.UNKNOWN))
                self.assertIn('order_result_unknown', auto.reasons)
                trade.status.status = 'Submitted'
                self.clock.value += timedelta(seconds=1)
                self.refresh(tolerate_error=True)
                self.pump()
                auto = self.engine.state.automatic
                self.assertIn('order_result_unknown', auto.reasons)
                if daily:
                    self.assertEqual(auto.daily.intents[-1].phase, 'DISPATCHED')
                else:
                    self.assertEqual(auto.evaluations[-1].order_result, OrderStatus.ACCEPTED)

    def test_disconnect_during_pending_submit_pauses(self):
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.case.native.place_mode = 'PendingSubmit'
        self.pump((self.bar(),))
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.owner.query_ready = False
        self.pump()
        self.assertTrue(self.engine.state.automatic.auto_paused)

    def test_accepted_exit_recovered_after_commit_failure(self):
        self.open_and_fill()
        self.at(9, 5)
        self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
        with patch.object(self.engine, 'simulation') as simulation:
            simulation.persist_remote.side_effect = OSError
            self.pump()
            simulation.persist_remote.assert_called_once()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.UNKNOWN)
        self.refresh(tolerate_error=True)
        order = self.exit_orders()[-1]
        self.assertEqual(order.status, OrderStatus.ACCEPTED)
        self.assertEqual(order.broker_ref, self.case.native.trades[-1].order.id)
