"""D5 end to end: a change saved before the ledger is loaded must keep the earlier closes valid after activation."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import unittest

from quantlab.trading.application.registry import initialize
from test_m15b_fee_lifecycle import FeeHarness, taipei
from test_m15b_fee_review import restart_unconnected
from test_m15b_fee_review_clock import MON, TUE, WED, show


class R2Attack5(unittest.TestCase):
    def test_e1_unloaded_change_then_two_more_days(self):
        initialize()
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        h.seal_day(MON)
        h.clock.value = taipei(TUE, 8, 0)
        owner = restart_unconnected(h)
        view = owner.snapshot()
        receipt = h._exec_sinopac(replace(view.settings, tmf_fee_per_contract=D('25'), api_key_expires_on=date(2027, 12, 31)))
        view = owner.snapshot()
        print('E1 save', receipt.accepted, receipt.code, view.pending_fees and view.pending_fees.effective_day.isoformat())
        h.start()
        h.confirm_next_day(TUE)
        h.seal_day(TUE)
        h.confirm_next_day(WED)
        show('E1 Wednesday', h)
        h.start()
        show('E1 after restart', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
