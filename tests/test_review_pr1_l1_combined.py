"""PR 1 review acceptance tests for L1 (routine close with terminal reduce_only) and Section 5 item 4 combined scenarios."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import unittest

import full_day_rehearsal as rehearsal
from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application.state import replace_order
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus, Side
from quantlab.trading.runtime.automatic import AutomaticRuntime


class L1RoutineCloseAcceptanceTests(unittest.TestCase):
    """Acceptance rows L1-1 through L1-4."""

    def _run_intraday_entry_and_forced_exit_to_close(self):
        day = rehearsal.TODAY
        app = rehearsal.installed(self, notices=False)
        path = rehearsal.day_path()
        # Keep prices flat after minute 46 so the morning long stays open until 13:35 forced exit.
        flat_path = tuple(path[i] if i <= 45 else (20120, 20125, 20115, 20120) for i in range(rehearsal.MINUTES))
        app.open_running(day, flat_path)
        app.run(day, flat_path, 1, 50)
        self.assertGreater(app.broker.net(), 0)
        # Jump to 13:34..13:40 (skipping DS18's 95-bar time exit) so forced exit triggers at 13:35 and fills cleanly.
        for minute_idx in (289, 290, 291, 295):
            app.clock.value = rehearsal.minute_start(day, minute_idx)
            app.tick(20120)
            app.cycle()
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual(sum(lot.quantity for lot in app.engine.state.positions), 0)
        self.assertTrue(any(o.plan.reduce_only and o.status is OrderStatus.FILLED for o in app.engine.state.orders))
        return app, day

    def test_l1_1_intraday_entry_forced_exit_filled_1345_routine_close(self):
        app, day = self._run_intraday_entry_and_forced_exit_to_close()
        app.close_of_day(day)
        # After 13:45 close, routine-close check must succeed and pause reasons must contain ONLY intraday_force_exit.
        self.assertEqual(app.automatic().reasons, ('intraday_force_exit',))
        self.assertEqual(app.bundle.automatic_runtime._health_reason(app.engine, routine_close=True), 'intraday_force_exit')

    def test_l1_2_pre_fix_ledger_with_reserved_terminal_exit_judges_routine_close_without_new_events(self):
        app, day = self._run_intraday_entry_and_forced_exit_to_close()
        app.close_of_day(day)
        engine = app.engine
        exits = [o for o in engine.state.orders if o.plan.reduce_only and o.status is OrderStatus.FILLED]
        self.assertTrue(exits)
        # Verify the pre-fix ledger shape: reduce_only terminal order still has RESERVED status and non-zero quantity, 0 cash/risk.
        self.assertEqual(exits[-1].reservation.status, OrderStatus.RESERVED)
        self.assertGreater(exits[-1].reservation.quantity, 0)
        self.assertEqual(exits[-1].reservation.cash, D('0'))
        self.assertEqual(exits[-1].reservation.risk, D('0'))

        version_before = engine.state.version
        events_before = len(engine.journal.replay())
        references = tuple(sorted(engine.gateways))
        self.assertTrue(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))
        self.assertEqual(engine.state.version, version_before)
        self.assertEqual(len(engine.journal.replay()), events_before)

    def test_l1_3_unfinished_exit_open_position_or_real_market_fault_still_anomaly(self):
        app, day = self._run_intraday_entry_and_forced_exit_to_close()
        app.close_of_day(day)
        engine = app.engine
        references = tuple(sorted(engine.gateways))
        base_state = engine.state
        exit_order = next(o for o in base_state.orders if o.plan.reduce_only)

        # 1. Unfinished exit order (ACCEPTED) -> anomaly.
        engine.state = replace_order(base_state, replace(exit_order, status=OrderStatus.ACCEPTED))
        self.assertFalse(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))

        # 2. Non-zero position -> anomaly.
        lot = base_state.positions[0]
        engine.state = replace(base_state, positions=(replace(lot, quantity=1), *base_state.positions[1:]))
        self.assertFalse(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))

        # 3. reduce_only order with non-zero cash or risk reservation -> still anomaly.
        engine.state = replace_order(base_state, replace(exit_order, reservation=replace(exit_order.reservation, cash=D('1'))))
        self.assertFalse(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))
        engine.state = replace_order(base_state, replace(exit_order, reservation=replace(exit_order.reservation, risk=D('1'))))
        self.assertFalse(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))

        # 4. Real market fault (non-close quote refusal) -> routine close rejected, _health_reason returns preflight_market.
        engine.state = base_state
        manual_rt = app.bundle.manual_runtime
        old_facts = manual_rt.notice_facts
        manual_rt.notice_facts = replace(old_facts, quote_refusals={app.spec.instrument_id: 'market_data_not_connected'})
        try:
            self.assertEqual(app.bundle.automatic_runtime._health_reason(engine, routine_close=True), 'preflight_market')
        finally:
            manual_rt.notice_facts = old_facts

    def test_l1_4_entry_order_reservation_mismatch_still_anomaly(self):
        app, day = self._run_intraday_entry_and_forced_exit_to_close()
        app.close_of_day(day)
        engine = app.engine
        references = tuple(sorted(engine.gateways))
        base_state = engine.state
        entry_order = next(o for o in base_state.orders if not o.plan.reduce_only and o.status is OrderStatus.FILLED)

        # Entry order reservation status mismatch -> anomaly.
        engine.state = replace_order(base_state, replace(entry_order, reservation=replace(entry_order.reservation, status=OrderStatus.RESERVED)))
        self.assertFalse(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))

        # Entry order reservation quantity non-zero -> anomaly.
        engine.state = replace_order(base_state, replace(entry_order, reservation=replace(entry_order.reservation, quantity=1)))
        self.assertFalse(AutomaticRuntime._flat_routine_close_book(engine, references, engine.clock.now()))


class CombinedScenarioSection5Item4Tests(ReviewSimHarness):
    """Section 5 item 4: stop -> PendingSubmit -> accepted unfilled -> resend rejected 2x -> restart -> reconcile -> filled (long & short)."""

    def _run_combined(self, *, side: Side):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(side=side, contracts=4, stop_fraction=D('.001'))
        self.assertEqual((lot.direction, lot.quantity), (side, 4))
        sign = 1 if side is Side.BUY else -1
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        t0 = session.opens_at.replace(hour=9, minute=10, second=0)

        def check_no_opposite():
            pos = self.case.native.list_positions(account=self.case.native.account)
            if pos:
                expected_dir = 'Buy' if side is Side.BUY else 'Sell'
                self.assertEqual(pos[0].direction, expected_dir, f'flipped to opposite side: {pos}')
            for p in self.engine.state.positions:
                if p.quantity:
                    self.assertEqual(p.direction, side)

        def quote_at(level: D):
            return (level, level + D('1'), level) if side is Side.BUY else (level - D('1'), level, level)

        # 1. Stop triggers -> PendingSubmit (with broker ref).
        stop_level = D('24975') if side is Side.BUY else D('25025')
        self.case.native.place_mode = 'PendingSubmit'
        bid, ask, last = quote_at(stop_level)
        self.step_time(t0, bid=bid, ask=ask, last=last)
        self.pump()
        check_no_opposite()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.SUBMITTING)
        self.assertFalse(self.engine.state.automatic.auto_paused)

        # 2. Broker accepts (Submitted), unfilled.
        self.case.native.trades[-1].status.status = 'Submitted'
        self.step_time(t0 + timedelta(seconds=1), bid=bid, ask=ask, last=last)
        self.pump()
        check_no_opposite()
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.ACCEPTED)

        # 3. Price worsens after 30s -> cancel #1, resend #1 rejected (Failed).
        worse1 = stop_level - D('10') * sign
        self.case.native.place_mode = 'Failed'
        bid1, ask1, last1 = quote_at(worse1)
        self.step_time(t0 + timedelta(seconds=30), bid=bid1, ask=ask1, last=last1)
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.CANCEL_PENDING)
        self.step_time(t0 + timedelta(seconds=31), bid=bid1, ask=ask1, last=last1)
        self.pump()
        check_no_opposite()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 2)
        self.assertEqual((exits[0].status, exits[1].status), (OrderStatus.CANCELED, OrderStatus.REJECTED))

        # 4. 30s later -> resend #2 rejected (Failed).
        worse2 = stop_level - D('20') * sign
        bid2, ask2, last2 = quote_at(worse2)
        self.step_time(t0 + timedelta(seconds=61), bid=bid2, ask=ask2, last=last2)
        self.pump()
        check_no_opposite()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 3)
        self.assertEqual(exits[2].status, OrderStatus.REJECTED)
        self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)

        # 5. Restart and reconcile mid-backoff (+75s: only 14s after reject #2).
        self.clock.value = t0 + timedelta(seconds=75)
        self.restart_engine(reconcile=True)
        self.case.native.place_mode = 'Submitted'
        self.step_time(t0 + timedelta(seconds=80), bid=bid2, ask=ask2, last=last2)
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 3)  # backoff survived restart

        # 6. 30s after reject #2 (+91s) -> resend #3 accepted & filled!
        worse3 = stop_level - D('30') * sign
        bid3, ask3, last3 = quote_at(worse3)
        self.step_time(t0 + timedelta(seconds=91), bid=bid3, ask=ask3, last=last3)
        self.pump()
        check_no_opposite()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 4)
        self.assertEqual(exits[3].status, OrderStatus.ACCEPTED)
        self.assertEqual(exits[3].plan.quantity, 4)

        self.case.native.fill(self.case.native.trades[-1], 4, worse3)
        self.step_time(t0 + timedelta(seconds=93), bid=bid3, ask=ask3, last=last3)
        self.pump()
        check_no_opposite()

        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
        self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
        self.assertLessEqual(self.max_working_exits, 1)

    def test_combined_section5_item4_long(self):
        self._run_combined(side=Side.BUY)

    def test_combined_section5_item4_short(self):
        self._run_combined(side=Side.SELL)


if __name__ == '__main__':
    unittest.main()
