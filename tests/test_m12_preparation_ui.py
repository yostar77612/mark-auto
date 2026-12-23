"""The preparation dialog on the real window with a recording facade; no engine and no broker."""

from dataclasses import replace
from datetime import date, datetime, timezone
import threading
import time
from unittest.mock import patch
import unittest

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QMessageBox

from desktop_app.features.trading.preparation_dialog import ITEMS, LOCKS, PreparationDialog, open_preparation
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.account_risk import LOSS_LOCKS
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.preparation_contracts import PreparationItem, PreparationView, StuckExitView
from quantlab.trading.domain.models import Environment
from tests import test_trading_ui as support

READY = PreparationView(
    'sim', date(2026, 12, 24), datetime(2026, 12, 24, 1, 5, tzinfo=timezone.utc), True, (PreparationItem('connection', 'PASS'),), token='a.b'
)


class PreparationDialogTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)

    def setUp(self):
        support.TradingUiTests.setUp(self)
        self.window.strategy_error_texts = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
        self.switch(environment=Environment.BROKER_SIMULATION)
        self.answers = {UiAction.PREPARE_AUTOMATIC: UiReceipt(True, 'completed', '', preparation=READY)}
        self.facade.execute = self.execute

    drain = support.TradingUiTests.drain

    def tearDown(self):
        self.settle()
        support.TradingUiTests.tearDown(self)

    def switch(self, **values):
        self.facade.state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.window.apply_state(self.facade.state)

    def execute(self, command):
        self.facade.commands.append(command)
        return self.answers.get(command.action, UiReceipt(True, 'completed', ''))

    def settle(self):
        dialog, deadline = self.window.findChild(PreparationDialog), time.monotonic() + 5
        while dialog is not None and dialog.operation is not None and time.monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(5)
        self.app.processEvents()

    def open(self, **changes):
        self.answers[UiAction.PREPARE_AUTOMATIC] = UiReceipt(True, 'completed', '', preparation=replace(READY, **changes))
        open_preparation(self.window)
        self.settle()
        return self.window.findChild(PreparationDialog)

    def sent(self):
        return [command.action for command in self.facade.commands]

    def text(self, dialog):
        return '\n'.join(label.text() for label in dialog.findChildren(QLabel) if label.isVisibleTo(dialog))

    def test_opening_only_prepares_and_one_press_confirms_what_was_shown(self):
        dialog = self.open()
        self.assertFalse(dialog.isModal(), 'the button that stops all new entries stays within reach')
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC])
        self.assertIsNone(self.facade.commands[0].preparation)
        self.assertIn(ui_text('prepare.ready'), dialog.status.text())
        dialog.confirm_button.click()
        dialog.confirm_button.click()
        self.settle()
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC, UiAction.CONFIRM_AUTOMATIC])
        command = self.facade.commands[-1]
        self.assertEqual((command.preparation.token, command.preparation.confirmed), ('a.b', True))
        self.assertEqual(dialog.status.text(), ui_text('prepare.resumed'))
        self.assertFalse(dialog.confirm_button.isEnabled())
        open_preparation(self.window)
        self.settle()
        self.assertEqual(len(self.window.findChildren(PreparationDialog)), 1)

    def test_a_failed_item_shows_its_reason_and_remedy_and_keeps_the_confirmation_off(self):
        for key in ITEMS:
            with self.subTest(key=key):
                dialog = self.open(ready=False, items=(PreparationItem(key, 'FAIL', 'preflight_market'),))
                entry = ERROR_TABLE['preflight_market']
                self.assertIn(entry.explanation + ' ' + entry.action, self.text(dialog))
                self.assertIn(ui_text('prepare.not_ready').format(1), dialog.status.text())
                self.assertFalse(dialog.confirm_button.isEnabled())
                dialog.confirm()
                self.assertNotIn(UiAction.CONFIRM_AUTOMATIC, self.sent())

    def test_old_locks_and_stuck_exits_are_shown_with_both_sides(self):
        self.assertEqual(set(LOCKS), set(LOSS_LOCKS))
        row = StuckExitView('k', 'TMF:202612', date(2026, 12, 23), 'exit_never_journaled', 'exit_broker_history_missing')
        dialog = self.open(old_loss_locks=tuple(LOCKS), stuck_exits=(row, replace(row, broker_code='exit_broker_no_order', settled_by_reconciliation=True)))
        text = self.text(dialog)
        for expected in (
            *(ui_text(key) for key in LOCKS.values()),
            'TMF:202612',
            '2026/12/23',
            ERROR_TABLE['exit_never_journaled'].explanation,
            ERROR_TABLE['exit_broker_history_missing'].explanation,
            ui_text('prepare.stuck_open'),
            ui_text('prepare.stuck_settled'),
        ):
            self.assertIn(expected, text)
        dialog = self.open()
        self.assertTrue(dialog.locks.isHidden() and dialog.stuck.isHidden() and dialog.conflict.isHidden())

    def test_clearing_the_flag_is_a_question_of_its_own_with_cancel_as_default(self):
        blocked = dict(
            ready=False, items=(PreparationItem('state', 'FAIL', 'state_conflict_latched'),), conflict='CLEARABLE', conflict_code='state_conflict_latched'
        )
        self.answers[UiAction.CLEAR_STATE_CONFLICT] = UiReceipt(True, 'completed', '', 'copy.sqlite')
        dialog = self.open(**blocked)
        asked = []

        def answer(button):
            def run(box):
                self.assertIs(box.defaultButton(), box.button(QMessageBox.StandardButton.Cancel))
                asked.append(box.text())
                return button

            return run

        with patch.object(QMessageBox, 'exec', answer(QMessageBox.StandardButton.Cancel)):
            dialog.clear_button.click()
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC])
        self.answers[UiAction.PREPARE_AUTOMATIC] = UiReceipt(True, 'completed', '', preparation=READY)
        with patch.object(QMessageBox, 'exec', answer(QMessageBox.StandardButton.Yes)):
            dialog.clear_button.click()
        self.settle()
        self.settle()
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC, UiAction.CLEAR_STATE_CONFLICT, UiAction.PREPARE_AUTOMATIC], 'it never resumes')
        self.assertIn('備份', asked[-1])
        self.assertIn('copy.sqlite', dialog.status.text())
        self.assertTrue(dialog.conflict.isHidden())

    def test_a_flag_that_must_stay_offers_no_button(self):
        dialog = self.open(ready=False, conflict='BLOCKED', conflict_code='state_conflict_has_history')
        self.assertIn(ERROR_TABLE['state_conflict_has_history'].explanation, self.text(dialog))
        self.assertTrue(dialog.clear_button.isHidden())
        dialog.clear_conflict()
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC])

    def test_a_refusal_shows_the_text_of_its_code_and_needs_a_new_look(self):
        dialog = self.open()
        self.answers[UiAction.CONFIRM_AUTOMATIC] = UiReceipt(False, 'preparation_changed', '')
        dialog.confirm_button.click()
        self.settle()
        self.assertIn(ERROR_TABLE['preparation_changed'].explanation, dialog.status.text())
        self.assertFalse(dialog.confirm_button.isEnabled())
        self.assertTrue(dialog.again.isEnabled())

    def test_no_answer_never_reads_as_done(self):
        dialog = self.open()
        self.facade.failure = True
        dialog.confirm_button.click()
        self.settle()
        self.facade.failure = False
        self.assertEqual(dialog.status.text(), ui_text('prepare.unanswered'))
        self.assertFalse(dialog.confirm_button.isEnabled())

    def test_another_account_or_environment_makes_the_look_worthless(self):
        dialog = self.open()
        self.switch(account_ref='another')
        dialog.confirm_button.click()
        self.settle()
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC])
        self.assertIn(ERROR_TABLE['preparation_changed'].explanation, dialog.status.text())
        for environment, key in ((Environment.LOCAL, 'prepare.simulation_only'), (Environment.LIVE, 'm2t.orders_disabled')):
            self.switch(environment=environment)
            open_preparation(self.window)
            self.settle()
            self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC])
            self.assertEqual(dialog.status.text(), ui_text(key))

    def test_the_window_can_be_closed_while_the_engine_is_still_answering(self):
        dialog, gate = self.open(), threading.Event()
        read = self.facade.snapshot
        with patch.object(self.facade, 'snapshot', side_effect=lambda: (gate.wait(3), read())[1]):
            dialog.again.click()
            operation = dialog.operation
            threading.Timer(0.1, gate.set).start()
            self.window.close()
            self.assertTrue(operation.isFinished())


if __name__ == '__main__':
    unittest.main()
