"""PR 1 review acceptance tests for S3 (rate-limit and escalate rejected exits)."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import unittest

from test_review_pr1_s1 import ReviewSimHarness

from desktop_app.features.trading.notice_feed import entry_text
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.domain.validation import DomainError


class S3ExitRejectionAcceptanceTests(ReviewSimHarness):
    """Acceptance rows S3-1 through S3-8."""

    def test_s3_1_broker_immediate_reject_30_minutes_timing_and_cap(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.case.native.place_mode = 'Failed'

        for sec in range(0, 30 * 60 + 1, 10):
            self.step_time(t0 + timedelta(seconds=sec), bid=D('24970'), ask=D('24971'), last=D('24970'))
            self.pump()

        exits = self.exit_orders(lot.lot_id)
        offsets = [int((o.plan.decision_at - t0).total_seconds()) for o in exits]
        self.assertEqual(offsets[:3], [0, 30, 60], offsets)
        self.assertLessEqual(len(exits), 9, offsets)
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)

    def test_s3_2_broker_accepts_then_query_fails_same_cap(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.case.native.place_mode = 'Submitted'

        for sec in range(0, 30 * 60 + 1, 10):
            # Any accepted exit turns Failed before the next query.
            for trade in self.case.native.trades:
                if trade.order.action == 'Sell' and trade.status.status == 'Submitted':
                    trade.status.status = 'Failed'
            self.step_time(t0 + timedelta(seconds=sec), bid=D('24970'), ask=D('24971'), last=D('24970'))
            self.pump()

        exits = self.exit_orders(lot.lot_id)
        offsets = [int((o.plan.decision_at - t0).total_seconds()) for o in exits]
        self.assertEqual(offsets[:3], [0, 30, 60], offsets)
        self.assertLessEqual(len(exits), 9, offsets)
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)

    def test_s3_3_gateway_rejects_before_sdk_same_cap(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        sdk_before = self.placed()
        orig_submit = self.gateway.submit

        def reject_exits_before_sdk(plan, local_order_id):
            if plan.reduce_only:
                raise DomainError('broker_rejected', 'gateway rejected before sdk')
            return orig_submit(plan, local_order_id)

        self.gateway.submit = reject_exits_before_sdk
        for sec in range(0, 30 * 60 + 1, 10):
            self.step_time(t0 + timedelta(seconds=sec), bid=D('24970'), ask=D('24971'), last=D('24970'))
            self.pump()

        exits = self.exit_orders(lot.lot_id)
        offsets = [int((o.plan.decision_at - t0).total_seconds()) for o in exits]
        self.assertEqual(offsets[:3], [0, 30, 60], offsets)
        self.assertLessEqual(len(exits), 9, offsets)
        self.assertEqual(self.placed(), sdk_before)  # never reached SDK
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)

    def test_s3_4_two_rejects_then_third_accepted_and_filled_no_exit_rejected(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.case.native.place_mode = 'Failed'

        # Attempt #1 at 0s -> rejected.
        self.step_time(t0, bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        # Attempt #2 at 30s -> rejected.
        self.step_time(t0 + timedelta(seconds=30), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)

        # Attempt #3 at 60s -> accepted and filled!
        self.case.native.place_mode = 'Submitted'
        self.step_time(t0 + timedelta(seconds=60), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.ACCEPTED)
        self.case.native.fill(self.case.native.trades[-1], 1, D('24970'))
        self.step_time(t0 + timedelta(seconds=62), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()

        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
        self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
        self.assertFalse(any(n.code == 'EXIT_REJECTED' for n in self.active_notices()))

    def test_s3_5_third_rejection_urgent_notice_within_10s_and_auto_paused(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=2, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.look_notices()
        self.case.native.place_mode = 'Failed'

        for sec in (0, 30):
            self.step_time(t0 + timedelta(seconds=sec), bid=D('24970'), ask=D('24971'), last=D('24970'))
            self.pump()
            self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
            self.assertFalse(any(n.code == 'EXIT_REJECTED' for n in self.active_notices()))

        # 3rd rejection at 60s -> automatic paused + urgent notice within 10s (immediately at +2s).
        self.step_time(t0 + timedelta(seconds=60), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)

        self.step_time(t0 + timedelta(seconds=62), bid=D('24970'), ask=D('24971'), last=D('24970'))
        active = self.active_notices()
        rejected = [n for n in active if n.code == 'EXIT_REJECTED']
        self.assertEqual(len(rejected), 1, active)
        notice = rejected[0]
        self.assertEqual((notice.level, notice.position), ('URGENT', 'YES'))
        self.assertIn(lot.instrument_id, notice.subject)
        self.assertIn(str(lot.quantity), notice.subject)
        rendered = entry_text(notice)
        self.assertIn('請到券商端確認並處理', rendered)
        self.assertIn(str(lot.quantity), rendered)

    def test_s3_6_lot_a_rejected_does_not_block_lot_b_stop_in_one_round(self):
        self.setup_sim(stock=True)
        _, lot_a = self.open_and_fill(stock=False, stop_fraction=D('.001'), minute=1)
        _, lot_b = self.open_and_fill(stock=True, stop_fraction=D('.001'), minute=2)
        with self.engine.lock:
            self.engine._persist(
                'fixture_sellable_stock_b',
                replace(
                    self.engine.state,
                    positions=tuple(
                        replace(p, sellable_quantity=p.quantity, entry_trade_date=p.entry_trade_date - timedelta(days=3)) if p.lot_id == lot_b.lot_id else p
                        for p in self.engine.state.positions
                    ),
                    manual_acquisitions=tuple(
                        replace(a, available_on=self.engine.state.trading_day) if a.lot_id == lot_b.lot_id else a for a in self.engine.state.manual_acquisitions
                    ),
                ),
            )
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)

        # Reject futures (lot A) 3 times.
        orig_place = self.case.native.place_order

        def reject_futures_only(contract, order, timeout=30000, cb=None):
            trade = orig_place(contract, order, timeout=timeout, cb=cb)
            if contract.code == 'TMFL6' and order.action == 'Sell':
                trade.status.status = 'Failed'
            return trade

        self.case.native.place_order = reject_futures_only
        for sec in (0, 30, 60):
            self.step_time(t0 + timedelta(seconds=sec), bid=D('24970'), ask=D('24971'), last=D('24970'))
            self.pump()
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)

        # Lot B (stock) hits stop -> sent in 1 round!
        self.step_time(t0 + timedelta(seconds=65), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.set_quote(self.stock.instrument_id, D('19.50'), D('19.51'), D('19.50'))
        self.pump()
        exits_b = self.exit_orders(lot_b.lot_id)
        self.assertEqual(len(exits_b), 1)
        self.assertEqual(exits_b[0].status, OrderStatus.ACCEPTED)
        self.assertEqual(len(self.exit_orders(lot_a.lot_id)), 3)

    def test_s3_7_two_rejects_then_restart_and_reconcile_counts_third_and_keeps_interval(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.case.native.place_mode = 'Failed'

        # Reject #1 at 0s, #2 at 30s.
        self.step_time(t0, bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.step_time(t0 + timedelta(seconds=30), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
        self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)

        # Restart and reconcile at +45s.
        self.clock.value = t0 + timedelta(seconds=45)
        self.restart_engine(reconcile=True)
        # At +50s (< 30s since +30s): interval preserved, must NOT send yet!
        self.step_time(t0 + timedelta(seconds=50), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)

        # At +60s (>= 30s since +30s): sends #3 -> rejected -> counts as 3rd!
        self.step_time(t0 + timedelta(seconds=60), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 3)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
        self.assertTrue(any(n.code == 'EXIT_REJECTED' for n in self.active_notices()))

        # Must wait 5 minutes before #4.
        self.step_time(t0 + timedelta(seconds=120), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 3)

    def test_s3_8_forced_exit_window_1335_to_1343_rejected_every_30s_max_17_and_notices(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        start = session.opens_at.replace(hour=13, minute=35, second=0)
        self.look_notices()
        self.case.native.place_mode = 'Failed'

        noticed_at_third = False
        for sec in range(0, 9 * 60 + 1, 10):
            self.step_time(start + timedelta(seconds=sec), bid=D('25000'), ask=D('25001'), last=D('25000'))
            self.pump()
            if len(self.exit_orders(lot.lot_id)) == 3 and not noticed_at_third:
                noticed_at_third = any(n.code == 'EXIT_REJECTED' for n in self.active_notices())

        exits = self.exit_orders(lot.lot_id)
        self.assertTrue(noticed_at_third)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
        self.assertGreaterEqual(len(exits), 15)
        self.assertLessEqual(len(exits), 17, len(exits))
        # Confirm 30s cadence (not slowed to 5 minutes during forced-exit window).
        gaps = [int((b.plan.decision_at - a.plan.decision_at).total_seconds()) for a, b in zip(exits, exits[1:])]
        self.assertTrue(all(gap == 30 for gap in gaps), gaps)


if __name__ == '__main__':
    unittest.main()
