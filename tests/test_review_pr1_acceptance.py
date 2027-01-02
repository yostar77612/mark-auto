"""Daily dispatch and contradictory reports in broker simulation."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic, daily_state
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus


class Acceptance(ReviewSimHarness):
    def test_failed_then_filled_before_retry_is_in_doubt(self):
        for intraday in (False, True):
            with self.subTest(intraday=intraday):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(contracts=2, intraday=intraday)
                start = self.clock.now().replace(hour=13 if intraday else 9, minute=35 if intraday else 5)
                self.step_time(start, bid=D(24965), ask=D(24966))
                self.pump()
                trade = self.case.native.trades[-1]
                trade.status.status = 'Failed'
                self.step_time(start + timedelta(seconds=5), bid=D(24965), ask=D(24966))
                self.pump()
                self.assertEqual(self.exit_orders()[-1].status, OrderStatus.REJECTED)
                self.clock.value = start + timedelta(seconds=10)
                self.case.native.fill(trade, 2, D(25000))
                for seconds in (11, 30, 35, 61, 100):
                    self.step_time(start + timedelta(seconds=seconds), bid=D(24965), ask=D(24966), tolerate_error=True)
                    self.pump()
                    self.assertEqual(len(self.exit_orders()), 1)
                    notices = self.active_notices()
                    self.assertIn(('EXIT_UNKNOWN', 'URGENT', lot.instrument_id), [(n.code, n.level, n.subject) for n in notices])
                    self.assertNotIn('EXIT_UNSENT', [n.code for n in notices])

    def test_ready_daily_exit_after_stop(self):
        for status in ('Failed', 'Cancelled'):
            with self.subTest(status=status):
                self.setup_sim()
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
                lot = self.engine.state.positions[-1]
                self.at(9, 5)
                self.set_quote(spec.instrument_id, D(24965), D(24966), D(24965))
                self.pump()
                self.assertEqual(len(self.exit_orders()), 1)
                self.case.native.trades[-1].status.status = status
                cached = self.engine.manual_observations[lot.account_ref]
                self.at(9, 5, 5 if status == 'Failed' else 30)
                if status == 'Cancelled':
                    self.engine.manual_observations[lot.account_ref] = cached
                    self.engine.manual_protective_observations[lot.account_ref] = cached
                save('EXIT', lot.lot_id)
                before = self.placed()
                self.pump()
                self.assertEqual(self.placed(), before)
                self.at(9, 5, 30 if status == 'Failed' else 31)
                self.pump()
                self.assertEqual(self.placed(), before + 1)
                self.assertTrue(self.exit_orders()[-1].key.startswith('exit-retry:'))
