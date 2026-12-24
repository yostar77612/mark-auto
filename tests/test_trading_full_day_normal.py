"""M12-C: a whole day session on the real engine threads; an ordinary day, a settlement day and a short session."""

import unittest
from datetime import date, time
from unittest.mock import patch

import full_day_rehearsal as rehearsal
from quantlab.trading.domain import automatic_calendar

DAY, SETTLEMENT = rehearsal.TODAY, rehearsal.SETTLEMENT_DAY
FORCED_EXIT, SETTLEMENT_FORCED_EXIT = 290, 275  # 13:35, and 13:20 because that contract closes at 13:30
SHORT_FORCED_EXIT = 95  # 10:20, ten minutes before a 10:30 close
# The morning long, closed by its 95 bar limit; the afternoon short, closed by its stop.
EXPECTED = [(46, 'Buy', 4, 20121), (141, 'Sell', 4, 20119), (151, 'Sell', 4, 19954), (200, 'Buy', 4, 20155)]


class NormalDayTests(unittest.TestCase):
    def test_orders_match_the_research_model_one_by_one_and_the_day_ends_flat(self):
        app, path = rehearsal.installed(self), rehearsal.day_path()
        app.open_running(DAY, path)
        app.run(DAY, path, 1, FORCED_EXIT)
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
        app.run(DAY, path, FORCED_EXIT, rehearsal.MINUTES)

        self.assertEqual(app.orders(), EXPECTED)
        self.assertEqual(rehearsal.model_orders(DAY, path), EXPECTED)  # and the research model says the same
        self.assertEqual(app.broker.requests, 1 + len(EXPECTED))  # the one-lot test order of yesterday, and no other
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual([lot.quantity for lot in app.engine.state.positions if lot.quantity], [])
        automatic = [order for order in app.engine.state.orders if order.plan.strategy_id.startswith('strategy-')]
        self.assertEqual([order.status.value for order in automatic], ['FILLED'] * len(EXPECTED))
        self.assertEqual(app.automatic().reasons, ('intraday_force_exit',))

    def test_settlement_day_opens_nothing_and_uses_the_early_close(self):
        app, path = rehearsal.installed(self, on=date(2026, 11, 16)), rehearsal.day_path()
        self.assertTrue(rehearsal.model_orders(SETTLEMENT, path, settlement=True))  # the day does have signals
        app.close_of_day(date(2026, 11, 17))
        app.open_running(SETTLEMENT, path)
        app.run(SETTLEMENT, path, 1, SETTLEMENT_FORCED_EXIT)
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
        app.minute(SETTLEMENT, SETTLEMENT_FORCED_EXIT, path[SETTLEMENT_FORCED_EXIT])
        self.assertEqual(app.automatic().reasons, ('intraday_force_exit',))
        app.run(SETTLEMENT, path, SETTLEMENT_FORCED_EXIT + 1, 285)  # to the 13:30 close of that contract

        self.assertEqual(app.orders(), [])
        self.assertEqual(app.broker.requests, 1)
        self.assertEqual(app.engine.state.strategies[0].recent_signal, 'strategy_settlement_day')


class ShortSessionTests(unittest.TestCase):
    def test_a_position_held_on_a_short_session_is_closed_by_that_days_hours(self):
        """The product hours only close an expiring contract early, where nothing can be bought, so another short day is
        rehearsed by moving the ordinary futures close to 10:30."""
        cached = (automatic_calendar.calendar_for_instrument, automatic_calendar.automatic_day_calendar)

        def forget():
            for calendar in cached:
                calendar.cache_clear()

        forget()
        self.addCleanup(forget)  # cleanups run last in, first out: after the application is closed and the hours restored
        hours = patch.object(automatic_calendar, 'TMF_CLOSE', time(10, 30))
        hours.start()
        self.addCleanup(hours.stop)
        app, path = rehearsal.installed(self), rehearsal.day_path()
        app.open_running(DAY, path)
        app.run(DAY, path, 1, SHORT_FORCED_EXIT)
        self.assertEqual(app.orders(), [(46, 'Buy', 4, 20121)])
        app.run(DAY, path, SHORT_FORCED_EXIT, SHORT_FORCED_EXIT + 10)  # to the 10:30 close

        self.assertEqual(app.orders(), [(46, 'Buy', 4, 20121), (SHORT_FORCED_EXIT, 'Sell', 4, 20119)])
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)
        self.assertIn('intraday_force_exit', app.automatic().reasons)


if __name__ == '__main__':
    unittest.main()
