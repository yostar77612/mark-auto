from dataclasses import replace
import threading
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QMessageBox

from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.shell_parts import CloseEngineState
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.domain.models import Environment
from tests import test_review_pr2_s4_r3 as r3


class CloseReleaseTests(unittest.TestCase):
    setUpClass = r3.S4RewriteAcceptanceTests.__dict__['setUpClass']
    setUp = r3.S4RewriteAcceptanceTests.setUp
    _open_real_research = r3.S4RewriteAcceptanceTests._open_real_research
    _assert_research_usable = r3.S4RewriteAcceptanceTests._assert_research_usable

    def test_s4_11_queued_reconcile_preserves_busy_after_close_refusal(self):
        for action in (UiAction.RESEARCH, UiAction.STOP_NEW):
            with self.subTest(action=action):
                release = threading.Event()
                state = r3.base._standin_state('LOCAL', 'local-stock')
                facade = Mock(snapshot=lambda: state)
                facade.execute.side_effect = lambda command: (release.wait(5), UiReceipt(True, 'completed', ''))[1]
                window = TradingWindow(facade, state)
                self.addCleanup(r3._safe_cleanup_window, self.app, window, release)
                window.poll.stop()
                window.show()
                self.app.processEvents()
                if action is UiAction.STOP_NEW:
                    window.refresh()
                    window.command(action)
                    self.assertTrue(r3._pump_until(lambda: window._operation is None))
                    self.assertIsNotNone(window._priority_operation)
                else:
                    window.command(action, 'strategy-1:1')
                window.automatic_controls.reconcile()
                self.assertIsNotNone(window.automatic_controls.asked)
                self.assertFalse(window.close())
                self.app.processEvents()
                self.assertIn(ui_text('v2.busy'), window.feedback_bar.text)
                release.set()
                self.assertTrue(r3._pump_until(lambda: facade.execute.call_count == 2))

    def test_s4_16_reconcile_finishes_during_unsaved_settings_cancel(self):
        window, session, integration, jobs, bootstrap = self._open_real_research('settings')
        host = session.window
        host._wf_pending_reconcile = True
        host._wf_launch = {'fixture': 'wf-reconcile'}
        host.services = replace(host.services, require_operation=lambda *a, **kw: None, recover_state=lambda *a, **kw: None)
        window._confirm = lambda text: True
        self.assertFalse(window.close())
        self.assertTrue(integration._pending_close)

        def cancel(text):
            jobs.push_terminal('fake-job-1')
            host.poll_jobs()
            self.app.processEvents()
            return False

        window._confirm = cancel
        with patch.object(window.settings_tabs, 'unsaved', return_value=('connection',)):
            self.assertFalse(window.close())
        self.assertTrue(window.isVisible())
        self.assertIsNot(session.window, host)
        self._assert_research_usable(session, integration, bootstrap)

    def test_s4_17_queued_reconcile_waits_for_cancel_or_is_dropped(self):
        for stage, accept in (('dialog', True), ('dialog', False), ('research', True), ('research', False)):
            with self.subTest(stage=stage, accept=accept):
                release = threading.Event()
                state = r3.base._standin_state('LOCAL', 'local-stock')
                facade = Mock()
                facade.snapshot.side_effect = lambda: (release.wait(5), state)[1]
                facade.execute.return_value = UiReceipt(True, 'completed', '')
                window = TradingWindow(facade, state)
                self.addCleanup(r3._safe_cleanup_window, self.app, window, release)
                window.poll.stop()
                window.show()
                window.refresh()
                window.automatic_controls.reconcile()
                self.assertIsNotNone(window.automatic_controls.asked)
                during = []

                def finish_read(*args):
                    release.set()
                    drained = r3._pump_until(lambda: window._operation is None)
                    during.append((drained, facade.execute.call_count))
                    return accept

                if stage == 'research':
                    window._confirm = lambda text: True
                    window.research_close_guard = finish_read
                else:
                    window._confirm = finish_read
                self.assertEqual(window.close(), accept)
                self.assertEqual(during, [(True, 0)])
                self.assertIsNone(window._operation)
                if accept:
                    self.assertIsNone(window.automatic_controls.asked)
                else:
                    self.assertTrue(r3._pump_until(lambda: window._operation is None and facade.execute.called))
                    facade.execute.assert_called_once()
                    self.assertIs(facade.execute.call_args.args[0].action, UiAction.AUTO_RECONCILE)

    def test_s4_19_prompt_failure_refuses_close_and_resumes_poll(self):
        for before_error in ([], [()]):
            with self.subTest(before_error=before_error):
                state = r3.base._standin_state('LOCAL', 'local-stock')
                inspector = Mock(side_effect=[*before_error, OSError('inspection failed')])
                window = TradingWindow(Mock(snapshot=lambda: state), state, close_inspector=inspector)
                self.addCleanup(r3._safe_cleanup_window, self.app, window)
                window.show()
                self.app.processEvents()
                window._confirm = Mock(return_value=True)
                self.assertFalse(window.close())
                self.assertTrue(window.isVisible())
                self.assertTrue(window.poll.isActive())
                self.assertEqual(window._confirm.call_count, len(before_error))

    def test_s4_20_changed_positions_during_job_question_must_refuse(self):
        entries = [CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0, displayed=True)]
        window, session, integration, jobs, bootstrap = self._open_real_research('positions', lambda s, r: tuple(entries))
        jobs.active = True
        window._confirm = lambda text: True

        def accept_job_cancel(*args, **kwargs):
            entries[0] = replace(entries[0], positions=2, open_orders=1)
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, 'question', side_effect=accept_job_cancel) as question:
            self.assertFalse(window.close())
        question.assert_called_once()
        self.assertEqual((entries[0].positions, entries[0].open_orders), (2, 1))
        self.assertTrue(window.isVisible())
        self._assert_research_usable(session, integration, bootstrap)
