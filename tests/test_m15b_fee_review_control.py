"""Control: the same clock rollback without any fee change."""

import unittest

from quantlab.trading.application.registry import initialize
from test_m15b_fee_lifecycle import FeeHarness, taipei
from test_m15b_fee_review_clock import MON, TUE, WED, show


class Control(unittest.TestCase):
    def test_a0_rollback_without_any_fee_change(self):
        initialize()
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        h.seal_day(MON)
        h.confirm_next_day(TUE)
        h.seal_day(TUE)
        h.clock.value = taipei(MON, 15, 0)
        h.start()
        show('A0 restart with earlier clock', h)
        h.clock.value = taipei(WED, 9, 30)
        h.start()
        show('A0 restart after correction', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
