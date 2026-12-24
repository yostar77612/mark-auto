"""M12-C: three complete trading days in a row, the application opened before each open and closed after the close.

Nothing stands in for the application here: it observes each close itself, and the owner only does what the screen offers
each morning. Two days run minute by minute like the research model; on the middle day nothing arrives from 09:45 to 13:30,
so its morning long is still open at the 13:35 forced exit.
"""

import unittest
from datetime import date

import full_day_rehearsal as rehearsal
from quantlab.trading.domain.models import OrderStatus

MODEL_DAY_1, GAP_DAY, MODEL_DAY_2 = rehearsal.TODAY, date(2026, 10, 27), date(2026, 10, 28)  # 10/26 is a holiday
OPEN_OUTCOME = (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING)


class ThreeCompleteDaysTests(unittest.TestCase):
    def test_every_day_trades_as_expected_and_leaves_nothing_behind(self):
        app, path = rehearsal.installed(self), rehearsal.day_path()
        for day in (MODEL_DAY_1, GAP_DAY, MODEL_DAY_2):
            with self.subTest(day=day):
                sent, requests = len(app.orders()), app.broker.requests
                app.restart(rehearsal.taipei(day, 8, 30))
                first = app.open_after_restart(day, path)  # the login's test order is only accepted from 09:00
                if day == GAP_DAY:
                    app.run(day, path, first, 60)
                    app.silence(day, 60, 285)
                    app.broker.quotes_down = False
                    app.run(day, path, 285, rehearsal.MINUTES)
                    expected = [(46, 'Buy', 4, 20121), (290, 'Sell', 4, 20149)]
                else:
                    app.run(day, path, first, rehearsal.MINUTES)
                    expected = rehearsal.model_orders(day, path)
                app.close_of_day(day)

                self.assertEqual(app.orders()[sent:], expected)
                self.assertEqual(app.broker.requests - requests, 1 + len(expected))  # the login's test order and these
                state = app.engine.state
                self.assertEqual(app.broker.net(), 0)
                self.assertEqual([lot.quantity for lot in state.positions if lot.quantity], [])
                self.assertEqual([order.status for order in state.orders if order.status in OPEN_OUTCOME], [])
                self.assertNotIn('state_conflict', (*state.issues, *app.automatic().reasons))


if __name__ == '__main__':
    unittest.main()
