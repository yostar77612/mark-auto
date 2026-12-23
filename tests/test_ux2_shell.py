"""UX-2 PR 1 in the real window with offline facts: top bar, overview order, feedback and shared parts."""

from dataclasses import replace
from datetime import date, datetime, timezone
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QToolButton, QWidget

from desktop_app.features.trading.auto_preflight import REFRESH_SECONDS
from desktop_app.features.trading.shell_parts import ConclusionBar, SelectionActionBar, StatusBadge, WholeOrNothingLabel
from desktop_app.research_session import UnifiedResearch
from desktop_app.shell.theme import apply_theme, style_automatic_controls
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import AutomaticView, UiAction, UiReceipt
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.preflight import PreflightCheck, PreflightView
from quantlab.trading.application.sinopac_contracts import SinopacConnectionView
from quantlab.trading.domain.models import Environment
from tests import test_trading_ui as support

TEXTS = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
BADGES = ('header_environment_badge', 'header_connection_badge', 'header_pnl_badge', 'trading_compact_context')
CHECKS = ('connection', 'account', 'permission', 'ca', 'market', 'service', 'reconciliation')
PAUSED = AutomaticView('PAUSED_WAITING_RESUME', ('program_restarted',))


def checklist(**failed):
    rows = tuple(PreflightCheck(key, 'FAIL', failed[key]) if key in failed else PreflightCheck(key, 'PASS') for key in CHECKS)
    return PreflightView('local-stock', date(2026, 10, 23), datetime.now(timezone.utc), rows, False)


class ShellTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)

    def setUp(self):
        support.TradingUiTests.setUp(self)
        self.window.strategy_error_texts = TEXTS
        self.window.style_automatic_controls = style_automatic_controls

    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)
        self.app.processEvents()
        return state

    def ready(self, **values):
        facts = dict(
            environment=Environment.BROKER_SIMULATION,
            engine_state='RUNNING',
            positions=(),
            issues=(),
            reconciliation_verified=True,
            market_connection='CONNECTED',
            sinopac_connection=SinopacConnectionView(phase='CONNECTED'),
            automatic=AutomaticView('RUNNING', ()),
            preflight=(checklist(),),
        )
        facts.update(values)
        return self.apply(**facts)

    def resize(self, width, height):
        with patch.object(self.window, 'screen', return_value=SimpleNamespace(availableGeometry=lambda: QRect(0, 0, width + 400, height + 400))):
            self.window.resize(width, height)
            for _ in range(4):
                self.app.processEvents()

    def widget(self, name, kind=QWidget):
        found = self.window.findChild(kind, name)
        self.assertIsNotNone(found, name)
        return found

    def right_edge(self, control):
        return control.mapTo(self.window, QPoint(control.width(), 0)).x(), control.mapTo(self.window, QPoint(0, 0)).y()

    def test_stop_all_keeps_the_rightmost_place_on_every_page_and_size(self):
        stop = self.window.automatic_controls.stop
        for width, height in ((911, 512), (1280, 720), (1366, 768), (1920, 1080)):
            places = set()
            self.resize(width, height)
            for environment in (Environment.LOCAL, Environment.BROKER_SIMULATION, Environment.LIVE):
                self.ready(environment=environment)
                for working in (False, True):
                    self.window.show_research_activity(working)
                    for page in range(6):
                        self.window.navigation.setCurrentRow(page)
                        self.app.processEvents()
                        with self.subTest(size=(width, height), environment=environment.value, working=working, page=page):
                            self.assertTrue(stop.isVisible())
                            places.add(self.right_edge(stop))
                            bar = stop.parentWidget()
                            for other in bar.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
                                if other.isVisible() and other is not stop and other.geometry().intersects(QRect(0, stop.y(), bar.width(), stop.height())):
                                    self.assertLess(other.geometry().right(), stop.x(), other.objectName())
            with self.subTest(size=(width, height)):
                self.assertEqual(len({x for x, _ in places}), 1, places)
                self.assertEqual(len({y for _, y in places}), 1, places)
                self.assertGreaterEqual(places.pop()[0], width - 16)  # against the right margin

    def test_the_top_bar_is_low_and_holds_four_clickable_badges(self):
        self.resize(911, 512)
        self.ready()
        stop = self.window.automatic_controls.stop
        for name in BADGES:
            badge = self.widget(name, QToolButton)
            with self.subTest(badge=name):
                self.assertTrue(badge.isVisible())
                self.assertLessEqual(badge.height(), 48)
                self.assertTrue(badge.accessibleName())
                self.assertTrue(badge.text())
                self.assertGreaterEqual(badge.width(), badge.sizeHint().width(), 'no cut off text')
        controls = [self.widget(name) for name in (*BADGES, 'header_auto_resume', 'persistent_stop_all')]
        lows = [control.mapTo(self.window, QPoint(0, control.height())).y() for control in controls]
        highs = [control.mapTo(self.window, QPoint(0, 0)).y() for control in controls]
        self.assertLessEqual(max(lows) - min(highs), 48)
        self.assertEqual(
            [control.mapTo(self.window, QPoint(0, 0)).x() for control in controls], sorted(c.mapTo(self.window, QPoint(0, 0)).x() for c in controls)
        )
        chain, current = [], controls[0]
        for _ in range(40):
            if current in controls or current is stop:
                chain.append(current)
            current = current.nextInFocusChain()
        self.assertEqual(chain[: len(controls)], controls, 'the Tab order follows the screen')

    def test_the_research_line_gives_up_its_room_instead_of_widening_the_window_or_being_cut(self):
        self.assertIsInstance(self.window.research_job, WholeOrNothingLabel)
        label = WholeOrNothingLabel(ui_text('unified.research_job').format(ui_text('header.running')))
        self.addCleanup(label.deleteLater)
        label.ensurePolished()
        self.assertEqual(label.minimumSizeHint().width(), 0, 'it never adds to the narrowest width of the window')

        def painted(width):
            label.resize(width, 30)
            image = label.grab().toImage()
            return len({image.pixel(x, y) for x in range(image.width()) for y in range(image.height())}) > 1

        self.assertTrue(painted(label.sizeHint().width()))
        self.assertFalse(painted(label.sizeHint().width() - 1), 'not a part of the sentence')

    def test_the_live_environment_badge_stays_short(self):
        self.ready(environment=Environment.LIVE)
        badge = self.widget('header_environment_badge', QToolButton)
        self.assertEqual(badge.text(), ui_text('ux2.badge.live'))
        self.assertIn(ui_text('v2.live'), badge.accessibleName())

    def test_each_badge_opens_its_details(self):
        self.ready(issues=(ERROR_TABLE['risk_rejected'].explanation,))
        for name, page in (('header_connection_badge', 5), ('header_pnl_badge', 4)):
            with self.subTest(badge=name):
                self.window.navigation.setCurrentRow(0)
                self.widget(name, QToolButton).click()
                self.assertEqual(self.window.pages.currentIndex(), page)
        for name in ('header_environment_badge', 'trading_compact_context'):
            with self.subTest(badge=name):
                self.widget(name, QToolButton).click()
                self.app.processEvents()
                self.assertTrue(self.window.context_details.isVisible())
                self.assertIn(ERROR_TABLE['risk_rejected'].action, self.widget('context_pending', QLabel).text())
                self.window.context_details.close()
        self.assertEqual(self.facade.commands, [])

    def test_badges_speak_chinese_and_never_show_a_code(self):
        self.ready()
        self.assertEqual(self.widget('header_environment_badge', QToolButton).text(), ui_text('v2.broker_sim'))
        self.assertEqual(self.widget('header_connection_badge', QToolButton).text(), ui_text('dashboard.status.connected'))
        self.assertIn('-15.00', self.widget('header_pnl_badge', QToolButton).text())
        self.apply(financial_facts_verified=False)
        self.assertEqual(self.widget('header_pnl_badge', QToolButton).text(), ui_text('ux2.badge.pnl_unknown'))
        self.apply(environment=Environment.LOCAL, engine_state='CONNECTED')
        self.assertIn(ui_text('dashboard.status.connected'), self.window.automatic_controls.header.text())
        self.assertNotIn('CONNECTED', self.window.automatic_controls.header.text() + self.window.context.text())
        with self.assertLogs('desktop_app.features.trading.conclusion', 'WARNING'):
            self.apply(engine_state='BRAND_NEW')
        for text in (self.window.automatic_controls.header.text(), self.window.context.text(), self.window.dashboard.lights['engine'].text()):
            self.assertIn(ui_text('ux2.unknown_state'), text)
            self.assertNotIn('BRAND_NEW', text)

    def test_the_chatgpt_button_moved_to_the_settings_page(self):
        button = self.widget('unified_chatgpt_connection', QPushButton)
        self.assertIs(button, self.window.chatgpt_button)
        self.assertTrue(self.window.pages.widget(5).isAncestorOf(button))

    def test_research_cancel_shows_only_while_a_job_runs(self):
        label, cancel = self.window.research_job, self.window.cancel_research_button
        self.assertTrue(label.isHidden() and cancel.isHidden())
        host = SimpleNamespace(
            chatgpt_controller=SimpleNamespace(state='', busy=False),
            app_header=SimpleNamespace(refresh=lambda: None, job=QLabel(ui_text('header.idle'))),
            settings_page=SimpleNamespace(assistant_panel=SimpleNamespace(worker=SimpleNamespace(active=False))),
            jobs=SimpleNamespace(active=False),
            job_progress=SimpleNamespace(running=False, cancel_pending=False),
            status=QLabel(),
        )
        session = SimpleNamespace(
            _host=host, _assistant_hint=None, _appearance=('dark', 'red_up'), trading=self.window, panel=SimpleNamespace(job_status=QLabel())
        )
        for running, pending, shown, enabled in (
            (False, False, False, False),
            (True, False, True, True),
            (True, True, True, False),
            (False, False, False, False),
        ):
            with self.subTest(running=running, pending=pending), patch('desktop_app.shell.theme.appearance', return_value=('dark', 'red_up')):
                host.job_progress.running, host.job_progress.cancel_pending = running, pending
                UnifiedResearch.refresh_connection(session)
                self.assertEqual((not label.isHidden(), not cancel.isHidden(), cancel.isEnabled()), (shown, shown, enabled))

    def order(self, names):
        page = self.window.pages.widget(0).widget()
        return [self.widget(name).mapTo(page, QPoint(0, 0)).y() for name in names]

    def test_overview_reads_conclusion_figures_items_and_checklist_from_the_top(self):
        self.resize(1366, 768)
        self.ready(issues=(ERROR_TABLE['risk_rejected'].explanation,))
        tops = self.order(('overview_conclusion', 'overview_key_pnl', 'pending_issue_details', 'preflight_summary', 'overview_dashboard'))
        self.assertEqual(tops, sorted(tops))
        self.assertTrue(self.widget('overview_daily_summary').isHidden())

    def test_key_figures(self):
        self.ready(automatic=AutomaticView('RUNNING', (), next_session_at=datetime(2026, 10, 26, 1, 0, tzinfo=timezone.utc)))
        for name, caption, value in (
            ('pnl', 'dashboard.today.net_pnl', '-15.00'),
            ('positions', 'u4.position_count', '0'),
            ('strategies', 'u4.active_strategies', '0'),
            ('next_action', 'ux2.figure.next_action', '10/26 09:00'),
        ):
            with self.subTest(figure=name):
                self.assertEqual(self.widget('overview_key_' + name, QLabel).text(), ui_text(caption) + '\n' + value)

    def test_the_automatic_status_table_stays_on_the_trading_page_only(self):
        self.ready()
        self.window.navigation.setCurrentRow(0)
        self.app.processEvents()
        for name in ('overview_automatic_status', 'overview_daily_intents'):
            self.assertFalse(self.widget(name).isVisible(), name)
        self.window.navigation.setCurrentRow(3)
        self.app.processEvents()
        for name in ('trading_automatic_status', 'trading_daily_intents'):
            self.assertTrue(self.widget(name).isVisible(), name)

    def conclusion_bar(self):
        bar = self.widget('overview_conclusion', ConclusionBar)
        return bar.kind(), bar.sentence.text(), bar.button

    def test_conclusion_bar_shows_each_state_with_its_button(self):
        self.ready()
        kind, text, button = self.conclusion_bar()
        self.assertEqual((kind, text, button.isHidden()), ('ready', ui_text('ux2.conclusion.ready'), True))
        self.ready(automatic=PAUSED, reconciliation_verified=False, preflight=())
        kind, text, button = self.conclusion_bar()
        self.assertEqual((kind, button.text()), ('paused', ui_text('ux2.action.prepare')))
        self.assertIn(ERROR_TABLE['program_restarted'].explanation, text)
        self.assertIn(text, button.parentWidget().accessibleName())
        with patch('desktop_app.features.trading.preparation_dialog.open_preparation') as opened:
            button.click()
        opened.assert_called_once_with(self.window)
        self.ready(issues=(ERROR_TABLE['risk_rejected'].explanation,))
        kind, _, button = self.conclusion_bar()
        self.assertEqual((kind, button.text()), ('pending', ui_text('ux2.action.pending')))
        self.window.show()
        button.click()
        self.app.processEvents()
        self.assertTrue(self.window.issue_details.hasFocus())
        self.ready(positions=support.state_fixture().positions, reconciliation_verified=False)
        kind, text, button = self.conclusion_bar()
        self.assertEqual((kind, text, button.text()), ('emergency', ui_text('ux2.conclusion.emergency'), ui_text('ux2.action.positions')))
        button.click()
        self.assertEqual(self.window.pages.currentIndex(), 3)
        self.ready(automatic=AutomaticView('WAITING_SESSION', ()))
        self.assertEqual(self.conclusion_bar()[0], 'closed')
        self.assertEqual(self.facade.commands, [])

    def test_the_item_list_is_hidden_when_nothing_is_open(self):
        title = self.widget('dashboard_issues_title', QLabel)
        self.ready()
        self.assertTrue(self.window.issue_details.isHidden() and title.isHidden())
        self.ready(issues=(ERROR_TABLE['risk_rejected'].explanation,))
        self.assertFalse(self.window.issue_details.isHidden() or title.isHidden())
        self.assertIn(ERROR_TABLE['risk_rejected'].action, self.window.issue_details.item(0).text())

    def test_an_engine_that_stops_answering_is_never_ready(self):
        self.ready()
        self.facade.failure = True
        self.window.refresh()
        self.drain()
        self.assertEqual(self.conclusion_bar()[0], 'pending')
        self.assertEqual(self.widget('header_connection_badge', QToolButton).text(), ui_text('ux2.connection.unreachable'))
        self.facade.failure = False
        self.window.refresh()
        self.drain()
        self.assertEqual(self.conclusion_bar()[0], 'ready')

    def test_only_a_current_preview_counts_as_a_check(self):
        state = self.ready(preflight=())
        self.assertEqual(self.conclusion_bar()[0], 'pending')
        controls, now = self.window.automatic_controls, [1000.0]
        with patch('desktop_app.features.trading.automatic_status.monotonic', lambda: now[0]):
            receipt = UiReceipt(True, 'completed', '', '', checklist())
            controls.received(SimpleNamespace(action=UiAction.PREVIEW_PREFLIGHT, account_ref=state.account_ref), state, receipt)
            self.apply()
            self.assertEqual(self.conclusion_bar()[0], 'ready')
            now[0] += REFRESH_SECONDS * 3 + 1
            self.apply()
            self.assertEqual(self.conclusion_bar()[0], 'pending', 'a preview nobody renewed has expired')

    def test_checklist_collapses_when_all_pass_and_opens_only_failures(self):
        controls = self.window.automatic_controls
        summary = self.widget('preflight_summary', QLabel)
        for failed, expected, shown in (
            (None, ui_text('ux2.preflight.missing'), ()),
            ({}, ui_text('ux2.preflight.passed'), ()),
            ({'market': 'preflight_market'}, ui_text('ux2.preflight.failed').format(1), ('market',)),
        ):
            with self.subTest(failed=failed):
                self.ready(preflight=() if failed is None else (checklist(**failed),))
                self.assertEqual(summary.text(), expected)
                self.assertEqual(tuple(key for key, label in controls.checks.items() if not label.isHidden()), shown)
                self.assertFalse(controls.check_button.isHidden())

    def test_no_reading_or_navigation_records_a_checklist(self):
        from desktop_app.features.trading.auto_preflight import AutoPreflight

        now = [0.0]
        self.window.auto_preflight = AutoPreflight(lambda: now[0])
        self.ready(preflight=())
        for page in (0, 3, 0):
            self.window.navigation.setCurrentRow(page)
            for name in BADGES:
                self.widget(name, QToolButton).click()
                self.window.context_details.close()
            self.window.navigation.setCurrentRow(page)
            now[0] += REFRESH_SECONDS + 1
            self.window.refresh()
            self.drain()
        self.assertEqual({command.action for command in self.facade.commands}, {UiAction.PREVIEW_PREFLIGHT})

    def feedback(self):
        bar = self.widget('trading_feedback_bar')
        return bar.isVisible(), self.widget('trading_feedback', QLabel).text()

    def test_the_answer_of_a_command_is_readable_on_the_current_page_and_can_be_closed(self):
        self.window.navigation.setCurrentRow(3)
        self.assertFalse(self.feedback()[0])
        with patch.object(self.window, '_confirm', return_value=True):
            self.window.stop_button.click()
        self.drain()
        self.assertEqual(self.feedback(), (True, self.window.notice.text()))
        self.widget('trading_feedback_close', QToolButton).click()
        self.assertFalse(self.feedback()[0])

    def test_the_lost_connection_line_leaves_with_the_next_good_reading(self):
        self.facade.failure = True
        self.window.refresh()
        self.drain()
        self.assertTrue(self.feedback()[0])
        self.facade.failure = False
        self.window.refresh()
        self.drain()
        self.assertFalse(self.feedback()[0])

    def test_a_press_during_the_reading_of_the_state_is_refused_in_sight_and_not_sent_later(self):
        gate, read = threading.Event(), self.facade.snapshot
        with patch.object(self.facade, 'snapshot', side_effect=lambda: (gate.wait(3), read())[1]):
            self.window._run(None)
            self.window.reconcile_button.click()
            self.assertEqual(self.feedback(), (True, ui_text('ux2.not_sent')))
            gate.set()
            self.drain()
        self.assertEqual(self.facade.commands, [])
        self.assertEqual(self.feedback(), (True, ui_text('ux2.not_sent')))

    def test_a_refusal_is_not_hidden_by_the_answer_of_the_command_that_was_running(self):
        gate, send = threading.Event(), self.facade.execute
        with patch.object(self.facade, 'execute', side_effect=lambda command: (gate.wait(3), send(command))[1]):
            self.window.reconcile_button.click()
            self.window.resume_button.click()
            self.assertEqual(self.feedback(), (True, ui_text('ux2.not_sent')))
            gate.set()
            self.drain()
        self.assertEqual([command.action for command in self.facade.commands], [UiAction.RECONCILE])
        self.assertEqual(self.feedback(), (True, self.window.notice.text() + ' ' + ui_text('ux2.not_sent')))

    def test_shell_styles_come_with_the_application_theme(self):
        apply_theme(self.window)
        for selector in ('overview_conclusion', 'shellBadge', 'trading_feedback_bar'):
            self.assertIn(selector, self.window.styleSheet())
        other = QWidget()
        self.addCleanup(other.deleteLater)
        apply_theme(other)
        self.assertNotIn('overview_conclusion', other.styleSheet())


class SharedPartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_badge(self):
        pressed = []
        badge = StatusBadge('probe_badge', lambda: pressed.append(True))
        self.addCleanup(badge.deleteLater)
        badge.show_status('已連線', '連線：已連線', 'success')
        self.assertEqual((badge.text(), badge.accessibleName(), badge.property('tone')), ('已連線', '連線：已連線', 'success'))
        badge.click()
        self.assertEqual(pressed, [True])

    def test_conclusion_bar_sends_its_action_key(self):
        bar = ConclusionBar('probe_conclusion')
        self.addCleanup(bar.deleteLater)
        asked = []
        bar.requested.connect(asked.append)
        bar.show_conclusion('paused', '已暫停', 'prepare', '準備')
        bar.button.click()
        bar.show_conclusion('ready', '可以交易')
        self.assertEqual((asked, bar.kind(), bar.button.isHidden()), (['prepare'], 'ready', True))

    def test_selection_bar_names_the_selected_row_and_hides_without_one(self):
        bar = SelectionActionBar('probe_selection')
        self.addCleanup(bar.deleteLater)
        action = QPushButton('停用')
        bar.add_action(action)
        self.assertTrue(bar.isHidden())
        bar.show_selection('台積電波段')
        self.assertFalse(bar.isHidden())
        self.assertIn('台積電波段', bar.caption.text())
        self.assertIs(action.parentWidget(), bar)
        bar.show_selection('')
        self.assertTrue(bar.isHidden())


if __name__ == '__main__':
    unittest.main()
