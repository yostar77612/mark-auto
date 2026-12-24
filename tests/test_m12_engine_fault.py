"""After an unexpected fault the engine sends nothing until a restart, and says so (M12-D). Offline double of the SDK."""

from dataclasses import replace
from unittest.mock import patch
import unittest

import test_manual_runtime_integration as built
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.views import snapshot
from quantlab.trading.domain.models import Environment
from quantlab.trading.runtime.protocol import Operation
from quantlab.trading.runtime.server import _coordinate, _heartbeat


class EngineFaultTests(unittest.TestCase):
    def setUp(self):
        self.host = built.ManualRuntimeIntegrationTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        self.host.ready()
        self.bundle, self.engine = self.host.bundle, self.host.bundle.engine
        state = self.engine.state
        self.engine._persist('fixture_running', replace(state, stopped=False, automatic=replace(state.automatic, auto_paused=False, reasons=())))

    def fault(self, name, loop):
        with patch.object(self.bundle, name, side_effect=KeyError('fixture')), self.assertLogs('quantlab.trading.runtime.server', 'ERROR'):
            loop(self.bundle, built.Rounds(lambda: None))

    def test_a_fault_of_either_loop_is_shown_as_stopped_with_its_remedy(self):
        for name, loop in (('pump', _coordinate), ('heartbeat', _heartbeat)):
            with self.subTest(name):
                self.engine.storage_failed = False
                before = self.host.state()
                self.assertEqual((before.engine_state, before.automatic.state), ('RUNNING', 'RUNNING'))
                journaled = self.engine.state
                self.fault(name, loop)
                state = self.host.state()
                self.assertEqual((state.engine_state, state.automatic.state), ('STOPPED', 'PAUSED_WAITING_RESUME'))
                self.assertEqual(state.automatic.reasons[0], 'engine_fault')
                self.assertIn(ERROR_TABLE['engine_fault'].explanation, state.issues)
                self.assertFalse(state.reconciliation_verified, 'no button may offer a resume')
                self.assertTrue(state.manual.halted)
                self.assertFalse(
                    state.manual.can_submit or state.manual.can_test or state.manual.can_prepare or state.manual.can_preview or state.manual.can_mutate
                )
                self.assertIn('engine_fault', state.manual.reasons)
                self.assertIs(self.engine.state, journaled, 'shown, never written')

    def test_every_automatic_command_names_the_restart(self):
        self.fault('pump', _coordinate)
        for action in (UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME, UiAction.PREPARE_AUTOMATIC):
            with self.subTest(action):
                command = UiCommand(action, self.host.state().version, environment=Environment.BROKER_SIMULATION)
                self.assertEqual(self.host.request(Operation.COMMAND, command).receipt.code, 'engine_fault')

    def test_a_closed_engine_stays_closed_and_a_position_is_not_called_protected(self):
        self.engine.storage_failed = True
        self.engine.state = replace(self.engine.state, engine_closed=True)
        self.assertEqual(snapshot(self.engine).engine_state, 'CLOSED')
        import test_m12_minute_only_days as days
        from decimal import Decimal

        host = days.StockHost(self.addCleanup)
        host.trade(5, Decimal('20'))
        self.assertNotIn('UNPROTECTED', {row.protection for row in snapshot(host.engine).positions})
        host.engine.storage_failed = True
        self.assertEqual({row.protection for row in snapshot(host.engine).positions}, {'UNPROTECTED'})


if __name__ == '__main__':
    unittest.main()
