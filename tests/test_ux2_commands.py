"""UX-2 AC3: every stop, cancel, reconcile, resume and check control sends what it sent before the redesign.

The expected commands and confirmation texts below were recorded against the window before UX-2 (commit 94c3d75b);
this module uses only names that exist there, so it runs unchanged on both.
"""

from dataclasses import replace
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QPushButton

from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction, UiCommand, UiReceipt
from quantlab.trading.domain.models import Environment
from tests import test_trading_ui as support

ACCOUNT = 'local-stock'


def confirmation(environment, caption, detail):
    return ui_text('m2t.confirm_operation').format(ui_text(environment), ACCOUNT, caption, detail)


class CommandPinTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    setUp = support.TradingUiTests.setUp
    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)
        return state

    def press(self, name):
        """The commands and the confirmation texts one press of the named button leads to."""
        control = self.window.findChild(QPushButton, name)
        self.assertIsNotNone(control, name)
        sent, asked = len(self.facade.commands), []
        with patch.object(self.window, '_confirm', side_effect=lambda text: asked.append(text) or True):
            control.click()
            self.drain()
        return tuple(self.facade.commands[sent:]), tuple(asked)

    def command(self, action, **fields):
        return UiCommand(action, self.window.state.version, **fields)

    def test_stop_and_cancel_entries_confirm_the_same_scope_and_send_the_same_command(self):
        for environment, key in ((Environment.LOCAL, 'v2.local'), (Environment.BROKER_SIMULATION, 'v2.broker_sim')):
            self.apply(environment=environment)
            captions = {
                UiAction.STOP_NEW: (ui_text('v2.stop_new'), ui_text('m2t.stop_hint')),
                UiAction.CANCEL_ENTRIES: (ui_text('v2.cancel_entries'), ui_text('m2t.cancel_hint')),
            }
            for name, action in (
                ('persistent_stop_all', UiAction.STOP_NEW),
                ('stop_button', UiAction.STOP_NEW),
                ('overview_stop', UiAction.STOP_NEW),
                ('cancel_entries_button', UiAction.CANCEL_ENTRIES),
                ('overview_cancel_entries', UiAction.CANCEL_ENTRIES),
            ):
                with self.subTest(environment=environment.value, button=name):
                    sent, asked = self.press(name)
                    self.assertEqual(sent, (self.command(action),))
                    self.assertEqual(asked, (confirmation(key, *captions[action]),))

    def test_the_stop_wording_is_unchanged(self):
        self.assertEqual(self.window.stop_button.text(), ui_text('v2.stop_new'))
        self.assertEqual(self.window.stop_button.toolTip(), ui_text('m2t.stop_hint'))
        self.assertEqual(self.window.automatic_controls.stop.text(), ui_text('u4.stop_all'))
        self.assertEqual(self.window.automatic_controls.stop.toolTip(), ui_text('u4.stop_semantics'))
        self.assertEqual(self.window.cancel_entries_button.text(), ui_text('v2.cancel_entries'))

    def test_local_reconcile_resume_and_step_send_without_confirmation(self):
        for name, action in (
            ('reconcile_button', UiAction.RECONCILE),
            ('overview_reconcile', UiAction.RECONCILE),
            ('resume_button', UiAction.RESUME),
            ('overview_step', UiAction.STEP),
            ('strategy_step', UiAction.STEP),
        ):
            with self.subTest(button=name):
                sent, asked = self.press(name)
                self.assertEqual((sent, asked), ((self.command(action),), ()))

    def test_automatic_reconcile_resume_and_check_send_the_same_commands(self):
        self.apply(environment=Environment.BROKER_SIMULATION, reconciliation_verified=True)
        accepted = lambda command: self.facade.commands.append(command) or UiReceipt(True, 'completed', '')
        with patch.object(self.facade, 'execute', side_effect=accepted):
            for reconcile, resume in (('trading_auto_reconcile', 'header_auto_resume'), ('overview_auto_reconcile', 'trading_auto_resume')):
                with self.subTest(reconcile=reconcile):
                    self.assertEqual(self.press(reconcile), ((self.command(UiAction.AUTO_RECONCILE),), ()))
                    self.assertEqual(self.press(resume), ((self.command(UiAction.AUTO_RESUME),), (ui_text('u4.resume_confirm'),)))
            self.assertEqual(self.press('check_preflight'), ((self.command(UiAction.CHECK_PREFLIGHT, account_ref=ACCOUNT),), ()))


if __name__ == '__main__':
    unittest.main()
