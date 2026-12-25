"""M12-C: the application is started before the open, as on any morning after the computer was off."""

import unittest

import full_day_rehearsal as rehearsal

DAY = rehearsal.TODAY


class StartedBeforeTheOpenTests(unittest.TestCase):
    def test_a_restart_before_the_open_does_not_cost_the_day_its_trades(self):
        app, path = rehearsal.installed(self), rehearsal.day_path()
        app.restart(rehearsal.taipei(DAY, 8, 30))
        first = app.open_after_restart(DAY, path)  # running from 09:01, the first signal is at 09:30
        app.run(DAY, path, first, rehearsal.MINUTES)
        self.assertEqual(app.orders(), rehearsal.model_orders(DAY, path), app.engine.state.strategies[0].recent_signal)

    def test_a_new_ledger_created_before_the_open_is_not_in_conflict(self):
        app = rehearsal.Rehearsal(self, root=rehearsal.temporary_root(self), now=rehearsal.taipei(DAY, 8, 30))
        app.start()
        self.assertNotIn('state_conflict', app.engine.state.issues)


if __name__ == '__main__':
    unittest.main()
