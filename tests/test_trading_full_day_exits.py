"""M12-C: exits that meet a missing quote or a killed application, judged by what reached the fake broker."""

import unittest

import full_day_rehearsal as rehearsal
from test_ds18_engine import CrashAfterForceClaim, InjectedCrash
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import OrderStatus

DAY = rehearsal.TODAY
ENTRY = (46, 'Buy', 4, 20121)


class ForcedExitTests(unittest.TestCase):
    def setUp(self):
        """The morning long is still held at 13:30: nothing reached the application from 09:45, so its own exit is not due."""
        self.app, self.path = rehearsal.installed(self), rehearsal.day_path()
        self.app.open_running(DAY, self.path)
        self.app.run(DAY, self.path, 1, 60)
        self.app.silence(DAY, 60, 285)
        self.app.run(DAY, self.path, 285, 290)  # trades again, still no quote
        self.assertEqual(self.app.orders(), [ENTRY])
        self.assertEqual(self.app.broker.net(), 4)

    def restart_and_reconcile(self):
        self.app.restart(rehearsal.minute_start(DAY, 291))
        self.app.minute(DAY, 291, self.path[291])
        self.sent_before_reconcile = self.app.broker.requests
        self.app.query()
        self.app.do(UiAction.AUTO_RECONCILE)

    def exit_orders(self):
        return [order for order in self.app.engine.state.orders if order.plan.exit_lot_id]

    def test_no_quote_at_the_forced_exit_and_one_order_once_it_returns(self):
        app, path = self.app, self.path
        app.run(DAY, path, 290, 292)
        self.assertEqual(app.broker.requests, 2)  # the test order and the entry: nothing is sent without a price
        app.broker.quotes_down = False
        app.run(DAY, path, 292, rehearsal.MINUTES)
        self.assertEqual(app.orders(), [ENTRY, (292, 'Sell', 4, 20149)])
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)

    def test_killed_between_the_claim_and_the_order_the_exit_follows_reconciliation_once(self):
        app, path = self.app, self.path
        app.broker.quotes_down = False
        app.engine.journal = CrashAfterForceClaim(app.engine.journal)
        app.minute(DAY, 290, path[290])
        self.assertIsInstance(app.gates['trade'].death, InjectedCrash)
        self.assertEqual(app.broker.requests, 2)

        self.restart_and_reconcile()
        self.assertEqual(self.sent_before_reconcile, 2)  # the claim alone proves nothing, so nothing is sent on it
        app.run(DAY, path, 292, rehearsal.MINUTES)
        self.assertEqual(app.orders(), [ENTRY, (292, 'Sell', 4, 20149)])
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)

    def test_killed_after_the_order_reached_the_broker_it_is_recognised_and_not_sent_again(self):
        app, path = self.app, self.path
        app.broker.quotes_down = False
        app.broker.before_reply = InjectedCrash()
        app.minute(DAY, 290, path[290])
        self.assertIsInstance(app.gates['trade'].death, InjectedCrash)

        self.restart_and_reconcile()
        app.run(DAY, path, 292, rehearsal.MINUTES)
        self.assertEqual(app.orders(), [ENTRY, (290, 'Sell', 4, 20149)])
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual([order.status for order in self.exit_orders()], [OrderStatus.FILLED])

    def test_killed_with_no_reply_and_no_trace_at_the_broker_it_stays_unknown_and_is_not_sent_again(self):
        app, path = self.app, self.path
        app.broker.quotes_down = False
        app.broker.lose_request = InjectedCrash()
        app.minute(DAY, 290, path[290])
        self.assertIsInstance(app.gates['trade'].death, InjectedCrash)
        self.assertEqual(app.broker.requests, 3)

        self.restart_and_reconcile()
        app.run(DAY, path, 292, rehearsal.MINUTES)
        app.do(UiAction.AUTO_RECONCILE)
        app.minute(DAY, rehearsal.MINUTES - 1, path[-1])
        self.assertEqual(app.broker.requests, 3)  # not one more, although the position is still held
        self.assertEqual(app.broker.net(), 4)
        self.assertEqual([order.status for order in self.exit_orders()], [OrderStatus.UNKNOWN])
        self.assertIn('order_result_unknown', app.automatic().reasons)


if __name__ == '__main__':
    unittest.main()
