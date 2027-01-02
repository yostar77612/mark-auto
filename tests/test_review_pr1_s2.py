"""PR 1 review acceptance tests for S2 (cancel & resend unfilled strategy exits)."""

from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
import unittest

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application.codec import MAX_BYTES
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_contracts import ManualMutationForm
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus, Side


class S2ExitResendAcceptanceTests(ReviewSimHarness):
    """Acceptance rows S2-1 through S2-13."""

    def test_s2_1_stop_24975_unfilled_price_drops_5_every_15s(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        stop = next(o for o in self.engine.state.orders if o.order_id == lot.lot_id).plan.stop_price
        self.assertEqual(stop, D('24975'))

        # Trigger stop at 09:05:00 with bid=24975; drop 5 points every 15 seconds.
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].plan.limit_price, D('24975'))

        # +15s: price worsened to 24970, but < 30s -> must NOT cancel.
        self.step_time(t0 + timedelta(seconds=15), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.ACCEPTED)

        # +30s: price is 24965 -> cancels #1, confirms CANCELED + positions, resends #2 at 24965.
        self.step_time(t0 + timedelta(seconds=30), bid=D('24965'), ask=D('24966'), last=D('24965'))
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.CANCEL_PENDING)
        self.step_time(t0 + timedelta(seconds=31), bid=D('24965'), ask=D('24966'), last=D('24965'))
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 2)
        self.assertEqual(exits[0].status, OrderStatus.CANCELED)
        self.assertEqual(exits[1].plan.limit_price, D('24965'))
        self.assertEqual(exits[1].status, OrderStatus.ACCEPTED)

        # +45s: < 30s since #2 -> no cancel.
        self.step_time(t0 + timedelta(seconds=45), bid=D('24960'), ask=D('24961'), last=D('24960'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)

        # +61s (>= 30s since #2 at +31s): price is 24955 -> cancels #2, resends #3 at 24955.
        self.step_time(t0 + timedelta(seconds=61), bid=D('24955'), ask=D('24956'), last=D('24955'))
        self.pump()
        self.step_time(t0 + timedelta(seconds=62), bid=D('24955'), ask=D('24956'), last=D('24955'))
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 3)
        self.assertEqual([o.plan.limit_price for o in exits], [D('24975'), D('24965'), D('24955')])
        self.assertLessEqual(self.max_working_exits, 1)

        # Fill #3 -> flat.
        self.case.native.fill(self.case.native.trades[-1], 1, D('24955'))
        self.step_time(t0 + timedelta(seconds=65), bid=D('24955'), ask=D('24956'), last=D('24955'))
        self.pump()
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)

    def test_s2_2_unfilled_unchanged_bid_zero_cancels_in_10_minutes(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()
        cancels_before = self.cancels()
        for sec in range(15, 601, 15):
            self.step_time(t0 + timedelta(seconds=sec), bid=D('24975'), ask=D('24976'), last=D('24975'))
            self.pump()
        self.assertEqual(self.cancels() - cancels_before, 0)
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

    def test_s2_3_partial_fill_1_of_4_then_price_worsens_resends_3(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=4, stop_fraction=D('.001'))
        self.assertEqual(lot.quantity, 4)
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[0].plan.quantity, 4)

        # Partial fill 1 of 4 contracts.
        self.case.native.fill(self.case.native.trades[-1], 1, D('24975'))
        self.step_time(t0 + timedelta(seconds=10), bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 3)

        # At +30s price worsens -> cancels remaining 3, confirms position 3, resends 3 only.
        self.step_time(t0 + timedelta(seconds=30), bid=D('24960'), ask=D('24961'), last=D('24960'))
        self.pump()
        self.step_time(t0 + timedelta(seconds=31), bid=D('24960'), ask=D('24961'), last=D('24960'))
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 2)
        self.assertEqual(exits[1].plan.quantity, 3)
        self.assertEqual(exits[1].plan.limit_price, D('24960'))

        # Fill the remaining 3 -> total filled 4, flat.
        self.case.native.fill(self.case.native.trades[-1], 3, D('24960'))
        self.step_time(t0 + timedelta(seconds=35), bid=D('24960'), ask=D('24961'), last=D('24960'))
        self.pump()
        self.assertEqual(sum(o.filled for o in self.exit_orders(lot.lot_id)), 4)
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
        self.assertLessEqual(self.max_working_exits, 1)

    def test_s2_4_cancel_fill_race_zero_resend_no_opposite_position(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=4, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()

        # Cancel crosses a full fill at the broker.
        self.case.native.fill_on_cancel = True
        self.step_time(t0 + timedelta(seconds=30), bid=D('24960'), ask=D('24961'), last=D('24960'))
        self.pump()
        self.step_time(t0 + timedelta(seconds=31), bid=D('24955'), ask=D('24956'), last=D('24955'))
        self.pump()
        self.step_time(t0 + timedelta(seconds=65), bid=D('24950'), ask=D('24951'), last=D('24950'))
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
        self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
        self.assertLessEqual(self.max_working_exits, 1)

    def test_s2_5_price_recovers_above_stop_after_cancel_still_exits_to_zero(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()

        # At +30s price drops -> cancel sent.
        self.step_time(t0 + timedelta(seconds=30), bid=D('24965'), ask=D('24966'), last=D('24965'))
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.CANCEL_PENDING)

        # Broker confirms CANCELED, and price rebounds ABOVE stop (25050 > 24975)!
        self.step_time(t0 + timedelta(seconds=31), bid=D('25050'), ask=D('25051'), last=D('25050'))
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 2)
        self.assertEqual(exits[1].plan.limit_price, D('25050'))
        self.case.native.fill(self.case.native.trades[-1], 1, D('25050'))
        self.step_time(t0 + timedelta(seconds=35), bid=D('25050'), ask=D('25051'), last=D('25050'))
        self.pump()
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)

    def test_s2_6_cancel_timeout_unknown_zero_resends_and_urgent_notice(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.look_notices()
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()

        # Cancel times out -> UNKNOWN, 0 resends, urgent EXIT_UNKNOWN notice emitted.
        self.case.native.cancel_mode = 'TIMEOUT'
        self.step_time(t0 + timedelta(seconds=30), bid=D('24965'), ask=D('24966'), last=D('24965'))
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.UNKNOWN)
        self.assertIn('outcome_unknown', self.engine.state.issues)
        urgent = [n for n in self.active_notices() if n.level == 'URGENT']
        self.assertTrue(any(n.code == 'EXIT_UNKNOWN' for n in urgent), urgent)

        # Broker still cannot confirm (Inactive) across more rounds -> 0 resends.
        self.case.native.trades[-1].status.status = 'Inactive'
        self.step_time(t0 + timedelta(seconds=65), bid=D('24950'), ask=D('24951'), last=D('24950'), tolerate_error=True)
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

    def test_s2_7_limit_down_no_bid_for_20_minutes_keeps_original_order(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()
        cancels_before = self.cancels()

        # Limit down: bid absent -> executable quote dropped (as OneSidedQuote does in runtime).
        self.engine.quotes.pop(self.case.spec.instrument_id, None)
        for sec in range(30, 20 * 60 + 1, 30):
            self.clock.value = t0 + timedelta(seconds=sec)
            self.refresh()
            self.pump()
        self.assertEqual(self.cancels() - cancels_before, 0)
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.ACCEPTED)

    def test_s2_8_full_day_unfilled_worsening_price_order_caps_and_journal_writable(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        # Start at 09:02 (immediately after entry at 09:01) and run steadily through 13:44 with worsening bid.
        t0 = session.opens_at.replace(hour=9, minute=2, second=0)
        end_non_forced = session.opens_at.replace(hour=13, minute=35, second=0)
        end_forced = session.opens_at.replace(hour=13, minute=44, second=0)
        price = D('24975')
        now = t0
        non_forced_count = 0
        while now <= end_forced:
            if now == end_non_forced:
                non_forced_count = len(self.exit_orders(lot.lot_id))
            price = max(D('22600'), price - D('1'))
            self.step_time(now, bid=price, ask=price + D('1'), last=price)
            self.pump()
            if any(o.status is OrderStatus.CANCEL_PENDING for o in self.engine.state.orders):
                self.step_time(now + timedelta(seconds=1), bid=price, ask=price + D('1'), last=price)
                self.pump()
            now += timedelta(seconds=30)
        total_count = len(self.exit_orders(lot.lot_id))
        self.assertGreater(non_forced_count, 10)
        self.assertLessEqual(non_forced_count, 70, non_forced_count)
        self.assertLessEqual(total_count, 90, total_count)
        self.assertLessEqual(self.max_working_exits, 1)
        self.assertFalse(self.engine.storage_failed)
        self.assertLess(self.engine.snapshot_bytes, MAX_BYTES)
        # Prove journal is still writable.
        with self.engine.lock:
            self.engine._persist('s2_8_writability_probe', self.engine.state)

    def test_s2_9_user_amended_exit_untouched_after_30s(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
        self.pump()
        working = self.exit_orders(lot.lot_id)[0]

        # Owner amends price at +5s.
        self.step_time(t0 + timedelta(seconds=5), bid=D('24970'), ask=D('24971'), last=D('24970'))
        amend = ManualMutationForm(self.case.scope, 'owner-amend-1', working.order_id, price=D('24970'), confirmed=True)
        receipt = self.case.service.execute(self.case.command(UiAction.AMEND_MANUAL, manual_mutation=amend))
        self.assertTrue(receipt.accepted, receipt)
        self.refresh()
        self.assertIn('owner_closed_position', self.engine.state.automatic.reasons)

        # Wait > 30s with further price drops: program must NOT cancel or resend that order.
        cancels_before = self.cancels()
        for sec in (20, 40, 60, 90):
            price = D('24970') - D(sec)
            self.step_time(t0 + timedelta(seconds=sec), bid=price, ask=price + D('1'), last=price)
            self.pump()
        self.assertEqual(self.cancels() - cancels_before, 0)
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.ACCEPTED)

    def test_s2_10_stop_resend_enters_1335_forced_exit_takes_over(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=13, minute=33, second=0)

        # Stop triggers at 13:33, resends at 13:33:30 and 13:34:00, then crosses 13:35:00.
        price = D('24975')
        bid_at = {}
        for sec in range(0, 4 * 60 + 1, 15):
            now = t0 + timedelta(seconds=sec)
            price -= D('2')
            bid_at[now] = price
            self.step_time(now, bid=price, ask=price + D('1'), last=price)
            self.pump()
            if any(o.status is OrderStatus.CANCEL_PENDING for o in self.engine.state.orders):
                confirm_at = now + timedelta(seconds=1)
                bid_at[confirm_at] = price
                self.step_time(confirm_at, bid=price, ask=price + D('1'), last=price)
                self.pump()
        exits = self.exit_orders(lot.lot_id)
        forced = [o for o in exits if o.key.startswith('forced-exit:')]
        self.assertTrue(forced, [o.key for o in exits])
        latest = forced[-1]
        self.assertEqual(latest.status, OrderStatus.ACCEPTED)
        self.assertEqual(latest.plan.limit_price, bid_at[latest.plan.decision_at])
        working_broker = self.broker_working_exits(lot.lot_id)
        self.assertEqual(len(working_broker), 1)
        self.assertEqual(D(str(working_broker[0][1].order.price)), latest.plan.limit_price)
        self.assertLessEqual(self.max_working_exits, 1)
        self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_s2_11_restart_and_reconcile_mid_resend_keeps_count_and_interval(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        now = session.opens_at.replace(hour=9, minute=5, second=0)
        price = D('24975')

        # Initial exit + 10 fast resends (11 total orders) -> next interval must be 5 minutes.
        self.step_time(now, bid=price, ask=price + D('1'), last=price)
        self.pump()
        for _ in range(10):
            now += timedelta(seconds=31)
            price -= D('5')
            self.step_time(now, bid=price, ask=price + D('1'), last=price)
            self.pump()
            now += timedelta(seconds=1)
            self.step_time(now, bid=price, ask=price + D('1'), last=price)
            self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 11)
        last_sent_at = self.exit_orders(lot.lot_id)[-1].plan.decision_at

        # Restart and reconcile 30 seconds later -> must NOT resend yet (interval is 5 min!).
        self.clock.value = last_sent_at + timedelta(seconds=30)
        self.restart_engine(reconcile=True)
        for delta in (35, 120, 290):
            price -= D('5')
            self.step_time(last_sent_at + timedelta(seconds=delta), bid=price, ask=price + D('1'), last=price)
            self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 11)

        # At 5 minutes after last_sent_at -> cancels and sends #12!
        price -= D('5')
        self.step_time(last_sent_at + timedelta(seconds=300), bid=price, ask=price + D('1'), last=price)
        self.pump()
        self.step_time(last_sent_at + timedelta(seconds=301), bid=price, ask=price + D('1'), last=price)
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 12)
        self.assertLessEqual(self.max_working_exits, 1)

    def test_s2_12_short_position_stop_symmetric_s2_1_s2_3_s2_4(self):
        # Subtest 1: S2-1 symmetric for short (BUY to cover at rising ask).
        with self.subTest('short_s2_1'):
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(side=Side.SELL, contracts=1, stop_fraction=D('.001'))
            self.assertEqual(lot.direction, Side.SELL)
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=9, minute=5, second=0)
            self.step_time(t0, bid=D('25024'), ask=D('25025'), last=D('25025'))
            self.pump()
            self.assertEqual(self.exit_orders(lot.lot_id)[0].plan.side, Side.BUY)
            self.assertEqual(self.exit_orders(lot.lot_id)[0].plan.limit_price, D('25025'))
            self.step_time(t0 + timedelta(seconds=30), bid=D('25034'), ask=D('25035'), last=D('25035'))
            self.pump()
            self.step_time(t0 + timedelta(seconds=31), bid=D('25034'), ask=D('25035'), last=D('25035'))
            self.pump()
            exits = self.exit_orders(lot.lot_id)
            self.assertEqual([o.plan.limit_price for o in exits], [D('25025'), D('25035')])
            self.case.native.fill(self.case.native.trades[-1], 1, D('25035'))
            self.step_time(t0 + timedelta(seconds=35), bid=D('25034'), ask=D('25035'), last=D('25035'))
            self.pump()
            self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
            self.assertLessEqual(self.max_working_exits, 1)

        # Subtest 2: S2-3 symmetric for short (4 short, 1 filled, resend 3).
        with self.subTest('short_s2_3'):
            self.setUp()
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(side=Side.SELL, contracts=4, stop_fraction=D('.001'))
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=9, minute=5, second=0)
            self.step_time(t0, bid=D('25024'), ask=D('25025'), last=D('25025'))
            self.pump()
            self.case.native.fill(self.case.native.trades[-1], 1, D('25025'))
            self.step_time(t0 + timedelta(seconds=30), bid=D('25039'), ask=D('25040'), last=D('25040'))
            self.pump()
            self.step_time(t0 + timedelta(seconds=31), bid=D('25039'), ask=D('25040'), last=D('25040'))
            self.pump()
            exits = self.exit_orders(lot.lot_id)
            self.assertEqual([o.plan.quantity for o in exits], [4, 3])
            self.case.native.fill(self.case.native.trades[-1], 3, D('25040'))
            self.step_time(t0 + timedelta(seconds=35), bid=D('25039'), ask=D('25040'), last=D('25040'))
            self.pump()
            self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
            self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])

        # Subtest 3: S2-4 symmetric for short (cancel-fill race -> 0 resends, never turns long).
        with self.subTest('short_s2_4'):
            self.setUp()
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(side=Side.SELL, contracts=4, stop_fraction=D('.001'))
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=9, minute=5, second=0)
            self.step_time(t0, bid=D('25024'), ask=D('25025'), last=D('25025'))
            self.pump()
            self.case.native.fill_on_cancel = True
            self.step_time(t0 + timedelta(seconds=30), bid=D('25040'), ask=D('25041'), last=D('25041'))
            self.pump()
            self.step_time(t0 + timedelta(seconds=31), bid=D('25045'), ask=D('25046'), last=D('25046'))
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
            self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
            self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])

    def test_s2_13_stock_t_plus_2_unsellable_no_order_no_resend_loop(self):
        self.setup_sim(stock=True)
        _, lot = self.open_and_fill(stock=True)
        self.assertEqual(lot.quantity, 1000)
        self.assertEqual(lot.sellable_quantity, 0)  # T+2 stock bought today, day_trade=False
        session = calendar_for_instrument(self.engine.calendar, self.stock).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=5, second=0)
        placed_before = self.placed()
        for sec in range(0, 601, 30):
            self.clock.value = t0 + timedelta(seconds=sec)
            price = D('19.50') - D('0.01') * (sec // 30)
            self.set_quote(self.stock.instrument_id, price, price + D('0.01'), price)
            self.refresh()
            self.pump()
        self.assertEqual(self.placed(), placed_before)
        self.assertEqual(self.exit_orders(lot.lot_id), ())

    def test_s2_14_unconfirmed_cancel_spaced_by_s2_interval_and_survives_restart(self):
        # Subtest 1: non-forced S2 exit where broker keeps answering Submitted to cancel over 600s + restarts.
        with self.subTest('non_forced_600s_and_restart'):
            self.setUp()
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=9, minute=5, second=0)
            self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

            self.case.native.cancel_mode = 'Submitted'
            before_cancels, before_version = self.cancels(), self.engine.state.version
            cancel_seconds = []
            for sec in range(30, 630):
                if sec in (45, 320):
                    self.clock.value = t0 + timedelta(seconds=sec)
                    self.restart_engine(reconcile=True)
                c0 = self.cancels()
                self.step_time(t0 + timedelta(seconds=sec), bid=D('24950'), ask=D('24951'), last=D('24950'))
                self.pump()
                if self.cancels() > c0:
                    cancel_seconds.append(sec)
            total_cancels = self.cancels() - before_cancels
            # First 10 cancel attempts >= 30s apart (30..300s), then 5 min (600s) -> 11 cancels in 600s, NOT 600.
            self.assertEqual(cancel_seconds[:3], [30, 60, 90], cancel_seconds)
            self.assertLessEqual(total_cancels, 12, cancel_seconds)
            self.assertGreaterEqual(total_cancels, 10, cancel_seconds)
            self.assertLessEqual(self.engine.state.version - before_version, 60)
            self.assertEqual(len(self.broker_working_exits(lot.lot_id)), 1)
            self.assertLessEqual(self.max_broker_working_exits, 1)

        # Subtest 2: forced-exit window with unconfirmed cancel + restart preserves >= 30s cancel spacing.
        with self.subTest('forced_window_unconfirmed_cancel_and_restart'):
            self.setUp()
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(intraday=True, contracts=1, stop_fraction=D('.001'))
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=13, minute=35, second=0)
            self.step_time(t0, bid=D('24999'), ask=D('25000'), last=D('25000'))
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

            self.case.native.cancel_mode = 'Submitted'
            before_cancels = self.cancels()
            cancel_seconds = []
            for sec in range(30, 190, 5):
                if sec == 45:
                    self.clock.value = t0 + timedelta(seconds=sec)
                    self.restart_engine(reconcile=True)
                c0 = self.cancels()
                self.step_time(t0 + timedelta(seconds=sec), bid=D('24990'), ask=D('24991'), last=D('24990'))
                self.pump()
                if self.cancels() > c0:
                    cancel_seconds.append(sec)
            self.assertEqual(cancel_seconds, [30, 60, 90, 120, 150, 180], cancel_seconds)
            self.assertEqual(self.cancels() - before_cancels, 6)
            self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.ACCEPTED)
            self.assertEqual(self.engine.state.automatic.forced_attempts[-1].status, OrderStatus.ACCEPTED)

            # Once broker accepts cancel at +210s, it cancels and resends #2 cleanly.
            self.case.native.cancel_mode = 'Cancelled'
            self.step_time(t0 + timedelta(seconds=210), bid=D('24985'), ask=D('24986'), last=D('24985'))
            self.pump()
            self.step_time(t0 + timedelta(seconds=211), bid=D('24985'), ask=D('24986'), last=D('24985'))
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
            self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.ACCEPTED)
            self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_s2_15_stale_full_observation_does_not_hide_fresh_protective_observation(self):
        # Subtest 1: direct stale manual_observations entry must not mask a newer manual_protective_observations entry.
        with self.subTest('stale_full_vs_fresh_protective'):
            self.setUp()
            _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=9, minute=5, second=0)
            self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
            stale_obs = self.engine.manual_observations['future-alias']
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

            # At +35s: fresh protective observation exists, while manual_observations still holds the stale t0 entry.
            self.step_time(t0 + timedelta(seconds=35), bid=D('24965'), ask=D('24966'), last=D('24965'))
            fresh_35 = self.engine.manual_observations['future-alias']
            self.engine.manual_observations['future-alias'] = stale_obs
            self.engine.manual_protective_observations['future-alias'] = fresh_35
            self.manual_runtime_stub.protective_stamp = self.manual_runtime_stub.stamp
            self.pump()
            self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.CANCEL_PENDING)

            # At +36s: cancel confirmed in fresh protective observation while manual_observations still has stale_obs.
            self.step_time(t0 + timedelta(seconds=36), bid=D('24965'), ask=D('24966'), last=D('24965'))
            fresh_36 = self.engine.manual_observations['future-alias']
            self.engine.manual_observations['future-alias'] = stale_obs
            self.engine.manual_protective_observations['future-alias'] = fresh_36
            self.manual_runtime_stub.protective_stamp = self.manual_runtime_stub.stamp
            self.pump()
            exits = self.exit_orders(lot.lot_id)
            self.assertEqual(len(exits), 2, 'stale manual_observations must not hide newer manual_protective_observations')
            self.assertEqual(exits[-1].plan.limit_price, D('24965'))
            self.assertLessEqual(self.max_broker_working_exits, 1)

        # Subtest 2: multi-account partial reconcile failure (stock account fails, futures account healthy).
        with self.subTest('multi_account_other_account_reconcile_fails'):
            self.setUp()
            self.setup_sim(stock=True, futures_capital=D('40000'))
            _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=9, minute=5, second=0)
            self.step_time(t0, bid=D('24975'), ask=D('24976'), last=D('24975'))
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

            native = self.case.native
            original_positions = native.list_positions

            def positions_with_external_stock(account=None, unit=None, timeout=30000, cb=None):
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
                return original_positions(account=account, unit=unit, timeout=timeout, cb=cb)

            native.list_positions = positions_with_external_stock
            for i in range(1, 21):
                price = D('24975') - D(5 * i)
                self.step_time(t0 + timedelta(seconds=15 * i), bid=price, ask=price + D('1'), last=price, tolerate_error=True)
                self.pump()
            self.assertGreater(len(self.exit_orders(lot.lot_id)), 2)
            self.assertLessEqual(self.max_broker_working_exits, 1)


if __name__ == '__main__':
    unittest.main()
