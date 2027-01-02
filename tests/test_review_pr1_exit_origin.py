"""Simulation regressions for corrections and late conflicting fills."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.application import automatic
from quantlab.trading.application.execution import is_program_exit
from quantlab.trading.application.ledger_correction_evidence import (
    ExternalTerminalOrder,
    LotReduction,
    ObservedClaim,
    PriceSource,
    ReductionEvidence,
    owner_price,
)
from quantlab.trading.application.ledger_correction_state import reduce_correction
from quantlab.trading.application.ledger_correction_survey import CorrectionDecision
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus, Side
from quantlab.trading.runtime.notice_exits import remaining


class ExitOriginTests(ReviewSimHarness):
    def _step(self, when, bid):
        self.step_time(when, bid=D(bid), ask=D(bid + 1), tolerate_error=True)
        self.pump()

    def _correct(self, lot, status):
        spec = self.case.spec
        direction = 'Buy' if lot.direction is Side.BUY else 'Sell'
        self.case.native.list_positions = lambda *a, **kw: [SimpleNamespace(code='TMFL6', direction=direction, quantity=2, price=25000)]
        price = D(25005)
        claims = ()
        if status:
            side = Side.SELL if lot.direction is Side.BUY else Side.BUY
            quantity = 2 if status is OrderStatus.FILLED else 4
            external = ExternalTerminalOrder('external', lot.account_ref, lot.instrument_id, side, spec.unit, quantity, 2, status, price, ())
            claims = (ObservedClaim(lot.lot_id, external, price, price),)
        evidence = ReductionEvidence(spec, (LotReduction(lot.lot_id, 2),), claims)
        declared = None if claims else owner_price(evidence, price, PriceSource.DECLARED)
        automatic.pause_automatic(self.engine, 'owner_ledger_correction')
        state = self.engine.state
        decision = CorrectionDecision(evidence, lot.account_ref, state.version, self.clock.now(), declared)
        corrected = reduce_correction(self.engine, state, decision, calendar_for_instrument(self.engine.calendar, spec))
        with self.engine.lock:
            self.engine._persist('ledger_correction', corrected)

    def test_partial_correction_waits_for_actual_trigger_after_restart(self):
        for side in (Side.BUY, Side.SELL):
            for status in (None, OrderStatus.FILLED, OrderStatus.CANCELED):
                for forced in (False, True):
                    with self.subTest(side=side, status=status, forced=forced):
                        self.setUp()
                        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                        _, lot = self.open_and_fill(side=side, contracts=4, intraday=forced)
                        now = self.clock.now().replace(hour=9, minute=5)
                        self._step(now, 25000)
                        self._correct(lot, status)
                        before = self.placed()
                        self.clock.value = now + timedelta(seconds=5)
                        self.restart_engine(reconcile=False)
                        self.step_time(now + timedelta(seconds=40), bid=D(25000), ask=D(25001))
                        automatic.reconcile_automatic(self.engine)
                        self.pump()
                        self.assertEqual(self.placed(), before)
                        state = self.engine.state
                        self.assertEqual(remaining(state, state.positions[0]), '2/4')
                        self.assertFalse(automatic._today_program_exits(state, lot.lot_id))
                        self.assertFalse([n.code for n in self.active_notices() if n.code.startswith('EXIT_')])
                        trigger = now.replace(hour=13, minute=35) if forced else now + timedelta(minutes=1)
                        self._step(trigger, 25000 if forced else (24965 if side is Side.BUY else 25034))
                        self.assertEqual(self.placed(), before + 1)
                        order = self.exit_orders()[-1]
                        self.assertEqual(order.plan.quantity, 2)
                        self.assertTrue(order.key.startswith('forced-exit:' if forced else 'exit:'))

    def test_signal_after_declared_correction_is_still_a_program_exit(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=4)
        self._correct(lot, None)
        self.refresh()
        automatic.reconcile_automatic(self.engine)
        automatic.resume_automatic(self.engine)
        self.at(9, 2)
        with patch('quantlab.trading.application.coordinator.exit_signal', return_value=True):
            automatic.on_completed_bars(self.engine, (self.bar(),))
        orders = automatic._today_program_exits(self.engine.state, lot.lot_id)
        self.assertEqual(len(orders), 1)
        self.assertTrue(orders[0].key.startswith('auto:'))
        self.assertEqual(orders[0].plan.quantity, 2)

    def test_unknown_nonprogram_order_keeps_generic_order_warning(self):
        _, lot = self.open_and_fill()
        self._step(self.clock.now().replace(minute=5), 24965)
        row = replace(self.exit_orders()[-1], key='unknown', status=OrderStatus.UNKNOWN)
        state = replace(self.engine.state, orders=self.engine.state.orders[:-1] + (row,))
        self.assertEqual(self.notice_reader._entries(state)[0], (lot.instrument_id,))
        self.assertNotIn((lot.instrument_id, 'EXIT_UNKNOWN'), self.notice_reader._exits(self.engine, state)[0])

    def test_unrecognized_terminal_rows_do_not_start_retries_or_notices(self):
        _, lot = self.open_and_fill()
        self._step(self.clock.now().replace(minute=5), 24965)
        order = self.exit_orders()[-1]
        self._step(self.clock.now() + timedelta(seconds=40), 25000)
        auto = f'auto:{lot.strategy_id}:{lot.strategy_version}:{lot.instrument_id}:1m'
        for key in ('owner-correction:observed:x', 'unknown', f'exit:{lot.lot_id}:unknown', f'{auto}:invalid:exit:{lot.lot_id}'):
            for status in (OrderStatus.CANCELED, OrderStatus.REJECTED):
                with self.subTest(key=key, status=status):
                    rows = tuple(replace(order, order_id=str(i), key=key.replace('invalid', f'invalid{i}'), status=status) for i in range(3))
                    state = replace(self.engine.state, orders=self.engine.state.orders[:-1] + rows)
                    self.assertFalse(automatic._today_program_exits(state, lot.lot_id))
                    self.assertEqual(self.notice_reader._watch.of(self.engine, state, lot), '')

    def test_night_session_stop_retries_count_toward_rejection_limit(self):
        _, lot = self.open_and_fill()
        start = self.clock.now().replace(minute=5)
        self.case.native.place_mode = 'Failed'
        for seconds in (0, 30, 60):
            self._step(start + timedelta(seconds=seconds), 24965)
        rejected = self.exit_orders(lot.lot_id)
        self.assertEqual([o.status for o in rejected], [OrderStatus.REJECTED] * 3)
        self.case.native.place_mode = 'Submitted'
        for seconds in (90, 359, 360, 390):
            self._step(start + timedelta(seconds=seconds), 24965)
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 3 if seconds < 360 else 4)
        self.assertEqual(self.max_working_exits, 1)

        # The automatic calendar only submits during DAY. Replay the same keys
        # with decisions on the preceding evening of their trading day.
        state = self.engine.state
        shift = timedelta(hours=12)
        night = tuple(
            replace(o, plan=replace(o.plan, decision_at=o.plan.decision_at - shift, deadline=o.plan.deadline - shift))
            for o in rejected
        )
        self.clock.value = night[-1].plan.decision_at
        self.assertNotEqual(self.clock.now().date(), state.trading_day)
        history = replace(state, orders=tuple(o for o in state.orders if not o.plan.reduce_only) + night)
        self.assertEqual(self.notice_reader._watch.of(self.engine, history, lot), 'EXIT_REJECTED')
        self.assertTrue(all(is_program_exit(history, o) for o in night))

    def test_failed_then_filled_with_working_retry(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=2)
        start = self.clock.now().replace(hour=13, minute=35)
        self._step(start, 25000)
        old = self.case.native.trades[-1]
        old.status.status = 'Failed'
        for seconds in (5, 30, 35):
            self._step(start + timedelta(seconds=seconds), 25000)
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.REJECTED, OrderStatus.ACCEPTED])
        self.assertFalse([n for n in self.active_notices() if n.code == 'EXIT_UNKNOWN'])
        before = self.placed(), self.cancels()
        self.case.native.fill(old, 2, D(25000))
        for seconds in (46, 100, 196):
            self._step(start + timedelta(seconds=seconds), 25000)
            self.assertEqual(self.manual_runtime_stub.error, 'reconciliation_required')
            self.assertEqual((self.placed(), self.cancels()), before)
            self.assertEqual(len(self.broker_working_exits()), 1)
            self.assertIn(('EXIT_UNKNOWN', 'URGENT', lot.instrument_id), [(n.code, n.level, n.subject) for n in self.active_notices()])
