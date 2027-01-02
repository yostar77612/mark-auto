"""The pump and the account refresh run independently."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic, daily_state
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_contracts import ManualMutationForm
from quantlab.trading.application.preflight import engine_preflight_facts
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus, Side


class TransientExitTests(ReviewSimHarness):
    def daily_exit(self, side):
        record = self.deploy(interval='1d', side=side)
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

    def cancel_exit(self, kind, side):
        forced = kind == 'forced'
        if kind == 'daily':
            self.daily_exit(side)
        else:
            self.open_and_fill(intraday=forced, side=side)
        start = self.clock.now().replace(hour=13 if forced else 9, minute=35 if forced else 5)
        bid = D(24999 if kind != 'stop' else 24965 if side is Side.BUY else 25035)
        self.step_time(start, bid=bid, ask=bid + 1)
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.ACCEPTED)
        bid += -10 if side is Side.BUY else 10
        self.step_time(start + timedelta(seconds=30), bid=bid, ask=bid + 1)
        self.pump()
        self.clock.value = start + timedelta(seconds=31)

    def test_pump_before_refresh(self):
        for kind in ('stop', 'forced', 'daily'):
            for side in Side:
                with self.subTest(kind=kind, side=side):
                    self.setup_sim()
                    self.cancel_exit(kind, side)
                    self.assertEqual(self.exit_orders()[-1].status, OrderStatus.CANCEL_PENDING)
                    self.pump()
                    expected = ('intraday_force_exit',) if kind == 'forced' else ()
                    self.assertEqual(self.engine.state.automatic.reasons, expected)
                    self.assertEqual(self.runtime._health_reason(self.engine), '')
                    self.pump((self.bar(),))
                    self.assertEqual(self.engine.state.automatic.reasons, expected)
                    self.assertEqual(self.engine.state.automatic.auto_paused, kind == 'forced')
                    self.assertEqual(self.engine.state.stopped, kind == 'forced')
                    self.assertNotIn('EXIT_UNKNOWN', [n.code for n in self.active_notices()])
                    self.assertEqual(len(self.exit_orders()), 1)
                    self.refresh()
                    self.pump()
                    self.assertEqual(self.engine.state.automatic.reasons, expected)
                    self.assertEqual(self.engine.state.automatic.auto_paused, kind == 'forced')
                    self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.CANCELED, OrderStatus.ACCEPTED])
                    self.assertLessEqual(self.max_working_exits, 1)
                    self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_stale_account_during_cancel(self):
        self.cancel_exit('stop', Side.BUY)
        self.clock.value += timedelta(seconds=30)
        self.pump()
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.CANCEL_PENDING])

    def test_owner_cancel_requires_reconciliation(self):
        case = self.case
        form, _ = case.normal('working')
        self.assertTrue(case.service.execute(case.command(UiAction.SUBMIT_MANUAL, manual_order=form)).accepted)
        self.refresh()
        mutation = ManualMutationForm(case.scope, 'owner-cancel', self.engine.state.orders[-1].order_id, confirmed=True)
        self.assertTrue(case.service.execute(case.command(UiAction.CANCEL_MANUAL, manual_mutation=mutation)).accepted)
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.CANCEL_PENDING)
        self.assertFalse(engine_preflight_facts(self.engine, 'future-alias', quote_source='SHIOAJI').reconciled)

    def test_lost_cancel(self):
        self.case.native.cancel_mode = 'TIMEOUT'
        self.cancel_exit('stop', Side.BUY)
        self.pump()
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.UNKNOWN])
        self.assertIn('EXIT_UNKNOWN', [n.code for n in self.active_notices()])
