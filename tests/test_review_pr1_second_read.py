from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import full_day_rehearsal as rehearsal
from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic, daily_state
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.notice_exits import ExitWatch


class SecondReadTests(ReviewSimHarness):
    def test_pending_refresh_after_restart_remains_unknown(self):
        self.setup_sim(use_ledger=True)
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.case.native.place_mode = 'PendingSubmit'
        self.pump((self.bar(),))
        sent = self.placed()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
        self.clock.value += timedelta(seconds=2)
        self.restart_engine(reconcile=False)
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.refresh(tolerate_error=True)
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertFalse(self.engine.state.reconciled)
        self.pump()
        self.assertEqual(self.placed(), sent)

    def test_slow_pending_entry_is_not_a_cancel(self):
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.case.native.place_mode = 'PendingSubmit'
        place = self.case.native.place_order

        def slow_place(*args, **kwargs):
            trade = place(*args, **kwargs)
            self.clock.value += timedelta(seconds=10)
            return trade

        self.case.native.place_order = slow_place
        self.pump((self.bar(),))
        self.refresh(tolerate_error=True)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertNotIn('entry_cancel_unknown', self.engine.state.automatic.reasons)
        self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)

    def test_no_unsent_notice_during_slow_retry(self):
        _, lot = self.open_and_fill()
        watch = ExitWatch(self.bundle.kline_store, self.bundle.research_strategies.settlement_days)
        start = self.clock.now()
        for i in range(11):
            bid = D(24970 - i)
            moment = start + timedelta(seconds=31 * i)
            if i:
                self.step_time(moment - timedelta(seconds=1), bid=bid, ask=bid + 1)
                self.pump()
            if i == 10:
                self.case.native.place_mode = 'Failed'
            self.step_time(moment, bid=bid, ask=bid + 1)
            self.pump()
        self.assertEqual(len(self.exit_orders()), 11)
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.REJECTED)
        self.step_time(moment + timedelta(seconds=30))
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), '')
        self.step_time(moment + timedelta(minutes=5))
        self.assertEqual(watch.of(self.engine, self.engine.state, lot), 'EXIT_UNSENT')

    def test_signal_gateway_rejection_pauses_only_on_third_attempt(self):
        self.open_and_fill()
        self.at(9, 2)
        sent = self.placed()
        with (
            patch('quantlab.trading.application.coordinator.exit_signal', return_value=True),
            patch.object(self.gateway, 'submit', side_effect=DomainError('broker_rejected')),
        ):
            automatic.on_completed_bars(self.engine, (self.bar(),))
            self.assertEqual(self.exit_orders()[-1].status, OrderStatus.REJECTED)
            self.assertFalse(self.engine.state.automatic.auto_paused, self.engine.state.automatic.reasons)
            self.at(9, 2, 30)
            self.pump()
            self.assertFalse(self.engine.state.automatic.auto_paused)
            self.at(9, 3)
            self.pump()
        self.assertEqual(len(self.exit_orders()), 3)
        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
        self.assertEqual(self.placed(), sent)

    def test_daily_gateway_rejection_does_not_pause_on_first_attempt(self):
        record = self.deploy(interval='1d')
        automatic.resume_automatic(self.engine)
        spec = self.case.spec
        calendar = calendar_for_instrument(self.engine.calendar, spec)
        close = next(s.closes_at for s in reversed(calendar.sessions) if s.kind == 'DAY' and s.trade_date < self.engine.state.trading_day)
        cursor = EvaluationCursor(record.strategy_id, record.version, spec.instrument_id, '1d', close)

        def save(action, lot_id=''):
            intent = daily_state.create_intent(cursor, 'future-alias', action, spec.instrument_id, lot_id, record.evidence_hash, calendar, close)
            state = self.engine.state
            daily = daily_state.append_batch(state.automatic.daily, (intent,))
            auto = replace(state.automatic, daily=replace(daily, waiting_session=False))
            self.engine._persist('fixture_daily_open', replace(state, automatic=auto))

        save('ENTRY')
        self.at(9, 1)
        self.pump()
        self.case.native.fill(self.case.native.trades[-1], 1, D(25000))
        self.refresh()
        save('EXIT', self.engine.state.positions[-1].lot_id)
        self.at(9, 2)
        with patch.object(self.gateway, 'submit', side_effect=DomainError('broker_rejected')):
            self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.REJECTED)
        self.assertFalse(self.engine.state.automatic.auto_paused, self.engine.state.automatic.reasons)

    def test_model_time_gateway_rejection_does_not_pause_on_first_attempt(self):
        day, path = rehearsal.TODAY, rehearsal.day_path()
        app = rehearsal.installed(self)
        app.open_running(day, path)
        app.run(day, path, 1, 141)
        lot = app.engine.state.positions[-1]
        with patch.object(app.engine.gateways[lot.account_ref], 'submit', side_effect=DomainError('broker_rejected')):
            app.run(day, path, 141, 142)
        order = app.engine.state.orders[-1]
        self.assertTrue(order.plan.reduce_only)
        self.assertEqual(order.status, OrderStatus.REJECTED)
        self.assertFalse(app.engine.state.automatic.auto_paused, app.engine.state.automatic.reasons)

    def test_forced_takeover_waits_thirty_seconds_after_rejection(self):
        self.open_and_fill(intraday=True)
        self.at(13, 34, 50)
        self.set_quote(self.case.spec.instrument_id, D(24970), D(24971))
        self.case.native.place_mode = 'Failed'
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.REJECTED)
        self.case.native.place_mode = 'Submitted'
        for second in (0, 19):
            self.at(13, 35, second)
            self.pump()
            self.assertEqual(len(self.exit_orders()), 1)
        self.at(13, 35, 20)
        self.pump()
        self.assertEqual(len(self.exit_orders()), 2)
        self.assertTrue(self.exit_orders()[-1].key.startswith('forced-exit:'))

    def test_late_entry_cancel_is_not_an_exit_cancel(self):
        self.deploy(intraday=True)
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.pump((self.bar(),))
        entry = self.engine.state.orders[-1]
        before = self.cancels()
        self.at(13, 35)
        self.pump()
        self.assertEqual(self.cancels(), before + 1)
        self.assertNotIn(entry.order_id, self.engine.exit_history.cancels)

    def test_sequence_mismatch_leaves_state_and_exit_history_unchanged(self):
        state = self.engine.state
        with patch.object(self.engine.journal, 'append') as append:
            append.return_value.sequence = state.version + 2
            with self.assertRaises(DomainError) as error:
                self.engine._persist(f'exit_cancel_pending:example:{self.clock.now().isoformat()}', state)
        self.assertEqual(error.exception.code, 'journal_failed')
        self.assertIs(self.engine.state, state)
        self.assertFalse(self.engine.storage_failed)
        self.assertNotIn('example', self.engine.exit_history.cancels)

    def test_accepted_entry_cancel_timeout_keeps_its_reason_across_pumps(self):
        self.deploy(intraday=True)
        automatic.resume_automatic(self.engine)
        self.at(9, 1)
        self.pump((self.bar(),))
        self.case.native.cancel_mode = 'TIMEOUT'
        self.at(13, 35)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertIn('entry_cancel_unknown', self.engine.state.automatic.reasons)
        self.pump()
        self.pump()
        self.assertNotIn('order_result_unknown', self.engine.state.automatic.reasons)

    def test_timed_out_forced_exit_matched_by_tag_stays_unknown(self):
        self.open_and_fill(intraday=True)
        self.at(13, 35)
        self.case.native.place_mode = 'PendingSubmit'
        place = self.case.native.place_order

        def lose_receipt(*args, **kwargs):
            place(*args, **kwargs)
            raise TimeoutError

        self.case.native.place_order = lose_receipt
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.UNKNOWN)
        self.assertEqual(self.exit_orders()[-1].broker_ref, '')
        sent = self.placed()
        self.at(13, 35, 2, tolerate_error=True)
        self.assertEqual(self.case.adapter.orders[self.exit_orders()[-1].order_id].broker_order_ref, self.case.native.trades[-1].order.id)
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.UNKNOWN)
        self.assertFalse(self.engine.state.reconciled)
        self.at(13, 35, 31, tolerate_error=True)
        self.pump()
        self.assertEqual(self.placed(), sent)
