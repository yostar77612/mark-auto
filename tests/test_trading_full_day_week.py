"""M12-C: three complete trading days in a row, the application opened before each open and closed after the close.

Nothing stands in for the application here: every minute arrives, the close is observed by the application itself, and the
owner only does what the screen offers each morning.
"""

import unittest
from datetime import date

import full_day_rehearsal as rehearsal
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import OrderStatus

DAYS = (rehearsal.TODAY, date(2026, 10, 27), date(2026, 10, 28))  # 10/26 is a holiday
OPEN_OUTCOME = (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING)


class ThreeCompleteDaysTests(unittest.TestCase):
    def test_every_day_trades_as_the_model_does_and_leaves_nothing_behind(self):
        app, path = rehearsal.installed(self), rehearsal.day_path()
        app.close_of_day(rehearsal.YESTERDAY)
        for day in DAYS:
            with self.subTest(day=day):
                sent = len(app.orders())
                app.restart(rehearsal.taipei(day, 8, 30))
                app.before_open(day)
                app.run(day, path, 0, 16)  # the login's test order is only accepted from 09:00
                app.query()
                app.accepted(UiAction.AUTO_RECONCILE)
                app.resume_manual()
                app.diagnostic()
                app.resume()
                app.run(day, path, 16, rehearsal.MINUTES)
                app.close_of_day(day)

                self.assertEqual(app.orders()[sent:], rehearsal.model_orders(day, path))
                state = app.engine.state
                self.assertEqual(app.broker.net(), 0)
                self.assertEqual([lot.quantity for lot in state.positions if lot.quantity], [])
                self.assertEqual([order.status for order in state.orders if order.status in OPEN_OUTCOME], [])
                self.assertNotIn('state_conflict', (*state.issues, *app.automatic().reasons))


if __name__ == '__main__':
    unittest.main()
