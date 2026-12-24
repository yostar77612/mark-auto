"""M12-C: the computer is switched off every evening and the application is opened again before each open."""

import unittest
from datetime import date

import full_day_rehearsal as rehearsal
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_contracts import ManualBookForm
from quantlab.trading.domain.models import OrderStatus

DAYS = (rehearsal.TODAY, date(2026, 10, 27), date(2026, 10, 28))  # 10/26 is a holiday
OPEN_OUTCOME = (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING)
IN_AND_OUT = [(46, 'Buy', 4, 20121), (290, 'Sell', 4, 20149)]  # the morning long, left for the forced exit at 13:35


def rest_of_day_with_one_trade(app, day, path, first):
    """Nothing arrives from 09:45 to 13:30, so the day has one entry and it is still open at the 13:35 forced exit."""
    app.run(day, path, first, 60)
    app.silence(day, 60, 285)
    app.broker.quotes_down = False
    app.run(day, path, 285, rehearsal.MINUTES)


def assert_nothing_is_left(case, app):
    state = app.engine.state
    case.assertEqual(app.broker.net(), 0)
    case.assertEqual([lot.quantity for lot in state.positions if lot.quantity], [])
    case.assertEqual([order.status for order in state.orders if order.status in OPEN_OUTCOME], [])
    case.assertNotIn('state_conflict', (*state.issues, *app.automatic().reasons))


class RestartEveryMorningTests(unittest.TestCase):
    def setUp(self):
        self.app, self.path = rehearsal.installed(self), rehearsal.day_path()

    def test_three_days_leave_nothing_stuck(self):
        app, path = self.app, self.path
        for day in DAYS:
            with self.subTest(day=day):
                sent = len(app.orders())
                app.restart(rehearsal.taipei(day, 8, 30))
                first = app.open_after_restart(day, path)  # every step must be accepted
                rest_of_day_with_one_trade(app, day, path, first)
                self.assertIn('intraday_force_exit', app.automatic().reasons)
                app.close_of_day(day)
                self.assertEqual(app.orders()[sent:], IN_AND_OUT)
                assert_nothing_is_left(self, app)
        self.assertEqual(app.broker.requests, 1 + 3 * len(DAYS))  # yesterday's test order; per day a test order, in and out

    def test_closing_the_application_before_1345_costs_the_next_day(self):
        app, path = self.app, self.path
        first_day, lost_day, next_day = DAYS
        app.open_running(first_day, path)
        rest_of_day_with_one_trade(app, first_day, path, 1)  # the last round is at 13:44 and the application is closed

        app.restart(rehearsal.taipei(lost_day, 8, 30))
        app.before_open(lost_day)
        app.run(lost_day, path, 0, 16)
        app.query()
        self.assertEqual(app.do(UiAction.AUTO_RECONCILE).code, 'daily_close_unverified')
        app.query()
        book = ManualBookForm(app.state().manual.scope, app.engine.state.manual_books[0].capital, True)
        self.assertEqual(app.do(UiAction.RESUME, manual_book=book).code, 'account_daily_baseline_required')
        app.query()
        app.do(UiAction.CHECK_PREFLIGHT)
        refused = app.do(UiAction.AUTO_RESUME)
        self.assertEqual((refused.accepted, refused.code), (False, 'preflight_permission'))
        sent = app.broker.requests
        rest_of_day_with_one_trade(app, lost_day, path, 16)
        app.close_of_day(lost_day)  # open over the close this time
        self.assertEqual(app.broker.requests, sent)
        assert_nothing_is_left(self, app)

        sent = len(app.orders())
        app.restart(rehearsal.taipei(next_day, 8, 30))
        first = app.open_after_restart(next_day, path)
        rest_of_day_with_one_trade(app, next_day, path, first)
        app.close_of_day(next_day)
        self.assertEqual(app.orders()[sent:], IN_AND_OUT)
        assert_nothing_is_left(self, app)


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
        app.morning()

    def assert_exit_once_and_the_next_morning_resumes(self):
        app, path = self.app, self.path
        rest_of_day_with_one_trade(app, DAYS[0], path, 52)
        app.close_of_day(DAYS[0])
        self.assertEqual(app.orders(), IN_AND_OUT)
        assert_nothing_is_left(self, app)

        app.restart(rehearsal.taipei(DAYS[1], 8, 30))
        app.open_after_restart(DAYS[1], path)  # reconcile, test order and resume are all accepted
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)

    def test_it_is_still_closed_once_and_the_next_morning_can_be_resumed(self):
        self.assert_exit_once_and_the_next_morning_resumes()

    def test_left_stopped_after_the_restart_the_95_bar_exit_does_not_run_and_it_is_held_to_1335(self):
        app, path = self.app, self.path
        app.run(DAYS[0], path, 52, rehearsal.MINUTES)  # every minute arrives; running, it would have left at minute 141
        self.assertTrue(app.automatic().auto_paused)
        self.assertEqual(app.orders(), IN_AND_OUT)
        self.assertEqual(app.broker.requests, 3)

    def test_left_stopped_after_the_restart_the_protective_stop_still_runs(self):
        app = self.app
        for index in range(52, 56):
            app.minute(DAYS[0], index, (19900, 19910, 19890, 19900))  # below the stop of the morning long
        self.assertTrue(app.automatic().auto_paused)
        self.assertEqual(app.orders(), [(46, 'Buy', 4, 20121), (52, 'Sell', 4, 19899)])
        self.assertEqual(app.broker.requests, 3)

    def test_while_it_is_open_the_new_logins_test_order_is_refused_and_the_day_stays_stopped(self):
        """A safety rule, not a fault: the open position uses up the risk the one-lot test order would need."""
        app = self.app
        sent = app.broker.requests
        refused = app.test_order()
        self.assertEqual((refused.accepted, refused.code), (False, 'risk_rejected'))
        self.assertEqual(app.broker.requests, sent)
        app.query()
        view = app.accepted(UiAction.PREPARE_AUTOMATIC).preparation
        self.assertIn('preflight_permission_position', [item.code for item in view.items])
        self.assertFalse(view.ready)
        app.query()
        app.do(UiAction.CHECK_PREFLIGHT)
        resume = app.do(UiAction.AUTO_RESUME)
        self.assertEqual((resume.accepted, resume.code), (False, 'preflight_permission'))
        self.assert_exit_once_and_the_next_morning_resumes()


if __name__ == '__main__':
    unittest.main()
