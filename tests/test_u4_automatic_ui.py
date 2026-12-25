"""Existing automatic/risk contracts through actual UI controls; no broker I/O."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import threading
import time
from unittest.mock import patch
import unittest

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from quantlab.trading.application.contracts import AccountRiskView, UiAction, UiReceipt, DailyIntentView
from desktop_app.shell.theme import style_automatic_controls
from quantlab.trading.application.preflight import PreflightCheck, PreflightView
from quantlab.trading.application.automatic_state import EvaluationStatus
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.models import Environment, OrderStatus
from quantlab.trading.domain.risk import AccountRiskLimits
from tests import test_trading_ui as support
from quantlab.trading.application.errors import ERROR_TABLE
from desktop_app.strings.catalog import ui_text


class AutomaticUiTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)

    def setUp(self):
        support.TradingUiTests.setUp(self)
        self.window.strategy_error_texts = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
        self.window.style_automatic_controls = style_automatic_controls
        self.window.automatic_controls.render(self.window.state)

    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)
        return state

    def accepted_reconciliation(self):
        self.apply(reconciliation_verified=True)
        with patch.object(self.facade, 'execute', side_effect=lambda command: (self.facade.commands.append(command), UiReceipt(True, 'completed', ''))[1]):
            self.window.automatic_controls.reconcile()
            self.drain()

    def test_stop_is_persistent_danger_and_cancel_default_without_send(self):
        stop = self.window.automatic_controls.stop
        self.assertEqual(stop.property('role'), 'danger')
        for page in range(6):
            self.window.navigation.setCurrentRow(page)
            self.app.processEvents()
            self.assertTrue(stop.isVisible())

        def cancel(box):
            self.assertIs(box.defaultButton(), box.button(QMessageBox.StandardButton.Cancel))
            self.assertIn('保護性', box.text())
            return QMessageBox.StandardButton.Cancel

        with patch.object(QMessageBox, 'exec', cancel):
            stop.click()
        self.assertEqual(self.facade.commands, [])

    def test_local_engine_shows_its_own_state_and_hides_broker_only_buttons(self):
        controls = self.window.automatic_controls
        self.apply(issues=('risk_rejected',))
        self.assertIn(ui_text('dashboard.status.engine').format(''), controls.header.text())
        self.assertNotIn('\n', controls.header.text())  # one short status; the reason is in the tooltip
        self.assertIn('risk_rejected', controls.header.toolTip())
        self.assertNotIn('重新啟動', controls.header.toolTip())
        self.assertTrue(controls.header_resume.isHidden())
        for status, _, reconcile, resume in controls.panels:
            self.assertNotIn('重新啟動', status.text())
            self.assertIn('risk_rejected', status.text())
            self.assertTrue(reconcile.isHidden() and resume.isHidden())
        self.apply(environment=Environment.BROKER_SIMULATION)
        self.assertFalse(controls.header_resume.isHidden())
        for _, _, reconcile, resume in controls.panels:
            self.assertFalse(reconcile.isHidden() or resume.isHidden())

    def test_local_step_is_available_from_the_strategy_page(self):
        step = self.window.strategy_step
        self.assertFalse(step.isHidden())
        self.assertTrue(step.isEnabled())
        step.click()
        self.drain()
        self.assertEqual([command.action for command in self.facade.commands][-1:], [UiAction.STEP])
        self.apply(environment=Environment.BROKER_SIMULATION)
        self.assertTrue(step.isHidden())

    def test_pause_reason_visible_in_header_overview_and_trading(self):
        self.apply(environment=Environment.BROKER_SIMULATION)
        controls = self.window.automatic_controls
        self.assertIn('已暫停', controls.header.text())
        self.assertNotIn('重新啟動', controls.header.text())  # the sentence stays in the cards and the tooltip
        self.assertIn('重新啟動', controls.header.toolTip())
        for status, _, _, resume in controls.panels:
            self.assertIn('已暫停', status.text())
            self.assertIn('重新啟動', status.text())
            self.assertFalse(resume.isEnabled())

    def test_unverified_empty_position_projection_does_not_claim_zero_positions(self):
        self.apply(positions=(), financial_facts_verified=False)
        self.assertTrue(self.window.automatic_controls.cards[2].text().endswith(ui_text('watch.unknown')))
        self.apply(financial_facts_verified=True)
        self.assertTrue(self.window.automatic_controls.cards[2].text().endswith('0'))

    def test_resume_requires_accepted_auto_reconciliation_then_explicit_cancel_default(self):
        controls = self.window.automatic_controls
        controls.resume()
        self.assertEqual(self.facade.commands, [])
        self.accepted_reconciliation()
        self.assertIs(self.facade.commands[-1].action, UiAction.AUTO_RECONCILE)
        self.assertTrue(controls.panels[0][3].isEnabled())

        def cancel(box):
            self.assertIs(box.defaultButton(), box.button(QMessageBox.StandardButton.Cancel))
            return QMessageBox.StandardButton.Cancel

        with patch.object(QMessageBox, 'exec', cancel):
            controls.resume()
        self.assertEqual(len(self.facade.commands), 1)
        with patch.object(self.window, '_confirm', return_value=True):
            controls.resume()
        self.drain()
        self.assertIs(self.facade.commands[-1].action, UiAction.AUTO_RESUME)
        self.assertEqual(self.facade.commands[-1].expected_version, self.window.state.version)

    def answers(self):
        return [status.text() for status, _, _, _ in self.window.automatic_controls.panels]

    def test_a_reconciliation_answers_where_it_was_asked_for(self):
        """The general notice is in a dialog that is closed; a refused reconciliation looked like a dead button."""
        self.apply(environment=Environment.BROKER_SIMULATION, reconciliation_verified=True)
        controls, before = self.window.automatic_controls, self.answers()
        for receipt, expected in (
            (UiReceipt(False, 'classification_unavailable', ''), ERROR_TABLE['classification_unavailable'].explanation),
            (UiReceipt(True, 'completed', ''), ui_text('v2.event_reconciled')),
            (UiReceipt(False, 'reconciliation_required', ''), ERROR_TABLE['reconciliation_required'].explanation),
            (UiReceipt(False, 'a_code_without_a_text', ''), ERROR_TABLE['operation_failed'].explanation),
        ):
            with self.subTest(code=receipt.code), patch.object(self.facade, 'execute', return_value=receipt):
                controls.panels[0][2].click()
                self.assertTrue(all(ui_text('v2.working') in text for text in self.answers()))
                self.drain()
                self.assertTrue(all(expected in text and ui_text('v2.working') not in text for text in self.answers()))
                self.apply()
                self.assertTrue(all(expected in text for text in self.answers()), 'and it stays while the state is refreshed')
        self.apply(trading_day='2026-10-26')
        self.assertEqual(self.answers(), before, 'an answer belongs to its day and account')

    def test_every_reason_the_engine_can_be_missing_for_has_its_own_text(self):
        """The refresh of the broker facts leaves these; the general text would tell the user to do what was just refused."""
        for code in (
            *('not_connected', 'accounts_not_selected', 'account_not_signed', 'account_sign_unknown', 'manual_account_observation_required'),
            *('instrument_unresolved', 'classification_unavailable', 'capability_missing', 'state_conflict', 'settings_unavailable', 'journal_failed'),
            *('market_data_not_connected', 'startup_workspace_incompatible', 'operation_failed', 'production_orders_disabled', 'rate_limited'),
        ):
            self.assertIn(code, ERROR_TABLE)

    def test_a_request_that_got_no_answer_says_so_long_enough_to_be_read(self):
        """One time-out is followed by a good reading within a second; the text was gone before anybody saw it."""
        self.apply(environment=Environment.BROKER_SIMULATION)
        now = [1000.0]
        with patch('desktop_app.features.trading.automatic_status.monotonic', lambda: now[0]):
            for action in ('reconcile', 'resume'):
                with self.subTest(action=action):
                    self.facade.failure = False
                    self.accepted_reconciliation()
                    self.facade.failure = True
                    with patch.object(self.window, '_confirm', return_value=True):
                        getattr(self.window.automatic_controls, action)()
                        self.drain()
                    self.facade.failure = False
                    for waited, shown in ((0.0, True), (9.9, True), (0.1, False)):
                        now[0] += waited
                        self.window._run(None)
                        self.drain()
                        self.assertEqual([ui_text('v2.connection_failed') in text for text in self.answers()], [shown, shown], waited)

    def test_a_reconciliation_asked_for_during_the_reading_of_the_state_follows_it(self):
        """The state is read every second. A click that met such a reading was dropped."""
        self.apply(environment=Environment.BROKER_SIMULATION)
        gate, read = threading.Event(), self.facade.snapshot
        with patch.object(self.facade, 'snapshot', side_effect=lambda: (gate.wait(3), read())[1]):
            self.window._run(None)
            for _ in range(3):  # an impatient user still asks once
                self.window.automatic_controls.reconcile()
            self.assertEqual(self.facade.commands, [])
            self.assertTrue(all(ui_text('v2.working') in text for text in self.answers()))
            gate.set()
            self.drain()
            self.drain()
        self.assertEqual([command.action for command in self.facade.commands], [UiAction.AUTO_RECONCILE])
        self.assertEqual(self.facade.commands[0].expected_version, self.window.state.version)
        self.assertFalse(any(ui_text('v2.working') in text for text in self.answers()))

    def held(self, start, click):
        """Run `click` while the operation of `start` waits for the engine; returns what was sent, in its order."""
        gate, sent = threading.Event(), []

        def execute(command):
            if command.action is not UiAction.AUTO_RECONCILE:
                gate.wait(3)
            sent.append(command.action)
            return UiReceipt(True, 'completed', '')

        with patch.object(self.facade, 'execute', side_effect=execute):
            start()
            click()
            before = list(sent)
            gate.set()
            for _ in range(3):
                self.drain()
                self.app.processEvents()
        self.assertEqual(before, [])
        return sent

    def test_a_reconciliation_follows_whatever_the_window_is_doing(self):
        """Also the checklist in the background and the stop, which goes first and which no reconciliation takes back."""
        self.apply(environment=Environment.BROKER_SIMULATION, reconciliation_verified=True)
        window = self.window

        def background():
            window._quiet_next = True
            window.command(UiAction.PREVIEW_PREFLIGHT)

        def reading_then_stop():
            window._run(None)
            window._priority_stop()

        for name, start, first in (
            ('command', lambda: window.command(UiAction.RECONCILE), [UiAction.RECONCILE]),
            ('background', background, [UiAction.PREVIEW_PREFLIGHT]),
            ('stop', window._priority_stop, [UiAction.STOP_NEW]),
            ('reading and stop', reading_then_stop, [UiAction.STOP_NEW]),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.held(start, window.automatic_controls.reconcile), [*first, UiAction.AUTO_RECONCILE])
                self.assertTrue(all(ui_text('v2.event_reconciled') in text for text in self.answers()))

    def test_pressing_again_while_it_runs_asks_once(self):
        self.apply(environment=Environment.BROKER_SIMULATION, reconciliation_verified=True)
        gate, sent = threading.Event(), []
        with patch.object(self.facade, 'execute', side_effect=lambda command: (gate.wait(3), sent.append(command.action), UiReceipt(True, 'completed', ''))[2]):
            for _ in range(4):
                self.window.automatic_controls.reconcile()
            self.assertTrue(all(ui_text('v2.working') in text for text in self.answers()))
            gate.set()
            for _ in range(3):
                self.drain()
                self.app.processEvents()
        self.assertEqual(sent, [UiAction.AUTO_RECONCILE])
        self.assertTrue(all(ui_text('v2.event_reconciled') in text for text in self.answers()))

    def test_a_reconciliation_that_waits_is_forgotten_when_the_account_or_day_changes(self):
        window = self.window
        for start in (lambda: window._run(None), lambda: window.command(UiAction.RECONCILE), window._priority_stop):
            for number, change in enumerate(({'trading_day': '2026-10-27'}, {'account_ref': 'other-account'}, {'environment': Environment.LOCAL})):
                with self.subTest(start=number, change=change):
                    self.apply(environment=Environment.BROKER_SIMULATION, account_ref='local-stock', trading_day='2026-10-23')
                    gate, read, sent = threading.Event(), self.facade.snapshot, []

                    def moved():
                        gate.wait(3)
                        return replace(read(), version=read().version + 1, **change)

                    with (
                        patch.object(self.facade, 'snapshot', side_effect=moved),
                        patch.object(self.facade, 'execute', side_effect=lambda command: (sent.append(command.action), UiReceipt(True, 'completed', ''))[1]),
                    ):
                        start()
                        window.automatic_controls.reconcile()
                        gate.set()
                        self.drain()
                        self.app.processEvents()
                        self.drain()
                    self.assertNotIn(UiAction.AUTO_RECONCILE, sent)
                    self.assertFalse(any(ui_text('v2.working') in text for text in self.answers()))
                    self.assertTrue(all(self.NOT_SENT.action in text for text in self.answers()))
                    self.assertIn(self.NOT_SENT.action, window.feedback_bar.message.text())
                    self.facade.state = window.state
                    self.apply(environment=Environment.BROKER_SIMULATION, account_ref='local-stock', trading_day='2026-10-23')
                    window._run(None)
                    self.drain()  # nor does it come back when the user returns
                    self.assertNotIn(UiAction.AUTO_RECONCILE, [command.action for command in self.facade.commands])

    NOT_SENT = ERROR_TABLE['automatic_request_not_sent']

    def test_a_reconciliation_during_a_resume_is_not_sent_because_it_would_pause_again(self):
        self.apply(environment=Environment.BROKER_SIMULATION)
        self.accepted_reconciliation()
        controls = self.window.automatic_controls
        with patch.object(self.window, '_confirm', return_value=True):
            sent = self.held(controls.resume, lambda: (controls.reconcile(), self.assertTrue(all(self.NOT_SENT.action in text for text in self.answers()))))
        self.assertEqual(sent, [UiAction.AUTO_RESUME])

    def test_a_resume_that_meets_a_reading_says_so_and_can_be_pressed_again(self):
        """It is never sent later on its own: resuming is the user's decision of that moment."""
        self.apply(environment=Environment.BROKER_SIMULATION)
        self.accepted_reconciliation()
        controls, sent, now = self.window.automatic_controls, len(self.facade.commands), [1000.0]
        for start in (lambda: self.window._run(None), self.window._priority_stop):
            gate, read = threading.Event(), self.facade.snapshot
            with (
                patch.object(self.facade, 'snapshot', side_effect=lambda: (gate.wait(3), read())[1]),
                patch.object(self.facade, 'execute', return_value=UiReceipt(True, 'completed', '')) as execute,
                patch.object(self.window, '_confirm', return_value=True),
                patch('desktop_app.features.trading.automatic_status.monotonic', lambda: now[0]),
            ):
                start()
                controls.resume()
                gate.set()
                self.drain()
                self.assertNotIn(UiAction.AUTO_RESUME, [call.args[0].action for call in execute.call_args_list])
                self.assertTrue(all(self.NOT_SENT.action in text for text in self.answers()))
                self.assertTrue(controls.panels[0][3].isEnabled())
                now[0] += 10.0
                self.window._run(None)
                self.drain()
                self.assertFalse(any(self.NOT_SENT.action in text for text in self.answers()))
        with patch.object(self.window, '_confirm', return_value=True):
            controls.resume()
            self.drain()
        self.assertEqual([command.action for command in self.facade.commands[sent:]], [UiAction.AUTO_RESUME])

    def test_a_failed_stop_does_not_answer_for_a_reconciliation_that_still_runs(self):
        self.apply(environment=Environment.BROKER_SIMULATION)
        gate = threading.Event()

        def execute(command):
            if command.action is UiAction.STOP_NEW:
                raise ConnectionError('private transport detail')
            gate.wait(3)
            return UiReceipt(False, 'not_connected', '')

        with patch.object(self.facade, 'execute', side_effect=execute):
            self.window.automatic_controls.reconcile()
            self.window._priority_stop()
            deadline = time.monotonic() + 3
            while self.window._priority_operation is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.005)
            self.assertIsNotNone(self.window._operation)
            self.assertTrue(all(ui_text('v2.working') in text for text in self.answers()))
            gate.set()
            self.drain()
        self.assertTrue(all(ERROR_TABLE['not_connected'].explanation in text for text in self.answers()))

    def test_a_reconciliation_that_no_longer_holds_is_not_called_done(self):
        self.apply(environment=Environment.BROKER_SIMULATION)
        self.accepted_reconciliation()
        self.assertTrue(all(ui_text('v2.event_reconciled') in text for text in self.answers()))
        self.apply(reconciliation_verified=False)
        self.assertFalse(any(ui_text('v2.event_reconciled') in text for text in self.answers()))
        with patch.object(self.facade, 'execute', return_value=UiReceipt(True, 'completed', '')):
            self.window.automatic_controls.reconcile()
            self.drain()
        self.assertTrue(all(ERROR_TABLE['manual_account_observation_required'].explanation in text for text in self.answers()))

    def test_an_answer_that_arrives_with_a_new_trading_day_is_shown(self):
        self.apply(environment=Environment.BROKER_SIMULATION)

        def next_day(command):
            self.facade.state = replace(self.facade.state, trading_day='2026-10-26', version=self.facade.state.version + 1)
            return UiReceipt(False, 'not_connected', '')

        with patch.object(self.facade, 'execute', side_effect=next_day):
            self.window.automatic_controls.reconcile()
            self.drain()
        self.assertEqual(self.window.state.trading_day, '2026-10-26')
        self.assertTrue(all(ERROR_TABLE['not_connected'].explanation in text for text in self.answers()))

    def test_a_resume_answers_as_well(self):
        self.apply(environment=Environment.BROKER_SIMULATION)
        for receipt in (UiReceipt(False, 'preflight_market', ''), UiReceipt(True, 'completed', '')):
            with self.subTest(accepted=receipt.accepted):
                self.accepted_reconciliation()
                with patch.object(self.window, '_confirm', return_value=True), patch.object(self.facade, 'execute', return_value=receipt):
                    self.window.automatic_controls.resume()
                    self.drain()
                shown = self.answers()
                self.assertEqual(all(ERROR_TABLE['preflight_market'].explanation in text for text in shown), not receipt.accepted)
                self.assertFalse(any(ui_text('v2.event_reconciled') in text or ui_text('v2.working') in text for text in shown))
                self.assertEqual(self.window.automatic_controls.answer == '', receipt.accepted)

    def test_resume_rejects_scope_change_inside_confirmation(self):
        self.accepted_reconciliation()

        def changed(_):
            self.apply(context_epoch=self.window.state.context_epoch + 1)
            return True

        with patch.object(self.window, '_confirm', side_effect=changed):
            self.window.automatic_controls.resume()
        self.assertEqual(len(self.facade.commands), 1)

    def test_live_resume_widgets_handler_and_command_do_not_send(self):
        self.accepted_reconciliation()
        self.facade.commands.clear()
        self.apply(environment=Environment.LIVE)
        self.assertTrue(all(not panel[3].isEnabled() for panel in self.window.automatic_controls.panels))
        self.assertFalse(self.window.automatic_controls.header_resume.isEnabled())
        with patch.object(self.window, '_confirm', return_value=True):
            self.window.automatic_controls.resume()
            self.window.command(UiAction.AUTO_RESUME)
        self.assertEqual(self.facade.commands, [])

    def test_preflight_shows_all_reasons_and_next_steps_without_inventing_pass(self):
        controls = self.window.automatic_controls
        self.assertEqual(len(controls.checks), 7)
        self.assertTrue(all('尚未檢查' in label.text() for label in controls.checks.values()))
        view = PreflightView(
            'local-stock',
            date.fromisoformat(self.window.state.trading_day),
            datetime.now(timezone.utc),
            (PreflightCheck('ca', 'NOT_REQUIRED'), PreflightCheck('market', 'FAIL', 'preflight_market')),
            True,
        )
        self.apply(preflight=(view,))
        self.assertIn('不需要 CA', controls.checks['ca'].text())
        self.assertIn('行情', controls.checks['market'].text())
        self.assertIn('確認', controls.checks['market'].text())
        controls.check()
        self.drain()
        command = self.facade.commands[-1]
        self.assertIs(command.action, UiAction.CHECK_PREFLIGHT)
        self.assertEqual(command.account_ref, 'local-stock')

    def test_evaluation_uses_taipei_time_and_backend_result(self):
        now = datetime(2026, 11, 2, 1, 5, tzinfo=timezone.utc)
        evaluation = EvaluationStatus(EvaluationCursor('s', 1, 'TMF', '5m', now), now, now, 'COMPLETED', OrderStatus.FILLED)
        automatic = replace(self.window.state.automatic, evaluations=(evaluation,))
        self.apply(automatic=automatic)
        for _, details, _, _ in self.window.automatic_controls.panels:
            self.assertIn('09:05', details.text())
            self.assertNotIn('+00:00', details.text())
            self.assertNotIn('FILLED', details.text())

    def test_risk_defaults_account_draft_survives_poll_and_sends_typed_limits(self):
        risk = AccountRiskView('local-stock', AccountRiskLimits('local-stock'), Decimal('0'), Decimal('1800'), 0, False)
        self.apply(account_risks=(risk,))
        controls = self.window.account_risk_controls
        self.assertEqual(Decimal(controls.daily.text()), Decimal('3'))
        controls.daily.selectAll()
        QTest.keyClicks(controls.daily, '2')
        controls.order.selectAll()
        QTest.keyClicks(controls.order, '50000')
        controls.order.setCursorPosition(2)
        self.apply()
        self.assertEqual(controls.daily.text(), '2')
        self.assertEqual(controls.order.text(), '50000')
        self.assertEqual(controls.order.cursorPosition(), 2, 'a poll moved the caret of the field being edited')
        controls.save.setFocus()
        QTest.keyClick(controls.save, Qt.Key.Key_Space)
        self.drain()
        command = self.facade.commands[-1]
        self.assertIs(command.action, UiAction.SAVE_ACCOUNT_RISK)
        self.assertEqual(command.account_risk, AccountRiskLimits('local-stock', Decimal('.02'), Decimal('50000')))
        self.assertEqual(command.account_ref, 'local-stock')

    def test_invalid_nonfinite_risk_input_sends_nothing(self):
        risk = AccountRiskView('local-stock', AccountRiskLimits('local-stock'), None, Decimal('1800'), 0, True)
        self.apply(account_risks=(risk,))
        controls = self.window.account_risk_controls
        controls.daily.setText('NaN')
        controls.submit()
        self.assertEqual(self.facade.commands, [])

    def test_normal_daily_wait_is_neutral_and_does_not_request_resume(self):
        target = datetime(2026, 11, 3, 1, 0, tzinfo=timezone.utc)
        automatic = replace(self.window.state.automatic, state='WAITING_SESSION', reasons=('daily_waiting_session',), next_session_at=target)
        self.apply(automatic=automatic, environment=Environment.BROKER_SIMULATION)
        controls = self.window.automatic_controls
        self.assertIn(ui_text('u4.waiting_session'), controls.header.text())
        self.assertEqual(controls.header.property('status'), 'neutral')
        self.assertFalse(controls.header_resume.isEnabled())
        self.assertIn('不需恢復', controls.header_resume.toolTip())
        for daily in controls.daily_panels:
            self.assertIn('09:00', daily.summary.text())
            self.assertNotIn('+00:00', daily.summary.text())
        self.assertEqual(self.facade.commands, [])
        self.apply(automatic=replace(automatic, state='PAUSED_WAITING_RESUME', reasons=('program_restarted',)))
        self.assertEqual(controls.header.property('status'), 'warning')

    def test_daily_intents_display_backend_window_and_unknown_without_financial_proposal(self):
        bar = datetime(2026, 11, 2, 5, 30, tzinfo=timezone.utc)
        opening = datetime(2026, 11, 3, 1, 0, tzinfo=timezone.utc)
        closing = datetime(2026, 11, 3, 5, 30, tzinfo=timezone.utc)
        ready = DailyIntentView('strategy-1', 1, 'TWSE:2330', 'ENTRY', '', bar, bar, '2026-11-03', opening, closing, 'READY')
        unknown = replace(ready, action='EXIT', lot_id='lot-1', phase='UNKNOWN', code='daily_signal_unresolved')
        automatic = replace(self.window.state.automatic, daily_intents=(ready, unknown), next_session_at=opening)
        self.apply(automatic=automatic)
        for daily in self.window.automatic_controls.daily_panels:
            self.assertEqual(daily.table.columnCount(), 6)
            self.assertEqual(daily.table.rowCount(), 2)
            self.assertEqual(daily.table.item(0, 3).text(), '2026/11/03')
            self.assertEqual(daily.table.item(0, 4).text(), '11/03 09:00 ~ 11/03 13:30')
            self.assertEqual(daily.table.item(0, 5).text(), ui_text('u4.daily_ready'))
            self.assertEqual(daily.table.item(1, 5).text(), ui_text('u4.daily_unknown'))
            self.assertIn(ERROR_TABLE['daily_signal_unresolved'].explanation, daily.table.item(1, 5).toolTip())
            self.assertNotIn('+00:00', daily.table.item(1, 5).toolTip())
            self.assertFalse(daily.empty.isVisible())
        self.assertEqual(self.facade.commands, [])

    def test_daily_dispatched_does_not_claim_a_fill_and_expiry_does_not_retarget(self):
        stamp = datetime(2026, 11, 3, 1, 0, tzinfo=timezone.utc)
        intent = DailyIntentView('strategy-1', 1, 'TWSE:2330', 'ENTRY', '', stamp, stamp, '2026-11-03', stamp, stamp, 'DISPATCHED', 'known-order')
        self.apply(automatic=replace(self.window.state.automatic, daily_intents=(intent,)))
        daily = self.window.automatic_controls.daily_panels[0]
        self.assertEqual(daily.table.item(0, 5).text(), ui_text('u4.daily_dispatched'))
        self.assertIn('known-order', daily.table.item(0, 5).toolTip())
        expired = replace(intent, phase='EXPIRED', code='daily_signal_expired')
        self.apply(automatic=replace(self.window.state.automatic, daily_intents=(expired,), next_session_at=None))
        self.assertEqual(daily.table.item(0, 3).text(), '2026/11/03')
        self.assertEqual(daily.table.item(0, 5).text(), ui_text('u4.daily_expired'))
        self.assertIn(ui_text('watch.unknown'), daily.summary.text())
        self.assertEqual(self.facade.commands, [])
