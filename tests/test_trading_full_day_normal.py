"""M12-C: a whole day session on the real engine threads; an ordinary day and the expiring contract's last day."""

import unittest

import full_day_rehearsal as rehearsal

DAY, SETTLEMENT = rehearsal.TODAY, rehearsal.SETTLEMENT_DAY
FORCED_EXIT, SETTLEMENT_FORCED_EXIT = 290, 275  # 13:35, and 13:20 because that contract closes at 13:30


class NormalDayTests(unittest.TestCase):
    def test_orders_match_the_research_model_one_by_one_and_the_day_ends_flat(self):
        app, path = rehearsal.installed(self), rehearsal.day_path()
        app.open_running(DAY, path)
        app.run(DAY, path, 1, FORCED_EXIT)
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
        app.run(DAY, path, FORCED_EXIT, rehearsal.MINUTES)

        expected = rehearsal.model_orders(DAY, path)
        self.assertEqual(len(expected), 4)  # two trades of two different legs
        self.assertEqual(app.orders(), expected)
        self.assertEqual(app.broker.requests, 1 + len(expected))  # the one-lot test order of yesterday, and no other
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual([lot.quantity for lot in app.engine.state.positions if lot.quantity], [])
        automatic = [order for order in app.engine.state.orders if order.plan.strategy_id.startswith('strategy-')]
        self.assertEqual([order.status.value for order in automatic], ['FILLED'] * len(expected))
        self.assertEqual(app.automatic().reasons, ('intraday_force_exit',))

    def test_settlement_day_opens_nothing_and_uses_the_early_close(self):
        app, path = rehearsal.installed(self, on=rehearsal.date(2026, 11, 16)), rehearsal.day_path()
        self.assertTrue(rehearsal.model_orders(SETTLEMENT, path, settlement=True))  # the day does have signals
        app.open_running(SETTLEMENT, path)
        app.run(SETTLEMENT, path, 1, SETTLEMENT_FORCED_EXIT)
        self.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
        app.minute(SETTLEMENT, SETTLEMENT_FORCED_EXIT, path[SETTLEMENT_FORCED_EXIT])
        self.assertEqual(app.automatic().reasons, ('intraday_force_exit',))
        app.run(SETTLEMENT, path, SETTLEMENT_FORCED_EXIT + 1, 285)  # to the 13:30 close of that contract

        self.assertEqual(app.orders(), [])
        self.assertEqual(app.broker.requests, 1)
        self.assertEqual(app.engine.state.strategies[0].recent_signal, 'strategy_settlement_day')


if __name__ == '__main__':
    unittest.main()
