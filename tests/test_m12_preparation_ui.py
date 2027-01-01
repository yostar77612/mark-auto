"""The preparation dialog on the real window with a recording facade; no engine and no broker."""

from dataclasses import replace
from datetime import date, datetime, timezone
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QMessageBox

from desktop_app.features.trading.preparation_dialog import ITEMS, LOCKS, PreparationDialog, open_preparation
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.account_risk import LOSS_LOCKS
from quantlab.trading.application.contextnavigation import CompositeFacade
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.preparation_contracts import PreparationItem, PreparationView, StuckExitView
from quantlab.trading.application.sinopac_contracts import SinopacAccountView, SinopacConnectionView
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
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
        while dialog is not None and dialog.request is not None and time.monotonic() < deadline:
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
        self.assertEqual(dialog.status.text(), ui_text('prepare.moved_look'))
        for environment, key in ((Environment.LOCAL, 'prepare.simulation_only'), (Environment.LIVE, 'm2t.orders_disabled')):
            self.switch(environment=environment)
            open_preparation(self.window)
            self.settle()
            self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC])
            self.assertEqual(dialog.status.text(), ui_text(key))

    def test_closing_the_window_does_not_wait_for_an_answer(self):
        dialog, gate = self.open(), threading.Event()
        self.addCleanup(gate.set)
        execute = self.facade.execute
        self.facade.execute = lambda command: (gate.wait(20), execute(command))[1]
        dialog.confirm_button.click()
        request = dialog.request
        started = time.monotonic()
        self.window.close()
        self.assertFalse(self.window.isVisible())
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(request.thread.is_alive() and request.thread.daemon)
        gate.set()
        request.thread.join(5)
        self.assertTrue(request.receipt.accepted)

    def test_an_account_changed_during_the_confirmation_never_reads_as_not_resumed(self):
        for receipt in (UiReceipt(True, 'completed', ''), UiReceipt(False, 'preparation_changed', '')):
            with self.subTest(accepted=receipt.accepted):
                dialog, gate = self.open(), threading.Event()
                self.answers[UiAction.CONFIRM_AUTOMATIC] = receipt
                execute = self.facade.execute
                with patch.object(self.facade, 'execute', side_effect=lambda command: (gate.wait(5), execute(command))[1]):
                    dialog.confirm_button.click()
                    self.switch(account_ref='another-' + receipt.code)
                    gate.set()
                    self.settle()
                self.assertEqual(dialog.status.text(), ui_text('prepare.moved'))
                self.assertFalse(dialog.confirm_button.isEnabled())

    def test_the_answers_of_the_real_facade_to_a_lost_engine_say_that_the_outcome_is_unknown(self):
        class Lost(support.RecordingFacade):
            fault = None

            def execute(self, command):
                if self.fault is not None:
                    raise self.fault
                return UiReceipt(True, 'completed', '', preparation=READY)

        host = Lost()
        host.state = replace(host.state, environment=Environment.BROKER_SIMULATION, manual=type(host.state.manual)())
        option = SimpleNamespace(context_id='sim', environment=host.state.environment, account_refs=(host.state.account_ref,))
        self.window.facade = CompositeFacade(SimpleNamespace(list_contexts=lambda: (option,)), 'sim', host)
        self.switch(context_id='sim')
        for fault in (DomainError('outcome_unknown'), ConnectionResetError(), EOFError()):
            with self.subTest(fault=type(fault).__name__):
                host.fault = None
                open_preparation(self.window)
                self.settle()
                dialog = self.window.findChild(PreparationDialog)
                self.assertTrue(dialog.confirm_button.isEnabled(), dialog.status.text())
                host.fault = fault
                dialog.confirm_button.click()
                self.settle()
                self.assertEqual(dialog.status.text(), ui_text('prepare.unanswered'))
        self.window.facade = self.facade

    def test_stale_research_names_the_strategy_and_the_way_out(self):
        for state, code, heading, remedy in (
            ('FAIL', 'strategy_evidence_stale', 'prepare.failed', 'prepare.evidence_remedy'),
            ('WARN', 'strategy_evidence_stale', 'prepare.warning', 'prepare.evidence_held'),
            ('WARN', 'daily_signal_basis_mismatch', 'prepare.warning', 'prepare.evidence_held'),
            ('UNKNOWN', 'daily_signal_source_unverified', 'prepare.unknown', 'prepare.evidence_retry'),
        ):
            with self.subTest(state=state, code=code):
                entry, ready = ERROR_TABLE[code], state == 'WARN'
                dialog = self.open(ready=ready, items=(PreparationItem('evidence', state, code, subject='波段 v2'),))
                row = next(label.text() for label in dialog.items.findChildren(QLabel) if label.objectName() == 'preparation_item_evidence')
                lost = state == 'WARN' and code.startswith('daily_signal_')
                self.assertEqual(ui_text('prepare.evidence_no_signal_exit') in row, lost)
                self.assertTrue(row.startswith(ui_text(heading) + ui_text('prepare.strategy').format('波段 v2')), row)
                self.assertIn(entry.explanation + ' ' + entry.action, row)
                self.assertIn(ui_text(remedy), row)
                self.assertEqual(dialog.confirm_button.isEnabled(), ready)
                expected = ui_text('prepare.ready_warned' if ready else 'prepare.not_ready').format(1)
                self.assertIn(expected, dialog.status.text())
                dialog.close()

    def test_what_needs_work_comes_first_and_is_told_apart_by_words(self):
        items = (
            PreparationItem('connection', 'PASS'),
            PreparationItem('market', 'UNKNOWN', 'preflight_market'),
            PreparationItem('account', 'FAIL', 'preflight_account', 'future-alias'),
        )
        dialog = self.open(ready=False, items=items)
        rows = [label.text() for label in dialog.items.findChildren(QLabel) if label.objectName().startswith('preparation_item_')]
        self.assertTrue(rows[0].startswith(ui_text('prepare.unknown')))
        self.assertTrue(rows[1].startswith(ui_text('prepare.failed') + ui_text('prepare.account').format('future-alias')))
        self.assertEqual(rows[2], ui_text('prepare.passed'))

    def test_an_account_is_called_what_the_settings_page_calls_it(self):
        accounts = (
            SinopacAccountView('sinopac-1a2b', '9A95-***321', Market.STOCK, True, True),
            SinopacAccountView('sinopac-3c4d', 'F002-***654', Market.INDEX_FUTURE, True, True),
        )
        self.switch(sinopac_connection=SinopacConnectionView(phase='CONNECTED', accounts=accounts))
        dialog = self.open(ready=False, items=(PreparationItem('account', 'FAIL', 'preflight_account', 'sinopac-3c4d'),))
        self.assertIn(ui_text('prepare.account').format('期貨 F002-***654'), self.text(dialog))
        self.assertNotIn('sinopac-3c4d', self.text(dialog))

    def test_nothing_is_sent_twice_while_an_answer_is_awaited(self):
        dialog, gate = self.open(), threading.Event()
        self.addCleanup(gate.set)
        execute = self.facade.execute
        self.facade.execute = lambda command: (gate.wait(5), execute(command))[1]
        view = dialog.view
        dialog.confirm()
        for again in (dialog.confirm, dialog.prepare, lambda: open_preparation(self.window)):
            dialog.view = view  # even with a view that would still allow it
            again()
        gate.set()
        self.settle()
        self.assertEqual(self.sent(), [UiAction.PREPARE_AUTOMATIC, UiAction.CONFIRM_AUTOMATIC])

    def test_the_words_about_the_flag_say_when_it_can_no_longer_be_cleared(self):
        self.assertIn('先清除，再建立虛擬帳本或下單', ui_text('prepare.conflict_clearable'))


if __name__ == '__main__':
    unittest.main()
