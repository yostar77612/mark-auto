"""M12-C: a background thread meets an exception nobody expected. It keeps running, logs it, and the screen shows it.

The notification the design also asks for belongs to M12-B and is not checked here.
"""

from contextlib import ExitStack
from unittest.mock import patch
import unittest

import full_day_rehearsal as rehearsal
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.validation import DomainError

DAY = rehearsal.TODAY
LOGGER = 'quantlab.trading.runtime.server'


class UnexpectedExceptionTests(unittest.TestCase):
    def setUp(self):
        """The morning long is held and automatic execution runs."""
        self.app, self.path = rehearsal.installed(self), rehearsal.day_path()
        self.app.open_running(DAY, self.path)
        self.app.run(DAY, self.path, 1, 50)
        self.assertEqual(self.app.broker.net(), 4)

    def screen(self):
        state = self.app.state()
        return state.engine_state, state.automatic.state

    def assert_shown_as_stopped_and_nothing_more_is_sent(self):
        """The engine is latched from here on: no later round sends even a protective exit, and the screen has to say that."""
        app = self.app
        for index in range(51, 54):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))  # below the long's stop
        state = app.state()
        self.assertEqual(state.engine_state, 'STOPPED')
        self.assertNotEqual(state.automatic.state, 'RUNNING')
        self.assertIn('engine_fault', state.automatic.reasons)
        self.assertIn('engine_fault', state.manual.reasons)
        self.assertEqual([position.protection for position in state.positions], ['UNPROTECTED'])
        self.assertEqual(app.do(UiAction.AUTO_RESUME).code, 'engine_fault')
        self.assertEqual(app.broker.requests, 2)  # the test order and the entry
        self.assertEqual(app.broker.net(), 4)

    def assert_every_loop_still_runs(self):
        self.app.beat()
        self.app.query()
        self.app.trade()  # a dead thread fails here

    def test_market_display_fault_pauses_entries_and_leaves_the_stop_working(self):
        app = self.app
        app.feed.trading, app.feed.fault = True, KeyError('rehearsal')
        with self.assertLogs(LOGGER, 'ERROR') as logged:
            app.minute(DAY, 50, (20120, 20130, 20110, 20120))
            app.minute(DAY, 51, (19900, 19910, 19890, 19900))  # below the long's stop
        app.feed.fault = None

        self.assertIn('market poll failed with KeyError', logged.output[0])
        self.assertEqual(app.orders()[-1], (51, 'Sell', 4, 19899))
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual(app.broker.requests, 3)
        self.assertIn('automatic_market_gap', app.automatic().reasons)
        self.assertEqual(self.screen()[1], 'PAUSED_WAITING_RESUME')
        self.assert_every_loop_still_runs()

    def test_broker_query_fault_is_shown_and_retried_and_the_forced_exit_still_goes_out(self):
        app, path = self.app, self.path
        with patch.object(app.bundle, 'poll_ports', side_effect=KeyError('rehearsal')):
            with self.assertLogs(LOGGER, 'ERROR') as logged:
                app.run(DAY, path, 50, 53)
            self.assertIn('operation_failed', app.state().manual.reasons)
        app.run(DAY, path, 53, 56)
        self.assertNotIn('operation_failed', app.state().manual.reasons)  # asked again, and answered
        app.silence(DAY, 56, 285)
        app.broker.quotes_down = False
        app.run(DAY, path, 285, rehearsal.MINUTES)

        self.assertIn('broker query failed with KeyError', logged.output[0])
        self.assertEqual(app.orders(), [(46, 'Buy', 4, 20121), (290, 'Sell', 4, 20149)])
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual(app.broker.requests, 3)
        self.assert_every_loop_still_runs()

    def test_trading_cycle_fault_leaves_the_thread_running_and_the_screen_says_so(self):
        app, path = self.app, self.path
        self.assertEqual(self.screen(), ('RUNNING', 'RUNNING'))
        with patch.object(app.bundle, 'pump', side_effect=KeyError('rehearsal')), self.assertLogs(LOGGER, 'ERROR') as logged:
            app.run(DAY, path, 50, 51)
        self.assertIn('trading cycle failed with KeyError', logged.output[0])
        self.assert_every_loop_still_runs()
        app.run(DAY, path, 51, 53)
        self.assert_shown_as_stopped_and_nothing_more_is_sent()

    def test_heartbeat_fault_leaves_the_thread_running_and_the_screen_says_so(self):
        app = self.app
        self.assertEqual(self.screen(), ('RUNNING', 'RUNNING'))
        with patch.object(app.bundle, 'heartbeat', side_effect=KeyError('rehearsal')), self.assertLogs(LOGGER, 'ERROR') as logged:
            app.beat()
        self.assertIn('journal heartbeat failed with KeyError', logged.output[0])
        self.assert_every_loop_still_runs()
        self.assert_shown_as_stopped_and_nothing_more_is_sent()

    def test_expired_writer_recovers_and_only_the_protective_exit_runs(self):
        app = self.app
        journal = app.engine.journal
        before = journal.fence
        app.lease.seconds += 31
        app.beat()
        self.assertEqual(journal.fence.owner, before.owner)
        self.assertEqual(journal.fence.generation, before.generation + 1)
        self.assertFalse(app.engine.storage_failed)
        self.assertEqual(app.state().engine_state, 'WAITING_RECONCILIATION')
        self.assertTrue(app.engine.state.automatic.auto_paused)
        app.tick(19900)
        app.trade()
        self.assertEqual(app.broker.requests, 2)
        for index in range(51, 54):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))
        self.assert_every_loop_still_runs()
        self.assertTrue(app.engine.state.reconciled)
        self.assertTrue(app.engine.state.automatic.auto_paused)
        self.assertEqual(app.orders()[-1], (51, 'Sell', 4, 19899))
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)

    def test_a_fenced_writer_sends_nothing_and_shows_no_state_until_a_restart(self):
        app = self.app
        app.lease.seconds += 31  # no heartbeat and no write for longer than the 30 seconds the writers are leased for
        with ExitStack() as takeover:
            # The replacement runtime owns the control journals as well as the trading book.
            for journal in app.bundle.journals:
                other = rehearsal.Ledger(journal.path, journal.scope, app.engine.ownership_clock())
                takeover.callback(other.close)
            prior = app.engine.journal.replay_ends()
            with self.assertLogs(LOGGER, 'ERROR') as logged:
                app.beat()
            self.assertIn('journal heartbeat failed', logged.output[0])
            for index in range(51, 54):
                app.minute(DAY, index, (19900, 19910, 19890, 19900))  # below the long's stop

            self.assert_every_loop_still_runs()
            self.assertTrue(app.engine.storage_failed)
            with self.assertRaisesRegex(DomainError, 'journal_failed'):  # the screen is refused too
                app.state()
            self.assertEqual(app.broker.requests, 2)
            self.assertEqual(app.broker.net(), 4)

            self.assertEqual(app.engine.journal.replay_ends(), prior)
        app.restart(rehearsal.minute_start(DAY, 54))
        app.minute(DAY, 54, (19900, 19910, 19890, 19900))
        self.assertEqual(app.orders()[-1], (54, 'Sell', 4, 19899))
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)


if __name__ == '__main__':
    unittest.main()
