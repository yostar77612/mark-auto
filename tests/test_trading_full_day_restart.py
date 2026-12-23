"""M12-C: the computer is switched off every evening and the application is opened again before each open."""

import unittest
from datetime import date

import full_day_rehearsal as rehearsal
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import OrderStatus

DAYS = (rehearsal.TODAY, date(2026, 10, 27), date(2026, 10, 28))  # 10/26 is a holiday
OPEN_OUTCOME = (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING)


def assert_nothing_is_left(case, app):
    state = app.engine.state
    case.assertEqual(app.broker.net(), 0)
    case.assertEqual([lot.quantity for lot in state.positions if lot.quantity], [])
    case.assertEqual([order.status for order in state.orders if order.status in OPEN_OUTCOME], [])
    case.assertNotIn('state_conflict', (*state.issues, *app.automatic().reasons))


class RestartEveryMorningTests(unittest.TestCase):
    def setUp(self):
        self.app, self.path = rehearsal.installed(self), rehearsal.day_path()

    def three_days(self, *, baseline):
        app, path = self.app, self.path
        for day in DAYS:
            with self.subTest(day=day):
                app.restart(rehearsal.taipei(day, 8, 30))
                first = app.open_after_restart(day, path, baseline=baseline)  # every step must be accepted
                app.run(day, path, first, 60)  # the morning signal, whether or not it can be taken
                app.silence(day, 60, 285)
                app.broker.quotes_down = False
                app.run(day, path, 285, rehearsal.MINUTES)  # the forced exit of whatever is held
                assert_nothing_is_left(self, app)

    def test_three_days_leave_nothing_stuck(self):
        self.three_days(baseline=False)

    def test_three_days_leave_nothing_else_stuck_when_the_previous_close_is_supplied(self):
        self.three_days(baseline=True)


class RestartWithAPositionOpenTests(unittest.TestCase):
    def setUp(self):
        """Left running overnight, then restarted at 09:36 while the morning long is open."""
        self.app, self.path = rehearsal.installed(self), rehearsal.day_path()
        app = self.app
        app.open_running(DAYS[0], self.path)
        app.run(DAYS[0], self.path, 1, 50)
        self.assertEqual(app.broker.net(), 4)
        app.restart(rehearsal.minute_start(DAYS[0], 51))
        app.minute(DAYS[0], 51, self.path[51])
        app.query()
        app.do(UiAction.AUTO_RECONCILE)
        app.resume_manual()

    def test_it_is_still_closed_once_and_the_next_morning_can_be_resumed(self):
        app, path, day = self.app, self.path, DAYS[0]
        app.run(day, path, 52, 60)
        app.silence(day, 60, 285)
        app.broker.quotes_down = False
        app.run(day, path, 285, rehearsal.MINUTES)
        self.assertEqual([order[:3] for order in app.orders()], [(46, 'Buy', 4), (290, 'Sell', 4)])
        assert_nothing_is_left(self, app)

        day = DAYS[1]
        app.restart(rehearsal.taipei(day, 8, 30))
        app.before_open(day)
        app.run(day, path, 0, 16)
        app.previous_close_verified(day)
        app.resume_manual()
        app.diagnostic()
        app.query()
        app.accepted(UiAction.AUTO_RECONCILE)  # nobody resumed after yesterday's restart, so the owner reconciles first
        app.resume()
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)

    def test_automatic_execution_can_be_resumed_while_it_is_still_open(self):
        self.app.diagnostic()  # the new login's test order; without it automatic execution cannot be resumed
        self.app.resume()
        self.assertFalse(self.app.automatic().auto_paused, self.app.automatic().reasons)


if __name__ == '__main__':
    unittest.main()
