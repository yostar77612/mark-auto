"""Round 2 regressions through the automatic loop and fake broker."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic
from quantlab.trading.domain.models import OrderStatus, Side


class RoundTwoExitTests(ReviewSimHarness):
    def _pump_at(self, start, seconds, bid='24975'):
        price = D(bid)
        self.step_time(start + timedelta(seconds=seconds), bid=price, ask=price + 1, last=price, tolerate_error=True)
        self.pump()

    def _append_unrelated_events(self):
        before = self.engine.state.version
        for _ in range(205):
            self.engine._persist('filler', self.engine.state)
        self.assertGreater(self.engine.state.version - before, len(self.engine.state.events))

    def _assert_flat(self, lot):
        self.assertEqual(sum(order.filled for order in self.exit_orders(lot.lot_id)), lot.quantity)
        self.assertFalse(any(position.quantity for position in self.engine.state.positions))
        self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
        self.assertLessEqual(self.max_working_exits, 1)

    def test_forced_exit_retries_pre_order_failure_with_unrelated_unknown(self):
        _, lot = self.open_and_fill(intraday=True)
        automatic.pause_automatic(self.engine, 'order_result_unknown')
        self.at(13, 35)
        start = self.clock.now()
        original = self.engine.quotes[lot.instrument_id]
        stale = start - timedelta(seconds=45)
        self.engine.quotes[lot.instrument_id] = replace(original, source_at=stale, received_at=stale)

        before = self.placed()
        self.pump()
        attempt = self.engine.state.automatic.forced_attempts[0]
        self.assertEqual((attempt.status, attempt.order_id), (OrderStatus.REJECTED, ''))
        self._pump_at(start, 29)
        self.assertEqual(self.placed(), before)
        self._pump_at(start, 30)
        self.assertEqual(self.placed(), before + 1)
        self._pump_at(start, 60, '24970')
        self._pump_at(start, 61, '24970')
        self.assertEqual(self.placed(), before + 2)

        self.case.native.fill(self.case.native.trades[-1], lot.quantity, D('24970'))
        self._pump_at(start, 62, '24970')
        self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)
        self._assert_flat(lot)

    def test_first_forced_exit_waits_for_s2_cancel_confirmation_and_sends_remaining_quantity(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=4, side=Side.SELL)
        self.at(13, 34, 29)
        start = self.clock.now()
        self._pump_at(start, 0, '25024')
        first = self.exit_orders(lot.lot_id)[0]
        self.case.native.fill(self.case.native.trades[-1], 1, D('25025'))
        self._pump_at(start, 30, '25034')
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.CANCEL_PENDING)
        self.assertEqual(self.engine.state.automatic.forced_attempts, ())

        self.step_time(start + timedelta(seconds=31), bid=D('25034'), ask=D('25035'))
        self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.CANCELED)
        # The cached account read has the right quantity but omits this order.
        observation = self.engine.manual_observations[lot.account_ref]
        without_cancel = replace(observation, orders=tuple(row for row in observation.orders if row.local_order_id != first.order_id))
        self.engine.manual_observations[lot.account_ref] = without_cancel
        self.engine.manual_protective_observations[lot.account_ref] = without_cancel
        before = self.placed()
        self.pump()
        self.assertEqual(self.placed(), before)
        self.assertEqual(self.engine.state.automatic.forced_attempts, ())

        self._pump_at(start, 32, '25034')
        self.assertEqual(self.placed(), before + 1)
        exit_order = self.exit_orders(lot.lot_id)[-1]
        self.assertEqual((exit_order.plan.side, exit_order.plan.quantity), (Side.BUY, 3))
        self.case.native.fill(self.case.native.trades[-1], 3, D('25035'))
        self._pump_at(start, 33, '25034')
        self._assert_flat(lot)

    def test_restart_keeps_unconfirmed_cancel_count_and_latest_time_past_recent_events(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill()
        self.at(9, 5)
        start = self.clock.now()
        self._pump_at(start, 0)
        self.case.native.cancel_mode = 'Submitted'
        before = self.cancels()
        for seconds in range(30, 301, 30):
            self._pump_at(start, seconds, '24950')
        self.assertEqual(self.cancels() - before, 10)
        self._append_unrelated_events()
        self.assertFalse(any(kind.startswith('exit_cancel_pending:') for kind in self.engine.state.events))

        # Full materialization is unavailable. The verified stream is still readable.
        with patch.object(self._ledger, 'replay', side_effect=OSError('unavailable full replay')) as replay:
            self.clock.value = start + timedelta(seconds=301)
            self.restart_engine()
            for seconds in (301, 330, 599):
                self._pump_at(start, seconds, '24950')
            self.assertEqual(self.cancels() - before, 10)
            self._pump_at(start, 600, '24950')
            self.assertEqual(self.cancels() - before, 11)
        replay.assert_not_called()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertLessEqual(self.max_working_exits, 1)

    def test_restart_keeps_successful_resend_count_and_spacing_past_recent_events(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill()
        self.at(9, 5)
        start = self.clock.now()
        self._pump_at(start, 0)
        for count in range(10):
            price = str(24970 - count * 5)
            self._pump_at(start, count * 31 + 30, price)
            self._pump_at(start, count * 31 + 31, price)
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 11)
        self._append_unrelated_events()
        before = self.cancels()
        with patch.object(self._ledger, 'replay', wraps=self._ledger.replay) as replay:
            self.clock.value = start + timedelta(seconds=340)
            self.restart_engine()
            self._pump_at(start, 340, '24900')
            self._pump_at(start, 609, '24900')
            self.assertEqual(self.cancels(), before)
            self._pump_at(start, 610, '24900')
            self._pump_at(start, 611, '24900')
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 12)
        replay.assert_not_called()
        self.assertLessEqual(self.max_working_exits, 1)

    def test_active_exit_pumps_do_no_history_reads_at_either_journal_length(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill()
        self.at(9, 5)
        start = self.clock.now()
        self._pump_at(start, 0)
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        reads = []
        verified = self._ledger._verified
        with patch.object(self._ledger, 'replay', wraps=self._ledger.replay) as replay:
            with patch.object(self._ledger, '_verified', wraps=verified) as stream:
                for offset in (0, 10):
                    if offset:
                        self._append_unrelated_events()
                    for seconds in range(offset + 1, offset + 11):
                        self.engine._persist('filler', self.engine.state)
                        self._pump_at(start, seconds)
                    reads.append((replay.call_count, stream.call_count))
                    replay.reset_mock()
                    stream.reset_mock()
        self.assertEqual(reads, [(0, 0), (0, 0)])
        self.assertEqual(len(self.broker_working_exits(lot.lot_id)), 1)

    def test_closed_forced_exit_pumps_do_no_history_reads_after_streamed_restart(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True)
        self.at(13, 35)
        start = self.clock.now()
        self.case.native.place_mode = 'PendingSubmit'
        self._pump_at(start, 0)
        self._pump_at(start, 11)
        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.UNKNOWN)
        self._append_unrelated_events()
        with (
            patch.object(self._ledger, 'replay', wraps=self._ledger.replay) as replay,
            patch.object(self._ledger, '_verified', wraps=self._ledger._verified) as stream,
        ):
            self.clock.value = start + timedelta(seconds=12)
            self.restart_engine(reconcile=False)
            self.assertEqual(stream.call_count, 1)
            self.case.native.fill(self.case.native.trades[-1], 1, D('25000'))
            for seconds in range(13, 43):
                self._pump_at(start, seconds)
        self._assert_flat(lot)
        replay.assert_not_called()
        self.assertEqual(stream.call_count, 1)
