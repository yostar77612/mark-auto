"""M12-C: a broker that fills partly, refuses, stays silent, answers late, repeats itself or goes away.

Some of these describe what the application does today and not what one would wish for; their names say so.
"""

import unittest
from datetime import date

import full_day_rehearsal as rehearsal
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_contracts import ManualBookForm
from quantlab.trading.domain.models import OrderStatus

DAY = rehearsal.TODAY
ENTRY = (46, 'Buy', 4, 20121)
EXIT = (290, 'Sell', 4, 20149)


class BrokerCase(unittest.TestCase):
    def setUp(self):
        self.app, self.path = rehearsal.installed(self), rehearsal.day_path()
        self.app.open_running(DAY, self.path)

    def hold_until_1335(self):
        """The morning long, with nothing arriving from 09:45 to 13:30; the next round at 13:35 sends its exit."""
        app = self.app
        app.run(DAY, self.path, 1, 60)
        app.silence(DAY, 60, 285)
        app.broker.quotes_down = False
        app.run(DAY, self.path, 285, 290)
        self.assertEqual(app.orders(), [ENTRY])

    def at(self, minute: int, second: int):
        """One trade and one round of every loop at 13:``minute``:``second``."""
        self.app.clock.value = rehearsal.taipei(DAY, 13, minute, second)
        self.app.tick(20150)
        self.app.cycle()

    def assert_flat_after_one_exit(self):
        app = self.app
        self.assertEqual(app.broker.requests, 3)  # the test order, the entry, one exit
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual([lot.quantity for lot in app.engine.state.positions if lot.quantity], [])


class FillTests(BrokerCase):
    def test_a_partly_filled_entry_is_stopped_out_for_no_more_than_it_filled(self):
        app, path = self.app, self.path
        app.run(DAY, path, 1, 45)
        app.broker.fill_quantity = 2
        app.run(DAY, path, 45, 47)
        app.broker.fill_quantity = None
        app.run(DAY, path, 47, 55)
        for index in range(55, 62):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))  # below the stop

        self.assertEqual(app.orders(), [ENTRY, (55, 'Sell', 2, 19899)])
        self.assert_flat_after_one_exit()

    def test_a_refused_entry_is_not_sent_again(self):
        app, path = self.app, self.path
        app.run(DAY, path, 1, 45)
        app.broker.place_mode = 'Failed'
        app.run(DAY, path, 45, 50)
        app.broker.place_mode = 'Submitted'
        app.run(DAY, path, 50, 205)

        # The refused morning long stays a single attempt; the afternoon short is taken and closed as usual.
        self.assertEqual(app.orders(), [ENTRY, (151, 'Sell', 4, 19954), (200, 'Buy', 4, 20155)])
        self.assertEqual(app.broker.requests, 4)
        self.assertEqual(app.broker.net(), 0)

    def test_an_exit_whose_reply_times_out_is_not_sent_again(self):
        app, path = self.app, self.path
        self.hold_until_1335()
        app.broker.place_mode = 'TIMEOUT'  # the broker keeps the order, the application only sees the timeout
        app.minute(DAY, 290, path[290])
        app.broker.place_mode = 'Submitted'
        app.broker.fill_working()
        app.run(DAY, path, 291, rehearsal.MINUTES)

        self.assertEqual(app.orders(), [ENTRY, EXIT])
        self.assert_flat_after_one_exit()
        self.assertIn('outcome_unknown', app.engine.state.issues)  # until the owner reconciles
        app.query()
        app.accepted(UiAction.AUTO_RECONCILE)
        self.assertNotIn('outcome_unknown', app.engine.state.issues)
        self.assertEqual(app.broker.requests, 3)

    def test_an_exit_filled_late_is_the_only_one(self):
        self.hold_until_1335()
        self.app.broker.hold = True
        self.at(35, 0)
        self.at(35, 20)
        self.assertEqual(self.app.broker.net(), 4)
        self.app.broker.hold = False
        self.app.broker.fill_working()
        for minute, second in ((35, 25), (36, 10), (37, 0)):
            self.at(minute, second)

        self.assertEqual(self.app.orders(), [ENTRY, EXIT])
        self.assert_flat_after_one_exit()

    def test_an_exit_filled_while_it_is_being_cancelled_is_not_replaced(self):
        self.hold_until_1335()
        self.app.broker.hold = self.app.broker.fill_on_cancel = True
        for minute, second in ((35, 0), (35, 31), (35, 45), (36, 30), (37, 30)):
            self.at(minute, second)

        self.assertEqual(self.app.orders(), [ENTRY, EXIT])
        self.assert_flat_after_one_exit()

    def test_a_cancel_with_no_answer_does_not_lead_to_a_second_exit(self):
        app = self.app
        self.hold_until_1335()
        app.broker.hold, app.broker.cancel_mode = True, 'TIMEOUT'
        for minute, second in ((35, 0), (35, 31), (36, 10), (37, 0)):
            self.at(minute, second)
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 4)
        self.assertIn('outcome_unknown', app.automatic().reasons)

        app.broker.hold = False
        app.broker.fill_working()  # the first order fills after all
        self.at(37, 30)
        self.at(38, 30)
        self.assert_flat_after_one_exit()

    def test_an_order_the_broker_cannot_report_on_after_a_lost_cancel_is_not_replaced(self):
        app = self.app
        self.hold_until_1335()
        app.broker.hold, app.broker.cancel_mode = True, 'TIMEOUT'
        self.at(35, 0)
        self.at(35, 31)  # the cancel gets no answer
        working = app.broker.arrived[-1][-1]
        working.status.status = 'Inactive'  # and the broker cannot say what became of the order either
        for minute, second in ((36, 10), (37, 0), (38, 0)):
            self.at(minute, second)

        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 4)
        self.assertEqual([order.status for order in app.engine.state.orders if order.plan.exit_lot_id], [OrderStatus.UNKNOWN])
        self.assertIn('order_result_unknown', app.automatic().reasons)

        working.status.status, app.broker.hold = 'Submitted', False
        app.broker.fill_working()  # it was working all along
        self.at(38, 30)
        self.at(39, 0)
        self.assert_flat_after_one_exit()


class RepeatedReportTests(BrokerCase):
    def test_a_trade_listed_twice_changes_nothing(self):
        app, path = self.app, self.path
        app.run(DAY, path, 1, 50)
        listed = app.broker.list_trades
        app.broker.list_trades = lambda: listed() + [listed()[-1]]
        self.hold_rest_and_exit()

        self.assertEqual(app.orders(), [ENTRY, EXIT])
        self.assert_flat_after_one_exit()

    def hold_rest_and_exit(self):
        app = self.app
        app.run(DAY, self.path, 50, 60)
        app.silence(DAY, 60, 285)
        app.broker.quotes_down = False
        app.run(DAY, self.path, 285, 293)

    def test_a_duplicated_fill_in_one_trade_stops_every_order_until_it_is_gone(self):
        app, path = self.app, self.path
        app.run(DAY, path, 1, 50)
        deals = app.broker.arrived[-1][-1].status.deals
        deals.append(deals[-1])
        self.hold_rest_and_exit()
        self.assertEqual(app.orders(), [ENTRY])  # not even the 13:35 exit: the report is not believed
        self.assertEqual(app.broker.requests, 2)
        self.assertIn('manual_account_observation_required', app.automatic().reasons)

        deals.pop()
        app.run(DAY, path, 293, rehearsal.MINUTES)
        self.assertEqual(app.orders(), [ENTRY, (293, 'Sell', 4, 20149)])
        self.assert_flat_after_one_exit()


class LostConnectionTests(BrokerCase):
    def test_after_the_broker_drops_the_session_nothing_reconnects_and_the_stop_does_not_run(self):
        app, path = self.app, self.path
        app.run(DAY, path, 1, 50)

        def logins():
            return sum(1 for call in app.broker._seen if call[0] == 'login')

        before = logins()
        app.broker.callbacks['down']()
        for index in range(50, 70):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))  # below the stop, and it stays there

        state = app.state()
        self.assertFalse(app.bundle.manual_runtime.adapter.connected)
        self.assertEqual(logins(), before)
        self.assertIn('capability_missing', state.manual.reasons)
        self.assertIn('capability_missing', state.automatic.reasons)
        self.assertEqual(state.automatic.state, 'PAUSED_WAITING_RESUME')
        self.assertEqual(app.orders(), [ENTRY])
        self.assertEqual(app.broker.requests, 2)
        self.assertEqual(app.broker.net(), 4)

        app.restart(rehearsal.minute_start(DAY, 70))  # the owner opens the application again, which logs in again
        for index in range(70, 76):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))

        self.assertEqual(logins(), before + 1)
        self.assertEqual(app.orders(), [ENTRY, (70, 'Sell', 4, 19899)])  # the stop, once, without a resume
        self.assert_flat_after_one_exit()


class NeverReceivedTests(BrokerCase):
    def test_an_entry_the_broker_never_received_still_blocks_the_next_day_with_no_way_to_settle_it(self):
        app, path = self.app, self.path
        app.run(DAY, path, 1, 45)
        app.broker.lose_request = TimeoutError('rehearsal: no reply')
        app.run(DAY, path, 45, rehearsal.MINUTES)
        app.close_of_day(DAY)
        self.assertEqual(app.broker.requests, 2)
        self.assertEqual([order.status for order in app.engine.state.orders][-1], OrderStatus.UNKNOWN)

        day = date(2026, 10, 27)
        app.restart(rehearsal.taipei(day, 8, 30))
        app.before_open(day)
        app.run(day, path, 0, 16)
        app.query()
        self.assertEqual(app.do(UiAction.AUTO_RECONCILE).code, 'manual_account_observation_required')
        app.query()
        book = ManualBookForm(app.state().manual.scope, app.engine.state.manual_books[0].capital, True)
        self.assertEqual(app.do(UiAction.RESUME, manual_book=book).code, 'outcome_unknown')
        app.query()
        app.do(UiAction.CHECK_PREFLIGHT)
        self.assertEqual(app.do(UiAction.AUTO_RESUME).code, 'preflight_permission')
        app.query()
        view = app.accepted(UiAction.PREPARE_AUTOMATIC).preparation
        self.assertIn(('orders', 'FAIL', 'order_result_unknown'), [(item.key, item.state, item.code) for item in view.items])
        self.assertEqual((view.ready, view.stuck_exits), (False, ()))  # shown, with nothing the owner could confirm
        app.run(day, path, 16, 205)

        self.assertEqual(app.broker.requests, 2)  # never sent a second time
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual([lot.quantity for lot in app.engine.state.positions if lot.quantity], [])
        self.assertIn('outcome_unknown', app.engine.state.issues)
        self.assertIn('order_result_unknown', app.automatic().reasons)

    def test_an_exit_the_broker_never_received_leaves_the_position_and_is_listed_for_the_owner(self):
        app, path = self.app, self.path
        self.hold_until_1335()
        app.broker.lose_request = TimeoutError('rehearsal: no reply')
        app.run(DAY, path, 290, rehearsal.MINUTES)
        app.close_of_day(DAY)
        self.assertEqual(app.broker.requests, 3)

        day = date(2026, 10, 27)
        app.restart(rehearsal.taipei(day, 8, 30))
        app.before_open(day)
        app.run(day, path, 0, 16)
        app.query()
        self.assertEqual(app.do(UiAction.AUTO_RECONCILE).code, 'manual_account_observation_required')
        app.query()
        view = app.accepted(UiAction.PREPARE_AUTOMATIC).preparation
        lost = [order for order in app.engine.state.orders if order.plan.exit_lot_id]
        self.assertEqual([order.status for order in lost], [OrderStatus.UNKNOWN])
        self.assertEqual([(row.instrument_id, row.trade_date) for row in view.stuck_exits], [('TMF:202611', DAY)])
        self.assertEqual([row.key for row in view.stuck_exits], [lost[0].key])
        self.assertFalse(view.ready)
        app.run(day, path, 16, 205)

        self.assertEqual(app.broker.requests, 3)  # the position is still held and nothing is sent again
        self.assertEqual(app.broker.net(), 4)
        self.assertEqual([lot.quantity for lot in app.engine.state.positions if lot.quantity], [4])


if __name__ == '__main__':
    unittest.main()
