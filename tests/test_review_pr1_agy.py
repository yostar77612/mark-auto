from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch

import test_review_pr1_owner_and_forced_reject as owner
import test_review_pr1_transient as transient
from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic
from quantlab.trading.domain.models import OrderStatus, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.notice_exits import ExitWatch


class ExitReviewTests(ReviewSimHarness):
    def notice(self):
        watch = ExitWatch(self.bundle.kline_store, frozenset)
        return watch.of(self.engine, self.engine.state, self.engine.state.positions[-1])

    def test_daily_timeout_late_acceptance_needs_owner(self):
        transient.TransientExitTests.daily_exit(self, Side.BUY)
        self.at(9, 5)
        self.case.native.place_mode = 'TIMEOUT'
        self.pump()
        self.case.native.trades[-1].status.status = 'Submitted'
        self.at(9, 5, 31, tolerate_error=True)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.ACCEPTED)
        self.assertEqual(self.engine.state.automatic.daily.intents[-1].phase, 'DISPATCHED')
        self.assertEqual(self.notice(), 'EXIT_UNKNOWN')
        automatic.reconcile_automatic(self.engine)
        self.assertEqual(self.notice(), 'EXIT_UNFILLED')

    def test_forced_cancel_crosses_fill_of_smaller_owner_exit(self):
        self.setup_sim(futures_capital=D(95000), use_ledger=True)
        self.deploy(intraday=True, contracts=2)
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.pump((self.bar(),))
        entry = self.case.native.trades[-1]
        self.case.native.fill(entry, 1, D(25000))
        self.at(13, 25)
        lot = self.engine.state.positions[-1]
        self.set_quote(lot.instrument_id, D(24999), D(25000))
        result = owner.OwnerExitAndForcedLateRejectTests._submit_owner_exit(self, lot, request_id='partial-exit', mode='Submitted')
        self.assertTrue(result.accepted, result)
        self.case.native.fill(entry, 2, D(25000))
        self.case.native.fill_on_cancel = True
        self.at(13, 35)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.CANCEL_PENDING)
        self.at(13, 35, 1)
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.FILLED)
        obs = self.engine.manual_observations[lot.account_ref]
        stale = replace(obs, as_of=obs.as_of.replace(hour=13, minute=34, second=59))
        self.engine.manual_observations[lot.account_ref] = stale
        self.engine.manual_protective_observations[lot.account_ref] = stale
        self.pump()
        self.assertEqual(len(self.exit_orders()), 1)
        self.at(13, 35, 2)
        self.pump()
        self.assertEqual(len(self.exit_orders()), 2)
        self.assertEqual(self.exit_orders()[-1].plan.quantity, 1)

    def test_broker_cancel_waits_for_retry_before_unsent_notice(self):
        self.open_and_fill()
        self.at(9, 5)
        self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
        self.pump()
        self.case.native.trades[-1].status.status = 'Cancelled'
        for second, expected in ((11, ''), (30, 'EXIT_UNSENT')):
            self.at(9, 5, second)
            self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
            self.assertEqual(self.exit_orders()[-1].status, OrderStatus.CANCELED)
            self.assertEqual(self.notice(), expected)

    def test_unsent_cancel_preserves_previous_count_and_interval_on_restart(self):
        self.setup_sim(use_ledger=True)
        self.open_and_fill()
        self.case.native.cancel_mode = 'Submitted'
        self.at(9, 5)
        self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
        self.pump()
        order_id = self.exit_orders()[-1].order_id
        self.at(9, 5, 30)
        before = self.cancels()
        self.set_quote(self.case.spec.instrument_id, D(24955), D(24956))
        self.pump()
        self.assertEqual(self.cancels() - before, 1)
        self.at(9, 6)
        unsent_at = self.clock.now()
        self.set_quote(self.case.spec.instrument_id, D(24955), D(24956))
        with patch.object(self.gateway, 'cancel', side_effect=DomainError('capability_missing')) as cancel:
            self.pump()
            cancel.assert_called_once_with(order_id)
        self.assertEqual(self.engine.exit_history.cancels[order_id], (1, unsent_at))
        self.restart_engine(reconcile=False)
        self.assertEqual(self.engine.exit_history.cancels[order_id], (1, unsent_at))
        self.at(9, 6, 1)
        self.set_quote(self.case.spec.instrument_id, D(24955), D(24956))
        self.pump()
        self.assertEqual(self.cancels() - before, 1)
        self.at(9, 6, 30)
        self.set_quote(self.case.spec.instrument_id, D(24955), D(24956))
        self.pump()
        self.assertEqual(self.cancels() - before, 2)
