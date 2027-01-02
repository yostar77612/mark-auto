from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import test_review_pr1_owner_and_forced_reject as owner
from test_review_pr1_s1 import ReviewSimHarness, cursor

from quantlab.trading.application import automatic
from quantlab.trading.application.execution import is_uncertain_order
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.runtime.notice_exits import ExitWatch


class ThirdReadTests(ReviewSimHarness):
    def start_entry(self):
        self.deploy(intraday=True)
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.pump((self.bar(),))
        return self.engine.state.orders[-1]

    def test_expired_submit_allows_later_reports(self):
        for report, expected in (('Submitted', OrderStatus.ACCEPTED), ('Filled', OrderStatus.FILLED), ('Cancelled', OrderStatus.CANCELED)):
            with self.subTest(report=report):
                self.setup_sim()
                self.case.native.place_mode = 'PendingSubmit'
                entry = self.start_entry()
                self.assertEqual(entry.status, OrderStatus.SUBMITTING)
                sent = self.placed()
                self.clock.value += timedelta(seconds=10)
                self.pump()
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
                self.refresh(tolerate_error=True)
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
                before = cursor(self.engine, entry.plan.account_ref)
                trade = self.case.native.trades[-1]
                if report == 'Filled':
                    self.case.native.fill(trade, 1, D(25000))
                else:
                    trade.status.status = report
                self.refresh()
                self.assertGreater(cursor(self.engine, entry.plan.account_ref), before)
                self.assertEqual(self.engine.state.orders[-1].status, expected)
                self.pump()
                self.assertEqual(self.placed(), sent)

    def test_program_cancel_of_late_entry_waits_for_refresh(self):
        self.start_entry()
        before = self.cancels()
        self.at(13, 35)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.CANCEL_PENDING)
        self.pump()
        self.assertEqual(self.engine.state.automatic.reasons, ())
        self.assertEqual(self.cancels(), before + 1)
        self.refresh()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.CANCELED)

    def test_program_cancel_of_owner_exit_waits_for_refresh(self):
        _, lot = self.open_and_fill(intraday=True)
        self.at(9, 5)
        receipt = owner.OwnerExitAndForcedLateRejectTests._submit_owner_exit(self, lot, request_id='owner-working', mode='Submitted')
        self.assertTrue(receipt.accepted, receipt)
        before = self.cancels()
        self.at(13, 35)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.CANCEL_PENDING)
        self.pump()
        self.assertEqual(self.engine.state.automatic.reasons, ('intraday_force_exit', 'owner_closed_position'))
        self.assertEqual(self.cancels(), before + 1)

    def test_entry_cancel_timeout_keeps_reason_after_restart(self):
        self.setup_sim(use_ledger=True)
        self.start_entry()
        self.case.native.cancel_mode = 'TIMEOUT'
        before = self.cancels()
        self.at(13, 35)
        self.pump()
        self.assertIn('entry_cancel_unknown', self.engine.state.automatic.reasons)
        self.pump()
        self.restart_engine(reconcile=False)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertIn('entry_cancel_unknown', self.engine.state.automatic.reasons)
        self.assertNotIn('order_result_unknown', self.engine.state.automatic.reasons)
        self.assertEqual(self.cancels(), before + 1)

    def test_healthy_account_cancel_during_partial_refresh_failure(self):
        self.setup_sim(stock=True)
        self.open_and_fill()
        native = self.case.native
        self.step_time(self.clock.now() + timedelta(minutes=4), bid=D(24970), ask=D(24971))
        self.pump()
        self.assertEqual(len(self.exit_orders()), 1)
        positions = native.list_positions

        def external_stock(account=None, **kwargs):
            if account is native.stock_account:
                return [
                    SimpleNamespace(
                        code='0050',
                        direction='Buy',
                        quantity=1000,
                        price=20,
                        yd_quantity=1000,
                        cond='Cash',
                        collateral=0,
                        margin_purchase_amount=0,
                        short_sale_margin=0,
                    )
                ]
            return positions(account=account, **kwargs)

        native.list_positions = external_stock
        self.step_time(self.clock.now() + timedelta(seconds=30), bid=D(24940), ask=D(24941), tolerate_error=True)
        self.assertFalse(self.engine.manual_observations)
        self.assertIn('future-alias', self.engine.manual_protective_observations)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.CANCEL_PENDING)
        self.pump()
        self.assertFalse(self.engine.state.reconciled)
        self.assertEqual(len(self.exit_orders()), 1)
        order = self.exit_orders()[-1]
        self.assertFalse(is_uncertain_order(self.engine, order, self.clock.now()))
        self.clock.value += timedelta(seconds=31)
        self.assertTrue(is_uncertain_order(self.engine, order, self.clock.now()))

    def test_extra_cancels_delay_unsent_notice_after_rejection(self):
        _, lot = self.open_and_fill()
        watch = ExitWatch(self.bundle.kline_store, self.bundle.research_strategies.settlement_days)
        start = self.clock.now()
        self.step_time(start, bid=D(24970), ask=D(24971))
        self.pump()
        before = self.cancels()
        for attempt in range(1, 11):
            self.case.native.cancel_mode = 'Submitted' if attempt < 10 else 'Cancelled'
            self.step_time(start + timedelta(seconds=30 * attempt), bid=D(24950), ask=D(24951))
            self.pump()
        self.assertEqual(self.cancels(), before + 10)
        self.case.native.place_mode = 'Failed'
        self.step_time(start + timedelta(seconds=301))
        self.pump()
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.CANCELED, OrderStatus.REJECTED])
        self.step_time(start + timedelta(seconds=331))
        self.pump()
        self.assertEqual(len(self.exit_orders()), 2)
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), '')
        self.step_time(start + timedelta(seconds=601))
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), 'EXIT_UNSENT')
