from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from tempfile import mkdtemp

import test_review_pr1_transient as transient
from test_review_pr1_s1 import ReviewSimHarness, cursor

from quantlab.trading.application import automatic
from quantlab.trading.domain.models import OrderStatus, Side


class SubmissionRecoveryTests(ReviewSimHarness):
    def open_two(self, side, forced=False):
        self.root = Path(mkdtemp(dir=self._dir.name))
        self.setup_sim(futures_capital=D(95000), use_ledger=True)
        self.open_and_fill(contracts=2, side=side, intraday=forced)

    def begin_exit(self, side, mode, forced=False):
        self.open_two(side, forced)
        self.start = self.clock.now().replace(hour=13 if forced else 9, minute=35 if forced else 5, second=0)
        self.direction = -1 if side is Side.BUY else 1
        self.case.native.place_mode = mode
        self.worsen = mode == 'TIMEOUT'
        self.step(0)
        self.assertEqual(len(self.exit_orders()), 1)
        self.case.native.place_mode = 'Submitted'
        return self.case.native.trades[-1]

    def step(self, seconds):
        bid = D(25000) + self.direction * (35 + (seconds // 20 if self.worsen else 0))
        self.step_time(self.start + timedelta(seconds=seconds), bid=bid, ask=bid + 1, last=bid, tolerate_error=True)
        self.pump()

    def assert_applied(self, quantity):
        order = self.exit_orders()[0]
        account = order.plan.account_ref
        self.assertEqual(cursor(self.engine, account), self.case.adapter.account_sequences[account])
        self.assertEqual(order.filled, quantity)
        self.assertEqual(order.status, OrderStatus.FILLED if quantity == 2 else OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(sum(lot.quantity for lot in self.engine.state.positions), 2 - quantity)

    def test_pending_fills(self):
        for side in (Side.BUY, Side.SELL):
            for at, quantity in ((15, 1), (5, 2), (15, 2)):
                with self.subTest(side=side, at=at, quantity=quantity):
                    trade = self.begin_exit(side, 'PendingSubmit')
                    sent = self.placed()
                    self.step(1)
                    self.assertFalse(any(e.local_order_id == self.exit_orders()[0].order_id for e in self.case.adapter.event_log))
                    if at > 10:
                        self.step(11)
                        self.assertEqual(self.exit_orders()[0].status, OrderStatus.UNKNOWN)
                    self.case.native.fill(trade, quantity, D(25000 + self.direction * 35))
                    trade.status.status = 'PendingSubmit'
                    self.step(at)
                    self.assert_applied(quantity)
                    self.assertFalse(any(e.status is OrderStatus.SUBMITTING for e in self.case.adapter.event_log))
                    trade.status.status = 'PartFilled' if quantity == 1 else 'Filled'
                    self.step(30)
                    self.step(60)
                    if quantity == 1:
                        self.case.native.fill(trade, 2, D(25000 + self.direction * 35))
                    self.step(70)
                    self.assert_applied(2)
                    self.assertEqual(self.placed(), sent)
                    automatic.reconcile_automatic(self.engine)
                    self.restart_engine(reconcile=False)
                    self.step(200)
                    self.assert_applied(2)

    def test_old_pending_event_does_not_block_next_fill(self):
        trade = self.begin_exit(Side.BUY, 'PendingSubmit')
        self.step(11)
        adapter = self.case.adapter
        self.case.native.fill(trade, 1, D(24965))
        adapter.observe_manual('future-alias', cursor(self.engine, 'future-alias'))
        adapter.event_log[-1] = replace(adapter.event_log[-1], status=OrderStatus.SUBMITTING)
        self.case.native.fill(trade, 2, D(24965))
        self.step(15)
        self.assert_applied(2)

    def test_timeout_bound_by_tag_waits_for_owner(self):
        for side in (Side.BUY, Side.SELL):
            for forced in (False, True):
                with self.subTest(side=side, forced=forced):
                    trade = self.begin_exit(side, 'TIMEOUT', forced)
                    self.assertEqual(self.exit_orders()[0].broker_ref, '')
                    sent, cancels = self.placed(), self.cancels()
                    for seconds in (5, 11, 31, 32, 65, 66, 120, 121, 301, 302, 600):
                        self.step(seconds)
                    self.assertEqual(self.exit_orders()[0].broker_ref, trade.order.id)
                    self.assertIn('outcome_unknown', self.engine.state.issues)
                    self.assertEqual(self.placed(), sent)
                    self.assertEqual(self.cancels(), cancels)

    def test_owner_reconciliation_allows_retry(self):
        for side in (Side.BUY, Side.SELL):
            for forced in (False, True):
                with self.subTest(side=side, forced=forced):
                    trade = self.begin_exit(side, 'TIMEOUT', forced)
                    sent, cancels = self.placed(), self.cancels()
                    self.step(5)
                    self.case.native.fill(trade, 1, D(25000 + self.direction * 35))
                    self.step(11)
                    self.assert_applied(1)
                    self.restart_engine(reconcile=False)
                    self.step(31)
                    self.assertEqual(self.cancels(), cancels)
                    automatic.reconcile_automatic(self.engine)
                    self.assertNotIn('outcome_unknown', self.engine.state.issues)
                    self.step(65)
                    self.step(66)
                    self.assertEqual(self.cancels(), cancels + 1)
                    self.assertEqual(self.placed(), sent + 1)
                    self.assertEqual(self.exit_orders()[-1].plan.quantity, 1)

    def test_daily_and_late_entry_timeouts(self):
        for side in (Side.BUY, Side.SELL):
            for daily in (True, False):
                with self.subTest(side=side, daily=daily):
                    self.setup_sim()
                    if daily:
                        transient.TransientExitTests.daily_exit(self, side)
                        self.at(9, 5)
                    else:
                        self.deploy(intraday=True, side=side)
                        automatic.resume_automatic(self.engine)
                        self.at(9, 1)
                    self.case.native.place_mode = 'TIMEOUT'
                    self.pump(() if daily else (self.bar(),))
                    order = self.engine.state.orders[-1]
                    self.assertEqual(order.plan.reduce_only, daily)
                    self.assertEqual(order.status, OrderStatus.UNKNOWN)
                    sent, cancels = self.placed(), self.cancels()
                    trade = self.case.native.trades[-1]
                    self.case.native.place_mode = 'Submitted'
                    self.at(9, 6, tolerate_error=True)
                    self.assertEqual(self.engine.state.orders[-1].broker_ref, trade.order.id)
                    bid = D(24950 if side is Side.BUY else 25050)
                    self.set_quote(self.case.spec.instrument_id, bid, bid + 1)
                    self.pump()
                    if daily:
                        trade.status.status = 'Cancelled'
                    self.at(13, 35, tolerate_error=True)
                    self.pump()
                    self.assertEqual(self.cancels(), cancels)
                    self.assertEqual(self.placed(), sent)

    def test_known_stop_still_reprices_beside_unrelated_timeout(self):
        self.setup_sim(stock=True)
        self.open_and_fill(stock=False)
        self.deploy(stock=True, name='other')
        self.at(9, 2)
        self.case.native.place_mode = 'TIMEOUT'
        self.pump((self.bar(stock=True),))
        self.assertIn('outcome_unknown', self.engine.state.issues)
        self.case.native.place_mode = 'Submitted'
        cancels = self.cancels()
        for second in (0, 31, 32):
            self.at(9, 5, second, tolerate_error=True)
            bid = D(24965 if second == 0 else 24950)
            self.set_quote(self.case.spec.instrument_id, bid, bid + 1, bid)
            self.pump()
        self.assertEqual(self.cancels(), cancels + 1)
        self.assertEqual(len(self.exit_orders()), 2)

    def test_fill_in_pending_submit_receipt(self):
        for side in (Side.BUY, Side.SELL):
            for quantity in (1, 2):
                with self.subTest(side=side, quantity=quantity):
                    self.open_two(side)
                    native = self.case.native
                    place = native.place_order
                    bid = D(24965 if side is Side.BUY else 25035)

                    def fill_immediately(*args, **kwargs):
                        trade = place(*args, **kwargs)
                        native.fill(trade, quantity, bid)
                        trade.status.status = 'PendingSubmit'
                        return trade

                    native.place_order = fill_immediately
                    self.at(9, 5)
                    self.set_quote(self.case.spec.instrument_id, bid, bid + 1, bid)
                    self.pump()
                    self.assertEqual(self.case.adapter.event_log[-1].status, OrderStatus.FILLED if quantity == 2 else OrderStatus.PARTIALLY_FILLED)
                    self.refresh()
                    self.assert_applied(quantity)

    def test_unknown_receipt_with_number_stays_blocked(self):
        trade = self.begin_exit(Side.BUY, 'Inactive', forced=True)
        self.assertEqual(self.exit_orders()[0].status, OrderStatus.UNKNOWN)
        cancels = self.cancels()
        trade.status.status = 'Submitted'
        self.step(5)
        self.step(31)
        self.assertEqual(self.cancels(), cancels)
