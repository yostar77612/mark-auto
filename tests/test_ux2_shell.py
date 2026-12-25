"""UX-2 PR 1 in the real window with offline facts: top bar, overview order, feedback and shared parts."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import threading
from time import monotonic
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QScrollArea, QToolButton, QWidget

from desktop_app.features.trading import conclusion
from desktop_app.features.trading.auto_preflight import REFRESH_SECONDS
from desktop_app.features.trading.shell_parts import ConclusionBar, SelectionActionBar, StatusBadge, WholeOrNothingLabel
from desktop_app.research_session import UnifiedResearch
from desktop_app.shell.theme import apply_theme, style_automatic_controls
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import AutomaticView, MarketHealthView, OverviewMarketSummary, UiAction, UiReceipt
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
            quote_status='FRESH',
            markets=tuple(replace(row, availability='FRESH') for row in self.window.state.markets),
            market_health=OverviewMarketSummary((MarketHealthView('TWSE:2330', 'LIVE'),)),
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

    def test_the_automatic_status_stays_readable_at_the_narrowest_width(self):
        apply_theme(self.window)
        header, job, stop = self.window.automatic_controls.header, self.window.research_job, self.window.automatic_controls.stop
        for width in (910, 911, 1280, 1366):
            self.resize(width, 512)
            places = set()
            for code, short in (('PAUSED_WAITING_RESUME', 'paused'), ('WAITING_SESSION', 'waiting'), ('RUNNING', 'running')):
                self.ready(daily_pnl=Decimal('0'), automatic=AutomaticView(code, ()))  # every offscreen digit is a full square
                for working in (False, True):
                    job.setText(ui_text('unified.research_job').format(ui_text('header.running')))
                    self.window.show_research_activity(working)
                    self.app.processEvents()
                    with self.subTest(width=width, state=code, working=working):
                        self.assertIn(header.shown_text(), (header.text(), ui_text('ux2.short.' + short)))
                        self.assertIn(header.text(), header.toolTip())
                        self.assertIn(header.text(), header.accessibleName())
                        self.assertIn(job.text(), self.window.cancel_research_button.toolTip())
                        self.assertEqual(self.window.width(), width)
                        for name in BADGES:
                            badge = self.widget(name, QToolButton)
                            self.assertGreaterEqual(badge.width(), badge.sizeHint().width(), name)
                        places.add(self.right_edge(stop))
            self.assertEqual(len(places), 1, places)

    def test_a_short_form_is_painted_whole_or_not_at_all(self):
        for keep in (False, True):
            label = WholeOrNothingLabel('a rather long line', keep_short=keep)
            self.addCleanup(label.deleteLater)
            label.set_short('brief')
            label.ensurePolished()
            room = label.sizeHint().width() - label.fontMetrics().horizontalAdvance('a rather long line') + label.fontMetrics().horizontalAdvance('brief')
            self.assertEqual(label.minimumSizeHint().width(), room if keep else 0)
            for width, shown in ((label.sizeHint().width(), 'a rather long line'), (label.sizeHint().width() - 1, 'brief'), (room, 'brief'), (room - 1, '')):
                with self.subTest(keep=keep, width=width):
                    label.resize(width, 30)
                    self.assertEqual(label.shown_text(), shown)
                    image = label.grab().toImage()
                    colours = {image.pixel(x, y) for x in range(image.width()) for y in range(image.height())}
                    self.assertEqual(len(colours) > 1, bool(shown))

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
        # Each unknown code is logged once a process: another module may have shown this one before.
        with patch.object(conclusion, '_logged', set()), self.assertLogs('desktop_app.features.trading.conclusion', 'WARNING'):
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
        self.ready(automatic=PAUSED)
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
        shut = OverviewMarketSummary((MarketHealthView('TWSE:2330', 'CLOSED'),))
        self.ready(automatic=AutomaticView('WAITING_SESSION', ()), market_health=shut)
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

    def prepare_button(self):
        return self.widget('overview_conclusion_prepare', QPushButton)

    def test_the_preparation_stays_reachable_next_to_a_more_urgent_answer(self):
        self.ready()
        self.assertTrue(self.prepare_button().isHidden())
        self.ready(automatic=PAUSED, positions=support.state_fixture().positions, reconciliation_verified=False)
        self.assertEqual(self.conclusion_bar()[0], 'emergency')
        self.assertEqual(self.prepare_button().text(), ui_text('ux2.action.prepare'))
        with patch('desktop_app.features.trading.preparation_dialog.open_preparation') as opened:
            self.prepare_button().click()
        opened.assert_called_once_with(self.window)
        self.ready(automatic=PAUSED, issues=(ERROR_TABLE['state_conflict'].explanation,))
        self.assertEqual((self.conclusion_bar()[0], self.prepare_button().isHidden()), ('pending', False))
        self.ready(automatic=PAUSED)
        self.assertEqual(self.conclusion_bar()[0], 'paused')
        self.assertTrue(self.prepare_button().isHidden(), 'the one button already is the preparation')
        for environment in (Environment.LOCAL, Environment.LIVE):
            self.ready(environment=environment, automatic=PAUSED, issues=(ERROR_TABLE['state_conflict'].explanation,))
            self.assertTrue(self.prepare_button().isHidden(), environment.value)
        self.assertEqual(self.facade.commands, [])

    def test_the_sentence_the_badge_and_the_list_count_the_same_items(self):
        self.ready(issues=(ERROR_TABLE['risk_rejected'].explanation,), engine_state='STOPPED', preflight=(checklist(permission='preflight_permission'),))
        count = self.window.issue_details.count()
        self.assertEqual(count, 3)
        self.assertEqual(self.conclusion_bar()[1], ui_text('ux2.conclusion.pending').format(count))
        self.assertEqual(self.widget('trading_compact_context', QToolButton).text(), ui_text('ux2.badge.pending').format(count))
        top = self.order(('pending_issue_details', 'dashboard_red_summary', 'overview_dashboard'))
        self.assertGreaterEqual(top[1], top[2], 'the red status line belongs to the status lights, not above the one list')

    def test_the_item_next_step_points_at_a_visible_button(self):
        self.window.show()
        self.ready(issues=(ERROR_TABLE['outcome_unknown'].explanation,))
        button = self.widget('overview_reconcile', QPushButton)
        self.assertEqual(button.text(), ui_text('v2.reconcile'))
        self.assertTrue(button.isVisible() and button.isEnabled())
        self.assertIn(button.text(), self.window.issue_details.item(0).text())

    def test_the_list_is_left_alone_while_nothing_changes_and_keeps_the_selection_when_it_does(self):
        one, two = ERROR_TABLE['risk_rejected'].explanation, ERROR_TABLE['api_key_expired'].explanation
        self.ready(issues=(one, two))
        items = self.window.issue_details
        items.setCurrentRow(1)
        kept, chosen = items.item(1), items.item(1).text()
        self.ready(issues=(one, two))
        self.assertIs(items.item(1), kept)
        self.ready(issues=(ERROR_TABLE['journal_failed'].explanation, one, two))
        self.assertEqual(items.currentItem().text(), chosen)
        self.assertTrue(items.currentItem().isSelected())

    def test_the_connection_badge_follows_the_market_connection(self):
        badge = self.widget('header_connection_badge', QToolButton)
        self.ready()
        self.assertEqual(badge.text(), ui_text('dashboard.status.connected'))
        self.ready(market_connection='DISCONNECTED')
        self.assertEqual(badge.text(), ui_text('ux2.connection.market').format(ui_text('dashboard.status.disconnected')))
        self.assertEqual(badge.property('tone'), 'danger')

    def test_the_badges_carry_units_and_the_live_environment_is_red(self):
        self.ready(daily_pnl=Decimal('1250'))
        badge = self.widget('header_pnl_badge', QToolButton)
        self.assertEqual(badge.text(), ui_text('ux2.badge.pnl').format('+1,250.00'))
        self.assertIn('元', badge.text())
        self.ready(daily_pnl=Decimal('-15'))
        self.assertEqual(badge.text(), ui_text('ux2.badge.pnl').format('-15.00'))
        self.ready(daily_pnl=Decimal('0'))
        self.assertEqual(badge.text(), ui_text('ux2.badge.pnl').format('0.00'))
        self.ready(environment=Environment.LIVE)
        self.assertEqual(self.widget('header_environment_badge', QToolButton).property('tone'), 'danger')

    def test_no_badge_is_cut_at_the_narrowest_width_with_long_facts(self):
        # Without installed fonts every offscreen glyph is a full square, so these widths are far above the real ones.
        apply_theme(self.window)
        self.resize(911, 512)
        for environment in (Environment.LIVE, Environment.BROKER_SIMULATION):
            self.ready(
                environment=environment,
                daily_pnl=Decimal('-1250'),
                issues=tuple(f'item {number}' for number in range(12)),
                automatic=AutomaticView('WAITING_SESSION', ()),
                market_connection='DISCONNECTED',
            )
            self.app.processEvents()
            for name in BADGES:
                badge = self.widget(name, QToolButton)
                with self.subTest(environment=environment.value, badge=name):
                    self.assertGreaterEqual(badge.width(), badge.sizeHint().width())
            stop = self.window.automatic_controls.stop
            self.assertLessEqual(self.right_edge(stop)[0], 911)
            self.assertLessEqual(self.window.width(), 911)

    def test_the_top_stop_button_keeps_its_wording_per_environment(self):
        stop = self.window.automatic_controls.stop
        for environment, key in ((Environment.BROKER_SIMULATION, 'u4.stop_all'), (Environment.LIVE, 'm2t.live_stop'), (Environment.LOCAL, 'u4.stop_all')):
            self.ready(environment=environment)
            self.assertEqual(stop.text(), ui_text(key), environment.value)

    def test_the_detail_dialog_scrolls(self):
        for name in ('context_pending', 'trading_notice'):
            label = self.window.context_pending if name == 'context_pending' else self.window.notice
            parent = label.parentWidget()
            while parent is not None and not isinstance(parent, QScrollArea):
                parent = parent.parentWidget()
            self.assertIsNotNone(parent, name)
        self.assertTrue(self.window.context_details.isAncestorOf(self.window.context_pending))

    def test_showing_the_message_line_moves_nothing(self):
        self.window.show()
        self.resize(1366, 768)
        self.ready()
        watched = [self.widget(name) for name in ('persistent_stop_all', 'overview_conclusion', 'overview_stop', 'trading_navigation')]

        def places():
            self.app.processEvents()
            return [(control.mapTo(self.window, QPoint(0, 0)), control.size()) for control in watched]

        before = places()
        self.window.feedback_bar.show_message(ui_text('ux2.not_sent'))
        self.app.processEvents()
        bar = self.window.feedback_bar
        line_end = bar.mapTo(self.window, QPoint(0, bar.height())).y()
        self.assertLessEqual(line_end, self.widget('trading_navigation').mapTo(self.window, QPoint(0, 0)).y(), 'one line covers nothing')
        for text in (ui_text('ux2.not_sent'), ui_text('ux2.not_sent') * 6, ''):
            self.window.feedback_bar.show_message(text)
            self.assertEqual(places(), before, len(text))
        self.window.feedback_bar.show_message(ui_text('ux2.not_sent') * 6)
        self.app.processEvents()
        label = self.widget('trading_feedback', QLabel)
        self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()), 'a long message is not cut')
        self.assertLessEqual(bar.geometry().right(), bar.parentWidget().width())

    def test_the_answer_of_a_stop_carries_no_other_refusal(self):
        read_gate, snapshot = threading.Event(), self.facade.snapshot
        stop_gate, send = threading.Event(), self.facade.execute

        def execute(command):
            stop_gate.wait(3)
            return send(command)

        def read():
            if threading.current_thread() is not threading.main_thread() and not read_gate.is_set():
                read_gate.wait(3)
            return snapshot()

        with (
            patch.object(self.facade, 'snapshot', side_effect=read),
            patch.object(self.facade, 'execute', side_effect=execute),
            patch.object(self.window, '_confirm', return_value=True),
        ):
            self.window._run(None)  # a reading is running
            self.window.reconcile_button.click()
            self.assertEqual(self.feedback(), (True, ui_text('ux2.not_sent')))
            self.window.automatic_controls.stop.click()
            self.window.automatic_controls.stop.click()
            self.assertEqual(self.feedback(), (True, ui_text('ux2.stop_already_sent')))
            read_gate.set()
            stop_gate.set()
            self.drain()
        self.assertEqual([command.action for command in self.facade.commands], [UiAction.STOP_NEW], 'no second path was opened')
        self.assertNotIn(ui_text('ux2.not_sent'), self.feedback()[1])

    def test_a_stop_answer_stays_clean_when_the_stop_went_first(self):
        gate, send = threading.Event(), self.facade.execute
        with (
            patch.object(self.facade, 'execute', side_effect=lambda command: (gate.wait(3), send(command))[1]),
            patch.object(self.window, '_confirm', return_value=True),
        ):
            self.window.stop_button.click()
            self.window.reconcile_button.click()
            self.assertEqual(self.feedback(), (True, ui_text('ux2.not_sent')))
            gate.set()
            self.drain()
        self.assertEqual(self.feedback(), (True, self.window.notice.text()))

    def test_an_answer_after_the_stop_does_not_repeat_what_the_stop_refused(self):
        reconcile_gate, stop_gate, send = threading.Event(), threading.Event(), self.facade.execute

        def execute(command):
            (stop_gate if command.action is UiAction.STOP_NEW else reconcile_gate).wait(5)
            if command.action is UiAction.STOP_NEW and lost:
                raise RuntimeError('no answer')
            return send(command)

        for lost in (False, True):
            reconcile_gate.clear()
            stop_gate.clear()
            sent = len(self.facade.commands)
            with self.subTest(lost=lost), patch.object(self.facade, 'execute', side_effect=execute), patch.object(self.window, '_confirm', return_value=True):
                self.window.reconcile_button.click()
                self.window.automatic_controls.stop.click()
                self.window.resume_button.click()
                self.assertEqual(self.feedback(), (True, ui_text('ux2.not_sent_stop')))
                stop_gate.set()
                deadline = monotonic() + 5
                while self.window._priority_operation is not None and monotonic() < deadline:
                    self.app.processEvents()
                self.assertIsNotNone(self.window._operation, 'the reconciliation still runs')
                reconcile_gate.set()
                self.drain()
                self.assertEqual(self.feedback(), (True, self.window.notice.text()))
                expected = [UiAction.RECONCILE] if lost else [UiAction.STOP_NEW, UiAction.RECONCILE]
                self.assertEqual([command.action for command in self.facade.commands[sent:]], expected, 'nothing else was sent')

    def test_a_refusal_is_forgotten_once_the_next_command_runs(self):
        gate, send = threading.Event(), self.facade.execute
        with patch.object(self.facade, 'execute', side_effect=lambda command: (gate.wait(3), send(command))[1]):
            self.window.reconcile_button.click()
            self.window.resume_button.click()
            gate.set()
            self.drain()
            self.window.reconcile_button.click()
            self.drain()
        self.assertEqual(self.feedback(), (True, self.window.notice.text()))

    def test_another_context_takes_its_message_line_with_it(self):
        self.window.reconcile_button.click()
        self.drain()
        self.assertTrue(self.feedback()[0])
        self.apply(context_id='another-book', context_epoch=self.window.state.context_epoch + 1)
        self.assertFalse(self.feedback()[0])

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
