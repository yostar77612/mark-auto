"""Cheap U7 regression evidence: presentation is not broken."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QFormLayout, QPushButton, QVBoxLayout, QWidget

from desktop_app.features.strategy.forms import StrategyForm
from desktop_app.components.async_status import AsyncStatus
from desktop_app.components.error_guidance import clear_inline, run_inline
from desktop_app.components.validation_feedback import NEXT_STEP_KEYS, next_step, with_next_step
from desktop_app.components.job_progress import JobFeedback, JobProgress
from desktop_app.components.widgets import WidgetTools
from desktop_app.strings.catalog import ui_text
from quantlab.desktop_errors import error_message
from quantlab.errors import ERROR_TABLE
from tests.test_no_hardcoded_ui_text import UI_PACKAGE_MODULES
from tests.test_no_inline_stylesheet import stylesheet_calls


ROOT = Path(__file__).resolve().parents[1]
# These are actual B1 codes; generic validation covers data/calendar/range/bars
# and the existing single-job guard. No more-specific B1 codes exist for them.
COMMON_CODES = {
    'validation_failed',
    'market_data_invalid',
    'history_file_required',
    'history_sessions_required',
    'history_session_invalid',
    'history_date_invalid',
    'history_session_limit',
    'network_disabled',
    'operation_failed_plan',
    'configuration_blocked',
    'http_transport_failed',
    'authorization_busy',
}


class ErrorGuidanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_every_common_code_is_real_and_resolves_and_unknown_is_unchanged(self):
        self.assertEqual(set(NEXT_STEP_KEYS), COMMON_CODES)
        self.assertLessEqual(COMMON_CODES, set(ERROR_TABLE))
        for code in ERROR_TABLE:
            with self.subTest(code=code):
                text = next_step(code)
                if code in COMMON_CODES:
                    self.assertTrue(text.strip())
                    self.assertIn(
                        NEXT_STEP_KEYS[code],
                        (
                            'errors.next.validation',
                            'errors.next.data',
                            'errors.next.calendar',
                            'errors.next.provider',
                            'errors.next.running',
                        ),
                    )
                else:
                    self.assertEqual(text, '')
        for code in ('bogus-code', None, [], 'operation_failed'):
            self.assertEqual(next_step(code), '')
            self.assertEqual(with_next_step('existing message', code), 'existing message')

    def test_fixed_hints_name_catalog_pages_and_have_no_sensitive_content(self):
        pages = [ui_text('ui.data_page.title'), ui_text('ui.strategy_page.title'), ui_text('ui.backtest_page.title'), ui_text('ui.settings_page.title')]
        for code in COMMON_CODES:
            text = next_step(code)
            self.assertTrue(any(page in text for page in pages))
            for forbidden in ('/', '\\', 'token', 'SECRET', 'OOS', 'holdout', '?' * 3):
                self.assertNotIn(forbidden, text)
            self.assertFalse(any(c.isdigit() for c in text))

    def test_catalog_source_is_unchanged(self):
        # Re-pinned after A1: the only catalogue change is the added paper_manual_order_lock entry.
        # Re-pinned for R1 (PR #76, owner approved): five reconciliation errors and the user_confirmed_consumed
        # entry were added, and unknown_outcome_requires_manual_resolution now points to the new dialog.
        # Re-pinned again (owner approved): the user_confirmed_consumed action names the 進階連線管理 section.
        # Re-pinned for R2 (PR #83 D8, owner approved): finished_request_unmappable is added and the
        # no_resolvable_unknown_request action is shortened; no other entry changes.
        # Owner-approved idea diagnostics append fourteen fixed entries; historical text
        # remains byte-locked by test_error_catalog_b1's original 64-entry digest.
        source = (ROOT / 'quantlab/errors.py').read_text(encoding='utf-8-sig')
        # M4a's complete additive block is pinned independently; reconstruct
        # the original source before applying every historical source digest.
        m4a_start = source.index('# Explicit update/startup boundary failures;')
        m4a_end = source.index('ERROR_LABELS =', m4a_start)
        self.assertEqual(hashlib.sha256(source[m4a_start:m4a_end].encode()).hexdigest(), '129d1eb0bb22076885ae0915cbb778fe0825a6431739fd807161df33aa71a57d')
        source = source[:m4a_start] + source[m4a_end:]
        # Admit exactly the download/import addition, then retain the complete historical digest.
        start = source.index('# Download/import composition;')
        end = source.index('ERROR_LABELS =', start)
        self.assertEqual(hashlib.sha256(source[start:end].encode()).hexdigest(), 'd1cfaabe8de930c49b6b48cebba2b862f142e3454b9ed9c9e8237cdbddba43c5')
        historical = source[:start] + source[end:]
        # Admit exactly the offline-refresh entry (review L6); the historical digest stays.
        added = "    'refresh_endpoint_unreachable': ErrorText('目前離線，登入仍保留', '請在恢復連線後更新登入。'),\n"
        self.assertEqual(historical.count(added), 1)
        historical = historical.replace(added, '')
        self.assertEqual(hashlib.sha256(historical.encode()).hexdigest(), 'a4b2dd8ccefab7cef2fe9c4ec34ccd7613a10f774c7c89825569a2ddca8c2f4c')

    def test_form_failure_is_inline_without_message_box_then_clears(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        form = StrategyForm(page)
        layout.addWidget(form)
        form.fields['fast'].setText('invalid')
        messages = []

        def safe(callback):
            try:
                callback()
            except ValueError:
                messages.append(error_message('validation_failed'))

        host = SimpleNamespace(_safe=safe, _confirm_button=lambda button, callback: callback(), actions=[])
        button = WidgetTools._button(host, layout, 'test', 'test_run', form.build_payload)
        with (
            patch('PySide6.QtWidgets.QMessageBox.question', side_effect=AssertionError('dialog')),
            patch('PySide6.QtWidgets.QMessageBox.warning', side_effect=AssertionError('dialog')),
            patch('PySide6.QtWidgets.QMessageBox.critical', side_effect=AssertionError('dialog')),
        ):
            button.click()
        label = button._error_guidance_label
        self.assertIs(label.parentWidget(), page)
        self.assertEqual(label.text(), with_next_step(error_message('validation_failed'), 'validation_failed'))
        self.assertEqual(messages, [error_message('validation_failed')])
        self.assertEqual(label.objectName(), 'error_next_step')
        self.assertEqual(label.accessibleName(), label.text())
        self.assertTrue(label.wordWrap())
        self.assertFalse(label.isHidden())
        form.fields['fast'].setText('5')
        button.click()
        self.assertEqual(label.text(), '')
        self.assertTrue(label.isHidden())

    def test_private_error_values_are_neutralized_and_toggle_and_run_clear(self):
        page = QWidget()
        page.privacy = SimpleNamespace(enabled=True)
        layout = QVBoxLayout(page)
        button = QPushButton(page)
        layout.addWidget(button)

        def fail():
            raise ValueError('amount 987654 C:/private/account SECRET')

        with self.assertRaises(ValueError):
            run_inline(button, fail, owner=page, layout=layout)
        label = button._error_guidance_label
        self.assertIn(next_step('validation_failed'), label.text())
        for secret in ('987654', 'C:/private', 'account', 'SECRET', error_message('validation_failed')):
            self.assertNotIn(secret, label.text() + label.accessibleName())
        page.privacy.enabled = False
        label._privacy_render()
        self.assertTrue(label.text().startswith(error_message('validation_failed')))
        progress = JobProgress(Mock(), page)
        feedback = JobFeedback(progress, guidance_owner=page)
        feedback.begin('new-run')
        self.assertEqual(label.text(), '')
        label._privacy_render()
        self.assertEqual(label.text(), '')
        clear_inline(SimpleNamespace())

    def test_async_failure_uses_job_code_and_new_run_removes_hint(self):
        progress = JobProgress(Mock())
        feedback = JobFeedback(progress)
        feedback.begin('job')
        host = SimpleNamespace(job_progress=progress, job_feedback=feedback)
        shell = SimpleNamespace(last_operation='test')
        feedback.accept(shell, {'job_id': 'job', 'type': 'error', 'error_code': 'validation_failed'})
        status = AsyncStatus(host=host)
        status.read_job()
        self.assertIn(next_step('validation_failed'), status.label.text())
        self.assertTrue(status.label.wordWrap())
        self.assertTrue(status.label.objectName())
        self.assertEqual(status.label.accessibleName(), status.label.text())
        feedback.begin('next')
        status.read_job()
        self.assertEqual(status.label.text(), ui_text('async.loading'))
        status.set_state('empty')
        self.assertEqual(status.label.text(), ui_text('async.empty'))
        status.set_state('error', error_code='bogus', exception=ValueError('SECRET'))
        self.assertEqual(status.label.text(), ui_text('async.error_unknown'))
        AsyncStatus(host=SimpleNamespace()).read_job()

    def test_explicit_shared_state_clears_across_pages_and_isolates_other_hosts(self):
        state = SimpleNamespace(actions=[])

        def safe(callback):
            try:
                callback()
            except ValueError:
                pass

        host = SimpleNamespace(state=state, _safe=safe)
        tools = WidgetTools(host)
        first, second = QWidget(), QWidget()
        first_layout, second_layout = QFormLayout(first), QVBoxLayout(second)
        fail = Mock(side_effect=ValueError('private values'))
        first_button = tools._button(first_layout, 'test', 'test_first', fail)
        second_button = tools._button(second_layout, 'test', 'test_second', Mock())
        unrelated = SimpleNamespace()
        first_button.click()
        label = first_button._error_guidance_label
        self.assertIs(label.parentWidget(), first)
        self.assertEqual(state._error_guidance_labels, [label])
        self.assertFalse(label.isHidden())
        clear_inline(unrelated)
        self.assertFalse(label.isHidden())
        second_button.click()
        self.assertEqual(label.text(), '')
        self.assertTrue(label.isHidden())
        first_button.click()
        self.assertFalse(label.isHidden())
        feedback = JobFeedback(JobProgress(Mock()), guidance_owner=state)
        feedback.begin('next-run')
        self.assertEqual(label.text(), '')
        self.assertTrue(label.isHidden())

    def test_module_and_eager_name_are_registered(self):
        name = 'desktop_app/components/error_guidance.py'
        self.assertIn(name, UI_PACKAGE_MODULES)
        self.assertEqual(stylesheet_calls((ROOT / name).read_text()), [])
        names = json.loads((ROOT / 'tests/fixtures/desktop_widget_names.json').read_text())
        self.assertIn('error_next_step', names)
        self.assertEqual(names, sorted(set(names)))
