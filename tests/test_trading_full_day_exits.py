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
        self.reconciled = self.app.do(UiAction.AUTO_RECONCILE)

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

    def test_restarted_at_1334_without_quotes_it_exits_once_when_they_return_at_1337(self):
        app, path = self.app, self.path
        app.restart(app.clock.value)  # 13:34, and no quote has been seen by the new run
        app.run(DAY, path, 290, 292)
        self.assertEqual(app.broker.requests, 2)
        app.broker.quotes_down = False
        app.query()
        app.do(UiAction.AUTO_RECONCILE)
        app.run(DAY, path, 292, rehearsal.MINUTES)
        self.assertEqual(app.orders(), [ENTRY, (292, 'Sell', 4, 20149)])
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)

    def test_quotes_that_return_at_1344_are_too_late_and_the_position_is_shown_overdue(self):
        app, path = self.app, self.path
        app.run(DAY, path, 290, 299)
        app.broker.quotes_down = False
        app.run(DAY, path, 299, rehearsal.MINUTES)  # 13:44, after the last time an exit may be sent
        app.close_of_day(DAY)
        app.clock.value = rehearsal.taipei(DAY, 13, 46)
        app.cycle()
        self.assertEqual(app.orders(), [ENTRY])
        self.assertEqual(app.broker.requests, 2)
        self.assertEqual(app.broker.net(), 4)
        self.assertIn('automatic_overdue_position', app.automatic().reasons)

    def test_a_refused_exit_is_tried_again_no_sooner_than_thirty_seconds_later(self):
        app = self.app
        app.broker.quotes_down = False
        app.broker.place_mode = 'Failed'  # the broker refuses every order
        for minute, second in ((35, 0), (35, 10), (35, 20), (35, 29), (35, 30), (35, 45), (35, 59), (36, 0), (36, 20), (36, 30)):
            app.clock.value = rehearsal.taipei(DAY, 13, minute, second)
            if (minute, second) == (36, 30):
                app.broker.place_mode = 'Submitted'
            app.tick(20150)
            app.cycle()
        sent = [when.astimezone(rehearsal.TAIPEI).strftime('%H:%M:%S') for when, action, *_ in app.broker.arrived if action == 'Sell']
        self.assertEqual(sent, ['13:35:00', '13:35:30', '13:36:00', '13:36:30'])
        self.assertEqual(app.broker.requests, 2 + len(sent))
        self.assertEqual(app.broker.net(), 0)

    def kill_after_the_claim(self):
        self.app.broker.quotes_down = False
        self.app.engine.journal = CrashAfterForceClaim(self.app.engine.journal)
        self.app.minute(DAY, 290, self.path[290])
        self.assertIsInstance(self.app.gates['trade'].death, InjectedCrash)

    def assert_nothing_more_is_sent(self):
        app = self.app
        with self.assertLogs('quantlab.trading.runtime.manual_trading', 'WARNING') as logged:
            self.restart_and_reconcile()
            app.run(DAY, self.path, 292, rehearsal.MINUTES)
            app.query()
            app.do(UiAction.AUTO_RECONCILE)
            app.minute(DAY, rehearsal.MINUTES - 1, self.path[-1])
            self.assertEqual(app.broker.requests, 2)  # the test order and the entry: no exit is added to what happened elsewhere
            self.assertEqual(app.orders(), [ENTRY])
        # The account report itself is refused, so the claim is never weighed against it.
        self.assertIn('Broker facts refused: reconciliation_required', logged.output[0])
        self.assertFalse(self.reconciled.accepted, self.reconciled)

    def test_a_claimed_exit_is_not_sent_while_the_broker_lists_another_order_on_that_side(self):
        self.kill_after_the_claim()
        self.app.broker.order_from_elsewhere('Sell', 4)  # still working, so the position itself is unchanged
        self.assert_nothing_more_is_sent()
        self.assertEqual(self.app.broker.net(), 4)

    def test_a_claimed_exit_is_not_sent_while_the_position_at_the_broker_differs(self):
        self.kill_after_the_claim()
        self.app.broker.elsewhere = -2  # two contracts were closed outside the application
        self.assert_nothing_more_is_sent()
        self.assertEqual(self.app.broker.net(), 2)

    def test_killed_between_the_claim_and_the_order_the_exit_follows_reconciliation_once(self):
        app, path = self.app, self.path
        self.kill_after_the_claim()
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
