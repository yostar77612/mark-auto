from datetime import timedelta
from decimal import Decimal as D
from itertools import product
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

import test_review_pr1_transient as transient
from test_review_pr1_s1 import ReviewSimHarness, cursor

from quantlab.trading.application import automatic
from quantlab.trading.domain.models import OrderStatus, Side
from quantlab.trading.domain.validation import DomainError


class Crash(BaseException):
    pass


class UnknownRuleTests(ReviewSimHarness):
    def scenario(self, path, side, mode, restart):
        self.root = Path(mkdtemp(dir=self._dir.name))
        self.setup_sim(use_ledger=True)
        forced = path == 'forced'
        entry = path == 'entry'
        if entry:
            self.deploy(intraday=True, side=side)
            automatic.resume_automatic(self.engine)
        elif path == 'daily':
            transient.TransientExitTests.daily_exit(self, side)
        else:
            self.open_and_fill(intraday=forced, side=side)
        self.at(13 if forced else 9, 35 if forced else 1 if entry else 5)
        start = self.clock.now()
        bid = D(24965 if side is Side.BUY else 25035)
        if not entry:
            self.set_quote(self.case.spec.instrument_id, bid, bid + 1, bid)
        native = self.case.native
        bars = (self.bar(),) if entry else ()
        place = native.place_order

        def crash(*args, **kwargs):
            place(*args, **kwargs)
            raise Crash

        if mode == 'crash':
            with patch.object(native, 'place_order', crash), self.assertRaises(Crash):
                self.pump(bars)
        else:
            native.place_mode = 'PendingSubmit' if mode == 'restart' else mode
            self.pump(bars)
        trade = native.trades[-1]
        native.place_mode = 'Submitted'
        counts = self.placed(), self.cancels()
        if mode == 'PendingSubmit':
            self.clock.value = start + timedelta(seconds=11)
            self.refresh(tolerate_error=True)
            self.pump()
            self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        numbered_at_submit = bool(self.engine.state.orders[-1].broker_ref)
        if forced:
            self.assertEqual(numbered_at_submit, mode not in ('TIMEOUT', 'crash'))
        if restart:
            self.restart_engine(reconcile=False)
        trade.status.status = 'Submitted'
        bid += -10 if side is Side.BUY else 10
        start = start.replace(hour=13, minute=35) if entry else start

        def step(seconds):
            self.step_time(start + timedelta(seconds=seconds), bid=bid, ask=bid + 1, last=bid, tolerate_error=True)
            self.pump()

        step(31)
        step(32)
        allowed = mode == 'Submitted' or (forced and numbered_at_submit)
        if not allowed:
            self.assertEqual((self.placed(), self.cancels()), counts)
            if restart:
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.ACCEPTED)
                self.restart_engine(reconcile=False)
                step(63)
                self.assertEqual((self.placed(), self.cancels()), counts)
            automatic.reconcile_automatic(self.engine)
            if restart:
                self.restart_engine(reconcile=False)
            step(65)
            step(66)
        self.assertEqual(self.cancels(), counts[1] + 1)
        self.assertEqual(self.placed(), counts[0] + (not entry))

    def test_unknown_until_owner_reconciles(self):
        for path, side, restart in product(('stop', 'forced', 'daily', 'entry'), Side, (False, True)):
            for mode in ('PendingSubmit', 'TIMEOUT', 'crash', 'Submitted', 'restart') if restart else ('PendingSubmit', 'TIMEOUT'):
                with self.subTest(path=path, side=side, restart=restart, mode=mode):
                    self.scenario(path, side, mode, restart)

    def test_zero_fill_pending_after_acceptance(self):
        self.setup_sim()
        self.open_and_fill()
        self.at(9, 5)
        self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
        self.pump()
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.ACCEPTED)
        self.case.native.trades[-1].status.status = 'PendingSubmit'
        self.refresh(tolerate_error=True)
        self.assertEqual(self.exit_orders()[-1].status, OrderStatus.UNKNOWN)

    def test_replacement_acceptance_does_not_leave_a_duplicate_event(self):
        transient.TransientExitTests.cancel_exit(self, 'stop', Side.BUY)
        self.refresh()
        self.pump()
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.CANCELED, OrderStatus.ACCEPTED])
        account = self.exit_orders()[-1].plan.account_ref
        self.assertEqual(cursor(self.engine, account), self.case.adapter.account_sequences[account])

    def test_unsent_rejection_beside_timeout(self):
        self.setup_sim(stock=True)
        self.open_and_fill(stock=False)
        self.deploy(stock=True, name='other')
        self.at(9, 2)
        self.case.native.place_mode = 'TIMEOUT'
        self.pump((self.bar(stock=True),))
        self.case.native.place_mode = 'Submitted'
        for second in (0, 31):
            self.at(9, 5, second, tolerate_error=True)
            self.set_quote(self.case.spec.instrument_id, D(24965), D(24966))
            with patch.object(self.gateway, 'submit', side_effect=DomainError('broker_rejected')):
                self.pump()
        self.assertIn('outcome_unknown', self.engine.state.issues)
        self.assertEqual([o.status for o in self.exit_orders()], [OrderStatus.REJECTED] * 2)
