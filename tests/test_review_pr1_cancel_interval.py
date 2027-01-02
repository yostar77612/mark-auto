from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.notice_exits import ExitWatch


class ExitCancelTests(ReviewSimHarness):
    def test_numbered_forced_recovery_stays_known_during_cancel(self):
        self.open_and_fill(intraday=True)
        self.at(13, 35)
        self.case.native.place_mode = 'PendingSubmit'
        self.pump()
        self.at(13, 35, 11, tolerate_error=True)
        self.pump()
        watch = ExitWatch(self.bundle.kline_store, frozenset)
        lot = self.engine.state.positions[-1]
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), 'EXIT_UNKNOWN')
        self.case.native.trades[-1].status.status = 'Submitted'
        self.at(13, 35, 31, tolerate_error=True)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.CANCEL_PENDING)
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), 'EXIT_UNFILLED')

    def check_unsent_cancel(self, forced):
        self.setup_sim(use_ledger=True)
        self.open_and_fill(intraday=forced)
        hour, minute = (13, 35) if forced else (9, 5)
        self.at(hour, minute)
        start = self.clock.now()
        self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
        self.pump()
        order_id = self.exit_orders()[-1].order_id

        def step(seconds):
            self.step_time(start + timedelta(seconds=seconds), bid=D(24955), ask=D(24956), last=D(24955))
            self.pump()

        with patch.object(self.gateway, 'cancel', side_effect=DomainError('capability_missing')) as cancel:
            step(30)
            step(31)
            cancel.assert_called_once_with(order_id)
        self.restart_engine(reconcile=False)
        before = self.cancels()
        step(59)
        self.assertEqual(self.cancels(), before)
        step(60)
        self.assertEqual(self.cancels(), before + 1)
        self.assertEqual(self.engine.exit_history.cancels[order_id][0], 1)

    def test_forced_unsent_cancel_interval(self):
        self.check_unsent_cancel(True)

    def test_nonforced_unsent_cancel_interval(self):
        self.check_unsent_cancel(False)
