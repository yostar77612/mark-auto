"""PR 1 round-4 acceptance tests: owner-submitted exit isolation and forced-exit accepted->Failed retries."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import shutil
import unittest
from unittest.mock import patch

from test_review_pr1_s1 import ReviewSimHarness

from desktop_app.features.trading.notice_feed import entry_text
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application import automatic, automatic_state
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.exit_history import ExitHistory
from quantlab.trading.application.manual_contracts import ManualMutationForm, ManualOrderForm
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus, Side


class _CrashAfterOrderReceipt(BaseException):
    """Simulated crash between order receipt persistence and manual request completion."""


class OwnerExitAndForcedLateRejectTests(ReviewSimHarness):
    """Regression and acceptance tests for review round 4 items 1 and 2 (long, short, and restart)."""

    def _session_time(self, hour: int, minute: int, second: int = 0):
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        return session.opens_at.replace(hour=hour, minute=minute, second=second)

    def _safe_quote(self, side: Side) -> tuple[D, D]:
        """Quote safely away from both long stop (~24975) and short stop (~25025)."""
        return (D('25010'), D('25011')) if side is Side.BUY else (D('24989'), D('24990'))

    def _stop_quote(self, side: Side) -> tuple[D, D]:
        """Quote clearly past the lot stop (long stop ~24975, short stop ~25025)."""
        return (D('24965'), D('24966')) if side is Side.BUY else (D('25034'), D('25035'))

    def _step_and_pump(self, moment, *, bid: D, ask: D, last: D | None = None, tolerate_error: bool = True):
        self.step_time(moment, bid=bid, ask=ask, last=bid if last is None else last, tolerate_error=tolerate_error)
        self.pump()

    def _submit_owner_exit(self, lot, *, request_id: str, mode: str):
        exit_side = Side.SELL if lot.direction is Side.BUY else Side.BUY
        quote = self.engine.quotes[lot.instrument_id]
        price = quote.bid if exit_side is Side.SELL else quote.ask
        form = ManualOrderForm(
            self.case.scope,
            request_id,
            lot.instrument_id,
            exit_side,
            lot.quantity,
            price,
            price,
            exit_lot_id=lot.lot_id,
        )
        preview = self.case.service.execute(self.case.command(UiAction.PREVIEW_MANUAL, manual_order=form))
        self.assertTrue(preview.accepted, preview)
        previous_mode = self.case.native.place_mode
        self.case.native.place_mode = mode
        try:
            return self.case.service.execute(
                self.case.command(UiAction.SUBMIT_MANUAL, manual_order=replace(form, confirmed=True, preview_id=preview.reference))
            )
        finally:
            self.case.native.place_mode = previous_mode

    def _open_ledger_with_baseline_reader(self, ledger_path):
        """Open a copy of the ledger with baseline replay_ends() restore to prove downgrade compatibility."""
        copy_path = self.root / f'downgrade-{ledger_path.stem}-{self.engine.state.version}.sqlite'
        shutil.copy2(ledger_path, copy_path)
        ledger = Ledger(copy_path, 'downgrade-check', datetime.now(timezone.utc))
        try:
            with patch.object(ExitHistory, 'restore', lambda _self, journal: journal.replay_ends()):
                reopened = TradingEngine(
                    ledger,
                    self.clock,
                    self.engine.calendar,
                    self.engine.catalog,
                    self.engine.gateways,
                    configuration=self.engine.configuration,
                    ownership_clock=lambda: datetime.now(timezone.utc),
                    fees=self.engine.fees,
                    source_profile=self.engine.profile,
                    historical_bars=dict(self.engine.history),
                )
            return reopened.state
        finally:
            ledger.close()

    # ---- Item 1: owner-submitted exit orders

    def test_item1_owner_exit_rejected_immediately_never_resends_or_counts_and_stop_works_after_restart(self):
        for side in (Side.BUY, Side.SELL):
            with self.subTest(side=side.value):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(side=side, contracts=4, stop_fraction=D('.001'))
                safe_bid, safe_ask = self._safe_quote(side)
                t0 = self._session_time(9, 5)
                self._step_and_pump(t0, bid=safe_bid, ask=safe_ask)
                self.look_notices()

                # Three consecutive owner exit submissions rejected immediately by the broker.
                for idx in range(3):
                    moment = t0 + timedelta(seconds=idx * 40)
                    self._step_and_pump(moment, bid=safe_bid, ask=safe_ask)
                    receipt = self._submit_owner_exit(lot, request_id=f'owner-imm-{side.value.lower()}-{idx}', mode='Failed')
                    self.assertFalse(receipt.accepted)
                    self.assertEqual(receipt.code, 'broker_rejected')
                    for sec in range(5, 40, 5):
                        self._step_and_pump(moment + timedelta(seconds=sec), bid=safe_bid, ask=safe_ask)

                exits = self.exit_orders(lot.lot_id)
                self.assertEqual(len(exits), 3, exits)
                self.assertFalse(any(o.key.startswith(('exit:', 'exit-retry:')) for o in exits))
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 4)
                self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                active = {n.code for n in self.active_notices()}
                self.assertNotIn('EXIT_REJECTED', active)
                self.assertNotIn('EXIT_UNSENT', active)

                # Restart in the middle: owner's rejected orders must still not trigger any program resend or exit_rejected.
                t_restart = t0 + timedelta(seconds=130)
                self.clock.value = t_restart
                self.restart_engine(reconcile=True)
                for sec in range(5, 70, 5):
                    self._step_and_pump(t_restart + timedelta(seconds=sec), bid=safe_bid, ask=safe_ask)
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 3)
                self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                active = {n.code for n in self.active_notices()}
                self.assertNotIn('EXIT_REJECTED', active)
                self.assertNotIn('EXIT_UNSENT', active)

                # Program's own stop trigger must still fire afterwards and close the lot cleanly.
                stop_bid, stop_ask = self._stop_quote(side)
                t_stop = t_restart + timedelta(seconds=75)
                self._step_and_pump(t_stop, bid=stop_bid, ask=stop_ask)
                exits = self.exit_orders(lot.lot_id)
                self.assertEqual(len(exits), 4, exits)
                program_exit = exits[-1]
                self.assertTrue(program_exit.key.startswith('exit:'), program_exit.key)
                self.assertEqual(program_exit.status, OrderStatus.ACCEPTED)
                self.assertEqual(program_exit.plan.quantity, 4)

                fill_price = stop_bid if side is Side.BUY else stop_ask
                self.case.native.fill(self.case.native.trades[-1], 4, fill_price)
                self._step_and_pump(t_stop + timedelta(seconds=2), bid=stop_bid, ask=stop_ask)
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
                self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
                self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                self.assertLessEqual(self.max_working_exits, 1)
                self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_item1_owner_exit_pending_submit_then_failed_with_restart_never_resends_and_stop_works(self):
        for side in (Side.BUY, Side.SELL):
            for restart_before_failed in (False, True):
                with self.subTest(side=side.value, restart_before_failed=restart_before_failed):
                    self.setUp()
                    self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                    _, lot = self.open_and_fill(side=side, contracts=4, stop_fraction=D('.001'))
                    safe_bid, safe_ask = self._safe_quote(side)
                    t0 = self._session_time(9, 5)
                    self._step_and_pump(t0, bid=safe_bid, ask=safe_ask)
                    self.look_notices()

                    receipt = self._submit_owner_exit(
                        lot,
                        request_id=f'owner-pend-{side.value.lower()}-{int(restart_before_failed)}',
                        mode='PendingSubmit',
                    )
                    self.assertTrue(receipt.accepted, receipt)
                    owner_trade = self.case.native.trades[-1]

                    if restart_before_failed:
                        self.clock.value = t0 + timedelta(seconds=1)
                        self.restart_engine(reconcile=False)
                        owner_trade.status.status = 'Failed'
                        for sec in range(2, 120, 5):
                            self._step_and_pump(t0 + timedelta(seconds=sec), bid=safe_bid, ask=safe_ask)
                    else:
                        self._step_and_pump(t0 + timedelta(seconds=1), bid=safe_bid, ask=safe_ask)
                        owner_trade.status.status = 'Failed'
                        for sec in range(2, 60, 5):
                            self._step_and_pump(t0 + timedelta(seconds=sec), bid=safe_bid, ask=safe_ask)
                        self.clock.value = t0 + timedelta(seconds=62)
                        self.restart_engine(reconcile=True)
                        for sec in range(65, 125, 5):
                            self._step_and_pump(t0 + timedelta(seconds=sec), bid=safe_bid, ask=safe_ask)

                    exits = self.exit_orders(lot.lot_id)
                    self.assertEqual(len(exits), 1, exits)
                    self.assertEqual(exits[0].status, OrderStatus.REJECTED)
                    self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 4)
                    self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                    active = {n.code for n in self.active_notices()}
                    self.assertNotIn('EXIT_REJECTED', active)
                    self.assertNotIn('EXIT_UNSENT', active)

                    # Program's own stop still triggers afterwards.
                    stop_bid, stop_ask = self._stop_quote(side)
                    t_stop = t0 + timedelta(seconds=130)
                    self._step_and_pump(t_stop, bid=stop_bid, ask=stop_ask)
                    exits = self.exit_orders(lot.lot_id)
                    self.assertEqual(len(exits), 2, exits)
                    self.assertTrue(exits[-1].key.startswith('exit:'), exits[-1].key)
                    self.assertEqual(exits[-1].status, OrderStatus.ACCEPTED)
                    fill_price = stop_bid if side is Side.BUY else stop_ask
                    self.case.native.fill(self.case.native.trades[-1], 4, fill_price)
                    self._step_and_pump(t_stop + timedelta(seconds=2), bid=stop_bid, ask=stop_ask)
                    self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
                    self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
                    self.assertLessEqual(self.max_working_exits, 1)

    def test_item1_owner_rejected_exits_never_advance_program_streak_across_restart(self):
        for side in (Side.BUY, Side.SELL):
            with self.subTest(side=side.value):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(side=side, contracts=2, stop_fraction=D('.001'))
                safe_bid, safe_ask = self._safe_quote(side)
                stop_bid, stop_ask = self._stop_quote(side)
                t0 = self._session_time(9, 5)
                self._step_and_pump(t0, bid=safe_bid, ask=safe_ask)
                self.look_notices()

                # Two owner rejections before any stop trigger.
                for idx in range(2):
                    self._submit_owner_exit(lot, request_id=f'owner-pre-{side.value.lower()}-{idx}', mode='Failed')
                    self._step_and_pump(t0 + timedelta(seconds=5 + idx * 5), bid=safe_bid, ask=safe_ask)

                # Stop triggers: program exit #1 and #2 rejected -> streak is 2, not 4.
                t_stop = t0 + timedelta(seconds=20)
                self.case.native.place_mode = 'Failed'
                self._step_and_pump(t_stop, bid=stop_bid, ask=stop_ask)
                self._step_and_pump(t_stop + timedelta(seconds=30), bid=stop_bid, ask=stop_ask)
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 4)
                self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                self.assertNotIn('EXIT_REJECTED', {n.code for n in self.active_notices()})

                # Owner tries one more rejected exit at +40s -> still program streak 2!
                self._step_and_pump(t_stop + timedelta(seconds=40), bid=stop_bid, ask=stop_ask)
                self._submit_owner_exit(lot, request_id=f'owner-mid-{side.value.lower()}', mode='Failed')
                self._step_and_pump(t_stop + timedelta(seconds=42), bid=stop_bid, ask=stop_ask)
                self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                self.assertNotIn('EXIT_REJECTED', {n.code for n in self.active_notices()})

                # Restart in the middle at +45s, then 3rd program rejection at +60s raises exit_rejected + urgent notice.
                self.clock.value = t_stop + timedelta(seconds=45)
                self.restart_engine(reconcile=True)
                self.case.native.place_mode = 'Failed'
                self._step_and_pump(t_stop + timedelta(seconds=50), bid=stop_bid, ask=stop_ask)
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 5)
                self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)

                self._step_and_pump(t_stop + timedelta(seconds=60), bid=stop_bid, ask=stop_ask)
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 6)
                self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
                rejected_notices = [n for n in self.active_notices() if n.code == 'EXIT_REJECTED']
                self.assertEqual(len(rejected_notices), 1)
                self.assertEqual((rejected_notices[0].level, rejected_notices[0].position), ('URGENT', 'YES'))

    def test_item1_rejected_owner_amend_keeps_program_reprice_and_unlinked_owner_submit_stays_owner(self):
        # Subtest A: a rejected AMEND on a program exit must NOT make the program abandon repricing its own stop order.
        with self.subTest('rejected_amend_keeps_program_reprice'):
            self.setUp()
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(side=Side.BUY, contracts=1, stop_fraction=D('.001'))
            t0 = self._session_time(9, 5)
            self._step_and_pump(t0, bid=D('24970'), ask=D('24971'))
            prog = self.exit_orders(lot.lot_id)[-1]
            self.assertEqual(prog.status, OrderStatus.ACCEPTED)

            # Owner tries an illegal AMEND (wrong price != bid -> refused and recorded as AMEND REJECTED).
            bad_amend = ManualMutationForm(self.case.scope, 'owner-bad-amend', prog.order_id, price=D('24971'), confirmed=True)
            receipt = self.case.service.execute(self.case.command(UiAction.AMEND_MANUAL, manual_mutation=bad_amend))
            self.assertFalse(receipt.accepted)
            self.assertTrue(any(r.operation == 'AMEND' and r.order_id == prog.order_id and r.status == 'REJECTED' for r in self.engine.state.manual_requests))

            # 30s later, bid worsens to 24960 -> program MUST still cancel and resend!
            self._step_and_pump(t0 + timedelta(seconds=30), bid=D('24960'), ask=D('24961'))
            self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.CANCEL_PENDING)
            self._step_and_pump(t0 + timedelta(seconds=31), bid=D('24960'), ask=D('24961'))
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
            self.assertEqual(self.exit_orders(lot.lot_id)[-1].plan.limit_price, D('24960'))

        # Subtest B: owner submit crashes before manual_request_accepted (order_id='' on ManualRequest) -> still owner's order.
        with self.subTest('unlinked_owner_submit_after_crash'):
            self.setUp()
            self.setup_sim(futures_capital=D('95000'), use_ledger=True)
            _, lot = self.open_and_fill(side=Side.BUY, contracts=1, stop_fraction=D('.001'))
            t0 = self._session_time(9, 5)
            self._step_and_pump(t0, bid=D('25010'), ask=D('25011'))
            real_append = self._ledger.append

            def crash_on_accept(kind, *args, **kwargs):
                if kind.startswith('manual_request_accepted'):
                    raise _CrashAfterOrderReceipt('simulated crash')
                return real_append(kind, *args, **kwargs)

            self._ledger.append = crash_on_accept
            try:
                with self.assertRaises(_CrashAfterOrderReceipt):
                    self._submit_owner_exit(lot, request_id='owner-crash-submit', mode='Submitted')
            finally:
                self._ledger.append = real_append

            # Before restart, ManualRequest still has order_id='' and request_id == order.key.
            owner_order = self.exit_orders(lot.lot_id)[-1]
            self.assertTrue(automatic._is_owner_submitted(self.engine.state, owner_order))
            self.assertTrue(automatic._is_owner_exit_order(self.engine.state, owner_order))

            # Restart and worsen price (still above stop): program must NEVER cancel or resend the owner's order.
            cancels_before = self.cancels()
            self.clock.value = t0 + timedelta(seconds=2)
            self.restart_engine(reconcile=False)
            for sec in range(5, 95, 5):
                self._step_and_pump(t0 + timedelta(seconds=sec), bid=D('24990'), ask=D('24991'))
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
            self.assertEqual(self.cancels(), cancels_before)

    # ---- Item 2: forced exit accepted then Failed

    def test_item2_forced_exit_accepted_then_failed_retries_every_30s_escalates_and_ledger_downgrade_opens(self):
        for side in (Side.BUY, Side.SELL):
            with self.subTest(side=side.value):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(intraday=True, side=side, contracts=2, stop_fraction=D('.001'))
                start = self._session_time(13, 35, 0)
                self.look_notices()
                self.case.native.place_mode = 'Submitted'
                noticed_at_third = False
                urgent_notice = None

                for sec in range(0, 8 * 60 + 10, 5):
                    # Any accepted forced exit turns Failed before the next account query.
                    for trade in self.case.native.trades:
                        if getattr(trade.order, 'octype', '') == 'Cover' and trade.status.status == 'Submitted':
                            trade.status.status = 'Failed'
                    self._step_and_pump(start + timedelta(seconds=sec), bid=D('24999'), ask=D('25000'))
                    exits = self.exit_orders(lot.lot_id)
                    rejected_count = sum(o.status is OrderStatus.REJECTED for o in exits)
                    if rejected_count < 3:
                        self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)
                        self.assertNotIn('EXIT_REJECTED', {n.code for n in self.active_notices()})
                    elif rejected_count == 3 and not noticed_at_third:
                        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
                        found = [n for n in self.active_notices() if n.code == 'EXIT_REJECTED']
                        if found:
                            noticed_at_third = True
                            urgent_notice = found[0]

                exits = self.exit_orders(lot.lot_id)
                offsets = [int((o.plan.decision_at - start).total_seconds()) for o in exits]
                self.assertEqual(offsets, list(range(0, 8 * 60 + 1, 30)), offsets)
                self.assertEqual(len(exits), 17)
                self.assertTrue(noticed_at_third)
                self.assertIsNotNone(urgent_notice)
                self.assertEqual((urgent_notice.level, urgent_notice.position), ('URGENT', 'YES'))
                self.assertIn(lot.instrument_id, urgent_notice.subject)
                self.assertIn(str(lot.quantity), urgent_notice.subject)
                self.assertIn('請到券商端確認並處理', entry_text(urgent_notice))
                self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 2)
                self.assertLessEqual(self.max_working_exits, 1)
                self.assertLessEqual(self.max_broker_working_exits, 1)

                # Ledger written by the new code must still open in the unchanged product with matching state.
                backup_path = self.root / f'item2-downgrade-{side.value.lower()}.sqlite'
                self._ledger.backup(backup_path)
                downgraded = self._open_ledger_with_baseline_reader(backup_path)
                self.assertEqual(len(downgraded.orders), len(self.engine.state.orders))
                self.assertEqual(
                    [(p.lot_id, p.quantity, p.realized_pnl) for p in downgraded.positions],
                    [(p.lot_id, p.quantity, p.realized_pnl) for p in self.engine.state.positions],
                )
                self.assertEqual(downgraded.automatic.forced_attempts[-1].status, OrderStatus.REJECTED)

    def test_item2_forced_exit_accepted_then_failed_restart_in_the_middle_long_and_short(self):
        for side in (Side.BUY, Side.SELL):
            for point in ('before_failed', 'after_failed_before_retry', 'after_second_failed'):
                with self.subTest(side=side.value, point=point):
                    self.setUp()
                    self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                    _, lot = self.open_and_fill(intraday=True, side=side, contracts=2, stop_fraction=D('.001'))
                    start = self._session_time(13, 35, 0)
                    self.look_notices()
                    self.case.native.place_mode = 'Submitted'

                    # Attempt #1 at 13:35:00 -> accepted.
                    self._step_and_pump(start, bid=D('24999'), ask=D('25000'))
                    self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
                    self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.ACCEPTED)
                    first_trade = self.case.native.trades[-1]

                    if point == 'before_failed':
                        self.clock.value = start + timedelta(seconds=3)
                        self.restart_engine(reconcile=False)
                        first_trade.status.status = 'Failed'
                        self._step_and_pump(start + timedelta(seconds=5), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.REJECTED)
                        self._step_and_pump(start + timedelta(seconds=29), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
                        self._step_and_pump(start + timedelta(seconds=30), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
                        self.case.native.fill(self.case.native.trades[-1], 2, D('24999') if side is Side.BUY else D('25000'))
                        self._step_and_pump(start + timedelta(seconds=32), bid=D('24999'), ask=D('25000'))
                    elif point == 'after_failed_before_retry':
                        first_trade.status.status = 'Failed'
                        self._step_and_pump(start + timedelta(seconds=5), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(self.engine.state.automatic.forced_attempts[0].status, OrderStatus.REJECTED)
                        self.clock.value = start + timedelta(seconds=10)
                        self.restart_engine(reconcile=False)
                        self._step_and_pump(start + timedelta(seconds=15), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
                        self._step_and_pump(start + timedelta(seconds=30), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
                        self.case.native.fill(self.case.native.trades[-1], 2, D('24999') if side is Side.BUY else D('25000'))
                        self._step_and_pump(start + timedelta(seconds=32), bid=D('24999'), ask=D('25000'))
                    else:
                        first_trade.status.status = 'Failed'
                        self._step_and_pump(start + timedelta(seconds=5), bid=D('24999'), ask=D('25000'))
                        self._step_and_pump(start + timedelta(seconds=30), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
                        self.case.native.trades[-1].status.status = 'Failed'
                        self._step_and_pump(start + timedelta(seconds=35), bid=D('24999'), ask=D('25000'))
                        self.assertNotIn('exit_rejected', self.engine.state.automatic.reasons)

                        # Restart after 2nd accepted->Failed; 3rd must keep 30s cadence and escalate.
                        self.clock.value = start + timedelta(seconds=45)
                        self.restart_engine(reconcile=False)
                        self._step_and_pump(start + timedelta(seconds=50), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
                        self._step_and_pump(start + timedelta(seconds=60), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 3)
                        self.case.native.trades[-1].status.status = 'Failed'
                        self._step_and_pump(start + timedelta(seconds=65), bid=D('24999'), ask=D('25000'))
                        self.assertIn('exit_rejected', self.engine.state.automatic.reasons)
                        self.assertTrue(any(n.code == 'EXIT_REJECTED' for n in self.active_notices()))

                        # Attempt #4 at +90s succeeds and fills -> flat.
                        self._step_and_pump(start + timedelta(seconds=90), bid=D('24999'), ask=D('25000'))
                        self.assertEqual(len(self.exit_orders(lot.lot_id)), 4)
                        self.case.native.fill(self.case.native.trades[-1], 2, D('24999') if side is Side.BUY else D('25000'))
                        self._step_and_pump(start + timedelta(seconds=92), bid=D('24999'), ask=D('25000'))

                    self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
                    self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
                    self.assertLessEqual(self.max_working_exits, 1)
                    self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_item2_forced_exit_partial_fill_and_cancel_pending_then_failed_never_over_exits(self):
        for side in (Side.BUY, Side.SELL):
            with self.subTest(side=side.value):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(intraday=True, side=side, contracts=4, stop_fraction=D('.001'))
                start = self._session_time(13, 35, 0)
                fill_price = D('24999') if side is Side.BUY else D('25000')
                exit_side = Side.SELL if side is Side.BUY else Side.BUY
                self.case.native.place_mode = 'Submitted'

                # Attempt #1 for 4 contracts -> partially fills 1 -> remainder turns Failed.
                self._step_and_pump(start, bid=D('24999'), ask=D('25000'))
                trade1 = self.case.native.trades[-1]
                self.case.native.fill(trade1, 1, fill_price)
                self._step_and_pump(start + timedelta(seconds=5), bid=D('24999'), ask=D('25000'))
                self.assertEqual(self.engine.state.automatic.forced_attempts[0].status, OrderStatus.PARTIALLY_FILLED)
                trade1.status.status = 'Failed'
                self._step_and_pump(start + timedelta(seconds=10), bid=D('24999'), ask=D('25000'))
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.REJECTED)
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].filled, 1)

                # Must wait until +30s and send ONLY remaining 3 contracts.
                self._step_and_pump(start + timedelta(seconds=29), bid=D('24999'), ask=D('25000'))
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
                self._step_and_pump(start + timedelta(seconds=30), bid=D('24999'), ask=D('25000'))
                exits = self.exit_orders(lot.lot_id)
                self.assertEqual(len(exits), 2)
                self.assertEqual((exits[-1].plan.side, exits[-1].plan.quantity), (exit_side, 3))

                # Attempt #2 enters CANCEL_PENDING at +60s, broker fills 1 more and marks Failed -> retries only 2 contracts.
                trade2 = self.case.native.trades[-1]
                self.case.native.cancel_mode = 'Submitted'
                self._step_and_pump(start + timedelta(seconds=60), bid=D('24999'), ask=D('25000'))
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.CANCEL_PENDING)
                self.case.native.fill(trade2, 1, fill_price)
                trade2.status.status = 'Failed'
                self._step_and_pump(start + timedelta(seconds=61), bid=D('24999'), ask=D('25000'))
                exits = self.exit_orders(lot.lot_id)
                self.assertEqual(len(exits), 3)
                self.assertEqual((exits[-1].plan.side, exits[-1].plan.quantity), (exit_side, 2))

                # Fill remaining 2 -> total closed == 4, flat, never opposite side.
                self.case.native.fill(self.case.native.trades[-1], 2, fill_price)
                self._step_and_pump(start + timedelta(seconds=63), bid=D('24999'), ask=D('25000'))
                self.assertEqual(sum(o.filled for o in self.exit_orders(lot.lot_id)), 4)
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
                self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
                self.assertLessEqual(self.max_working_exits, 1)
                self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_item2_unknown_forced_exit_without_broker_ref_still_never_resends_even_when_failed(self):
        for side in (Side.BUY, Side.SELL):
            with self.subTest(side=side.value):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(intraday=True, side=side, contracts=1, stop_fraction=D('.001'))
                start = self._session_time(13, 35, 0)
                self.case.native.place_mode = 'TIMEOUT'
                self._step_and_pump(start, bid=D('24999'), ask=D('25000'))
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.UNKNOWN)
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].broker_ref, '')

                # Broker later reports that untagged/timed-out trade as Failed -> still NEVER auto-resent (before or after restart).
                self.case.native.place_mode = 'Submitted'
                self.case.native.trades[-1].status.status = 'Failed'
                for sec in (5, 35, 65):
                    self._step_and_pump(start + timedelta(seconds=sec), bid=D('24999'), ask=D('25000'))
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

                self.clock.value = start + timedelta(seconds=70)
                self.restart_engine(reconcile=False)
                for sec in (75, 105, 135):
                    self._step_and_pump(start + timedelta(seconds=sec), bid=D('24999'), ask=D('25000'))
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 1)
                self.assertLessEqual(self.max_working_exits, 1)

        # Pure state guard: unobserved ACCEPTED -> REJECTED remains refused.
        accepted = replace(
            automatic_state.AutomaticState(),
            forced_attempts=(automatic_state.ForcedAttempt('lot', 1, self.clock.now(), OrderStatus.ACCEPTED, 'ord-1'),),
        )
        self.assertIsNone(automatic_state.transition_force_attempt(accepted, 'lot', 1, OrderStatus.REJECTED, order_id='ord-1'))
        observed = automatic_state.transition_force_attempt(accepted, 'lot', 1, OrderStatus.REJECTED, order_id='ord-1', observed=True)
        self.assertIsNotNone(observed)
        self.assertEqual(observed.forced_attempts[0].status, OrderStatus.REJECTED)


if __name__ == '__main__':
    unittest.main()
