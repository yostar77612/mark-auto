"""UX-2 section 6: five settings tabs, one save and one unsaved draft each, and a question before leaving a draft."""

from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from itertools import product
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QComboBox, QLabel, QLineEdit, QMessageBox, QPushButton, QWidget

from desktop_app.features.trading.settings_tabs import KEYS, open_settings
from desktop_app.features.trading.wizard import StrategyWizard
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import (
    AccountRiskLimits,
    AccountRiskView,
    SinopacConnectionSettings,
    UiAction,
    UiReceipt,
)
from quantlab.trading.domain.models import Environment
from tests import test_sinopac_window_ui as sinopac
from tests.test_layout_items import pinned_items
from tests.test_sinopac_panel_ui import connected_view

ACCEPTED = SinopacConnectionSettings(key_ref='MarkAuto/v2/broker/accepted', fee_discount=Decimal('0.6'), minimum_fee=Decimal('1'))
DRAFT_KEY = 'MarkAuto/v2/broker/draft'
RISK = AccountRiskView('local-stock', AccountRiskLimits('local-stock', Decimal('0.1'), Decimal('100000'), 3), None, Decimal('10000'), 0, False)


def type_into(field, text):
    field.setFocus()
    field.selectAll()
    QTest.keyClicks(field, text)


class SettingsTabTests(unittest.TestCase):
    setUpClass = classmethod(sinopac.SinopacWindowUiTests.setUpClass.__func__)
    drain = sinopac.SinopacWindowUiTests.drain

    def setUp(self):
        sinopac.SinopacWindowUiTests.setUp(self)
        self.window.resize(1366, 768)
        self.window.show()
        self.apply(sinopac_connection=replace(connected_view(), settings=ACCEPTED), account_risks=(RISK,))
        self.tabs = self.window.settings_tabs
        self.panel = self.window.broker_panel
        # No question may ever open a real dialog here; every one is recorded and answered.
        self.asked, self.leave = [], True
        self.confirm = patch.object(self.window, '_confirm', side_effect=lambda text: self.asked.append(text) or self.leave)
        self.confirm.start()

    def tearDown(self):
        self.leave = True
        sinopac.SinopacWindowUiTests.tearDown(self)

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)
        self.app.processEvents()

    @contextmanager
    def answer(self, leave):
        previous, self.leave = self.leave, leave
        try:
            yield
        finally:
            self.leave = previous

    def show_tab(self, key):
        self.tabs.widget.setCurrentIndex(KEYS.index(key))
        self.app.processEvents()

    def click_tab(self, key):
        bar = self.tabs.widget.tabBar()
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(KEYS.index(key)).center())
        self.app.processEvents()

    def click_page(self, row):
        item = self.window.navigation.item(row)
        QTest.mouseClick(self.window.navigation.viewport(), Qt.MouseButton.LeftButton, pos=self.window.navigation.visualItemRect(item).center())
        QTest.qWait(20)  # the question is asked after the click is over
        self.app.processEvents()

    def click(self, control):
        self.assertTrue(control.isVisibleTo(self.window) and control.isEnabled(), control.objectName())
        self.window.pages.widget(5).ensureWidgetVisible(control)
        self.app.processEvents()
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        self.drain()

    def dirty_tab(self, key):
        if key == 'connection':
            type_into(self.panel.key_ref, DRAFT_KEY)
        elif key == 'fees':
            type_into(self.panel.fee_discount, '0.25')
        else:
            self.window.advanced.setChecked(True)
            type_into(self.window.stock_budget, '55000')

    def marked(self):
        return tuple(key for index, key in enumerate(KEYS) if self.tabs.widget.tabText(index) != ui_text('ux2.settings.tab.' + key))

    def test_five_tabs_in_order_and_each_holds_its_existing_content(self):
        self.assertEqual([self.tabs.widget.tabText(i) for i in range(self.tabs.widget.count())], ['連線', '帳戶與風控', '費用', '通知', '備份與更新'])
        window, panel = self.window, self.panel
        for key, controls in (
            ('connection', (panel.environment, panel.key_ref, panel.key_expiry, panel.save_connect, panel.certificate_group, window.chatgpt_button)),
            ('account', (window.environment, window.account, window.advanced, window.stock_budget, window.account_risk_controls.save)),
            ('fees', (panel.fee_discount, panel.minimum_fee, panel.tmf_fee, panel.mxf_fee, panel.fee_save)),
            ('backup', (window.legacy_recovery_button, window.shutdown_button, window.close_ui_button)),
        ):
            for control in controls:
                with self.subTest(tab=key, control=control.objectName()):
                    self.assertTrue(self.tabs.widget.widget(KEYS.index(key)).isAncestorOf(control))
                    self.show_tab(key)
                    if control not in (window.stock_budget,):
                        self.assertTrue(control.isVisibleTo(window))
        self.assertFalse(panel.fee_group.isCheckable())

    def test_the_notification_tab_states_its_status_and_offers_no_control(self):
        from desktop_app.features.trading.notification_settings import NotificationSettings

        page = self.tabs.widget.widget(KEYS.index('notifications'))
        container = page.findChild(QWidget, 'settings_notification_container')
        self.assertIs(container.layout(), self.window.notification_settings_layout)
        self.assertEqual(self.window.notification_settings_layout.count(), 1)
        sections = page.findChildren(NotificationSettings)
        self.assertEqual(len(sections), 1)
        section = sections[0]
        self.assertIs(section, self.window.notification_settings)
        self.assertFalse(any(lbl.text() == ui_text('ux2.settings.notifications_empty') for lbl in page.findChildren(QLabel)))
        self.assertEqual(page.findChildren(QAbstractButton), [section.windows, section.alert_windows])
        self.assertEqual(page.findChildren(QLineEdit) + page.findChildren(QComboBox), [])
        self.show_tab('notifications')
        self.assertTrue(section.windows.isVisibleTo(self.window))
        self.assertTrue(section.windows.isChecked())
        self.assertTrue(section.alert_windows.isVisibleTo(self.window))
        self.assertTrue(section.alert_windows.isChecked())
        saved: list[list[str]] = []
        self.window.notice_desk._save = lambda values: saved.append(list(values))
        section.windows.setChecked(False)
        self.assertFalse(self.window.notice_desk.windows_enabled)
        self.assertEqual(saved, [['off']])
        self.assertEqual(section.status.text(), '')
        section.windows.setChecked(True)
        self.assertTrue(self.window.notice_desk.windows_enabled)
        self.assertEqual(saved, [['off'], []])
        self.assertEqual(section.status.text(), '')

    def test_marks_follow_exactly_the_tabs_whose_fields_differ_from_what_is_saved(self):
        self.assertEqual((self.marked(), self.tabs.unsaved()), ((), ()))
        for dirtied in (('connection',), ('account',), ('fees',), ('connection', 'fees'), ('connection', 'account', 'fees')):
            with self.subTest(dirtied=dirtied):
                for key in dirtied:
                    self.dirty_tab(key)
                self.assertEqual((self.marked(), self.tabs.unsaved()), (dirtied, dirtied))
                # Typing the saved value back is not a change any more.
                type_into(self.panel.key_ref, ACCEPTED.key_ref)
                type_into(self.panel.fee_discount, '0.60')
                type_into(self.window.stock_budget, str(self.window.state.settings.stock_allocation))
                self.assertEqual((self.marked(), self.tabs.unsaved()), ((), ()))

    def test_the_account_risk_draft_marks_the_account_tab_until_it_is_accepted(self):
        controls = self.window.account_risk_controls
        type_into(controls.order, '80000')
        self.assertEqual(self.marked(), ('account',))

        def accept(command):
            self.facade.commands.append(command)
            limits = command.account_risk
            self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, account_risks=(replace(RISK, limits=limits),))
            return UiReceipt(True, 'completed', '')

        with patch.object(self.facade, 'execute', side_effect=accept):
            self.show_tab('account')
            self.click(controls.save)
        self.tabs.refresh()
        self.assertEqual(self.marked(), ())

    def test_each_save_takes_its_own_tab_and_keeps_the_draft_of_the_other(self):
        for first, second in (('connection', 'fees'), ('fees', 'connection')):
            with self.subTest(first=first):
                self.apply(sinopac_connection=replace(connected_view(self.panel.view.revision + 1), settings=ACCEPTED))
                self.dirty_tab('connection')
                self.dirty_tab('fees')
                self.dirty_tab('account')
                drafts = {'connection': replace(ACCEPTED, key_ref=DRAFT_KEY), 'fees': replace(ACCEPTED, fee_discount=Decimal('0.25'))}
                both = replace(ACCEPTED, key_ref=DRAFT_KEY, fee_discount=Decimal('0.25'))
                buttons = {'connection': self.panel.save_connect, 'fees': self.panel.fee_save}
                with self.answer(True):
                    self.show_tab(first)
                    self.click(buttons[first])
                    self.assertEqual(self.facade.commands[-1].sinopac_settings, drafts[first])
                    self.assertEqual(self.marked(), ('account', second) if second == 'fees' else (second, 'account'))
                    self.assertEqual(self.panel.key_ref.text(), DRAFT_KEY)
                    self.assertEqual(self.panel.fee_discount.text(), '0.25')
                    # The first save reconnects; both buttons wait until that is over.
                    self.assertFalse(buttons[second].isEnabled())
                    accepted = self.facade.state.sinopac_connection
                    self.apply(sinopac_connection=replace(accepted, phase='CONNECTED', revision=accepted.revision + 1))
                    self.show_tab(second)
                    self.click(buttons[second])
                self.assertEqual(self.facade.commands[-1].sinopac_settings, both)
                self.assertEqual(self.marked(), ('account',))
                self.assertEqual(self.window.stock_budget.text(), '55000')

    def test_a_refused_save_keeps_the_draft_and_its_mark(self):
        self.facade.reject_connection = True
        for key, button in (('connection', self.panel.save_connect), ('fees', self.panel.fee_save)):
            with self.subTest(tab=key):
                self.dirty_tab(key)
                self.show_tab(key)
                with self.answer(True):
                    self.click(button)
                self.assertIn(key, self.marked())
        self.assertEqual((self.panel.key_ref.text(), self.panel.fee_discount.text()), (DRAFT_KEY, '0.25'))

    def test_an_invalid_fee_sends_nothing_and_does_not_block_the_connection_save(self):
        self.show_tab('fees')
        type_into(self.panel.fee_discount, 'x')
        sent = len(self.facade.commands)
        self.click(self.panel.fee_save)
        self.assertEqual(len(self.facade.commands), sent)
        connected = ui_text('m2.connection.connected') + ' · ' + ui_text('v2.broker_sim')
        lines = (ui_text('m2.connection.invalid'), ui_text('ux2.settings.fees_unsaved'), ui_text('ux2.settings.connection_now').format(connected))
        self.assertEqual(self.panel.fee_status.text(), '\n'.join(lines))
        self.assertTrue(self.panel.fee_status.isVisibleTo(self.window))
        with self.answer(True):
            self.show_tab('connection')
        self.click(self.panel.save_connect)
        self.assertEqual(self.facade.commands[-1].sinopac_settings, ACCEPTED)

    def bar(self):
        return self.window.feedback_bar.message.text()

    def test_a_refused_fee_save_says_why_on_its_own_tab_and_ends_the_working_line(self):
        self.facade.reject_connection = True
        for key, button in (('fees', self.panel.fee_save), ('connection', self.panel.save_connect)):
            with self.subTest(tab=key):
                self.show_tab(key)
                self.click(button)
                reason = ui_text('m2.connection.permission_denied')
                self.assertIn(reason, self.bar())
                self.assertNotIn(ui_text('v2.working'), self.bar())
        self.show_tab('fees')
        status = self.panel.fee_status
        self.assertTrue(status.isVisibleTo(self.window))
        for words in (ui_text('m2.connection.permission_denied'), ui_text('m2.connection.connected')):
            self.assertIn(words, status.text())

    def test_fees_saved_but_a_failed_login_is_reported_on_the_fee_tab(self):
        self.show_tab('fees')
        type_into(self.panel.fee_discount, '0.25')
        self.click(self.panel.fee_save)
        self.assertIn(ui_text('m2.connection.pending'), self.panel.fee_status.text())
        self.assertIn(ui_text('m2.connection.pending'), self.bar())
        self.assertNotIn(ui_text('v2.working'), self.bar())
        sent = self.facade.state.sinopac_connection
        failed = replace(sent, revision=sent.revision + 1, phase='DISCONNECTED', error_code='broker_login_failed')
        self.apply(sinopac_connection=failed)
        for shown in (self.panel.fee_status.text(), self.bar()):
            self.assertIn(ui_text('m2.connection.disconnected'), shown)
            self.assertIn(ui_text('m2.connection.login_failed'), shown)
        self.assertEqual((self.panel.fee_discount.text(), self.marked()), ('0.25', ()))  # the fees themselves were saved

    def test_an_accepted_draft_stops_being_one_and_later_values_show(self):
        self.dirty_tab('fees')
        accepted = replace(ACCEPTED, fee_discount=Decimal('0.25'))
        self.apply(sinopac_connection=replace(connected_view(self.panel.view.revision + 1), settings=accepted))
        self.assertEqual((self.panel.dirty, self.marked()), (False, ()))
        later = replace(ACCEPTED, fee_discount=Decimal('0.9'))
        self.apply(sinopac_connection=replace(connected_view(self.panel.view.revision + 1), settings=later))
        self.assertEqual(self.panel.fee_discount.text(), '0.9')

    def test_the_fee_tab_warns_that_saving_reconnects(self):
        self.show_tab('fees')
        warning = '有部位或自動交易執行中時，重新連線會短暫中斷行情與回報'
        shown = [label.text() for label in self.tabs.widget.currentWidget().findChildren(QLabel) if label.isVisibleTo(self.window)]
        self.assertTrue(any(warning in text for text in shown))
        self.assertIn(warning, self.panel.fee_save.toolTip())

    def test_every_go_to_connection_control_opens_the_connection_tab(self):
        unconnected = replace(self.window.state.manual, scope=None, reasons=('not_connected',))
        self.apply(environment=Environment.BROKER_SIMULATION, manual=unconnected, positions=(), orders=())
        window = self.window
        controls = {
            'top bar badge': (0, lambda: window.connection_badge),
            'manual order form': (3, lambda: window.manual_controls.form.connect_button),
            'empty positions': (3, lambda: window.positions_empty.next),
            'empty orders': (3, lambda: window.orders_empty.next),
        }
        for name, (page, control) in controls.items():
            with self.subTest(control=name):
                self.show_tab('backup')
                window.navigation.setCurrentRow(page)
                self.app.processEvents()
                button = control()
                if page:
                    window.pages.widget(page).ensureWidgetVisible(button)
                    self.app.processEvents()
                self.assertTrue(button.isVisibleTo(window) and button.isEnabled())
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                self.app.processEvents()
                self.assertEqual((window.pages.currentIndex(), self.tabs.widget.currentIndex()), (5, KEYS.index('connection')))

    def focus_order(self):
        # What Tab reaches inside the shown tab, in the order it reaches it.
        shown = self.tabs.widget.currentWidget()
        self.tabs.widget.tabBar().setFocus()
        reached = []
        for _ in range(80):
            QTest.keyClick(self.window.focusWidget(), Qt.Key.Key_Tab)
            widget = self.window.focusWidget()
            if not shown.isAncestorOf(widget) or widget in reached:
                break
            reached.append(widget)
        return shown, reached

    def test_tab_follows_the_screen_from_top_to_bottom_on_every_tab(self):
        self.window.resize(1366, 768)
        self.window.activateWindow()
        for unfolded in (False, True):
            self.window.advanced.setChecked(unfolded)
            self.panel.certificate_group.setChecked(unfolded)
            for key in KEYS:
                with self.subTest(tab=key, unfolded=unfolded):
                    self.show_tab(key)
                    shown, reached = self.focus_order()
                    expected = [
                        control
                        for control in shown.findChildren(QWidget)
                        if control.isVisibleTo(shown)
                        and control.isEnabled()
                        and control.focusPolicy() & Qt.FocusPolicy.TabFocus
                        and not isinstance(control.parentWidget(), (QAbstractSpinBox, QComboBox))
                    ]
                    self.assertEqual(sorted(map(id, reached)), sorted(map(id, expected)), [c.objectName() for c in expected])
                    places = [(control.mapTo(shown, QPoint(0, 0)), control.objectName() or control.accessibleName()) for control in reached]
                    for (before, first), (after, second) in zip(places, places[1:]):
                        below = after.y() > before.y() + 12
                        beside = abs(after.y() - before.y()) <= 12 and after.x() > before.x()
                        self.assertTrue(below or beside, f'{first} at {before.toTuple()} then {second} at {after.toTuple()}')
                    for control in reached:
                        self.assertTrue(control.accessibleName() or getattr(control, 'text', str)(), type(control).__name__)

    def test_leaving_a_tab_with_a_draft_asks_and_cancel_stays(self):
        for key in ('connection', 'account', 'fees'):
            with self.subTest(tab=key):
                self.show_tab(key)
                self.dirty_tab(key)
                del self.asked[:]
                with self.answer(False):
                    self.click_tab('notifications')
                self.assertEqual(self.tabs.widget.currentIndex(), KEYS.index(key))
                self.assertEqual(self.asked, [ui_text('ux2.settings.leave').format(ui_text('ux2.settings.tab.' + key))])
                with self.answer(True):
                    self.click_tab('notifications')
                    self.assertEqual(self.tabs.widget.currentIndex(), KEYS.index('notifications'))
                    del self.asked[:]
                    self.click_tab(key)
                    self.assertEqual(self.asked, [])  # the tab being left has no draft
                self.assertEqual(self.marked()[-1:] or (key,), (self.marked() or (key,))[-1:])
                self.assertIn(key, self.marked())
                type_into(self.panel.key_ref, ACCEPTED.key_ref)
                type_into(self.panel.fee_discount, '0.6')
                type_into(self.window.stock_budget, str(self.window.state.settings.stock_allocation))

    def test_the_keyboard_asks_the_same_question(self):
        self.show_tab('connection')
        self.dirty_tab('connection')
        bar = self.tabs.widget.tabBar()
        bar.setFocus()
        with self.answer(False):
            QTest.keyClick(bar, Qt.Key.Key_Right)
        self.assertEqual((self.tabs.widget.currentIndex(), len(self.asked)), (0, 1))

    def test_leaving_the_page_asks_once_and_cancel_returns(self):
        self.dirty_tab('fees')
        question = ui_text('ux2.settings.leave').format(ui_text('ux2.settings.tab.fees'))
        ways = {
            'navigation': lambda: self.click_page(1),
            'pnl badge': lambda: (QTest.mouseClick(self.window.pnl_badge, Qt.MouseButton.LeftButton), QTest.qWait(20)),
            'shortcut': lambda: (self.window.navigation.setCurrentRow(3), QTest.qWait(20)),
            'research page': lambda: (self.window.legacy_requested.connect(self.show_research), self.window.legacy_recovery_button.click(), QTest.qWait(20)),
        }
        self.research = QWidget()
        self.window.pages.addWidget(self.research)
        for name, leave in ways.items():
            with self.subTest(way=name):
                self.window.navigation.setCurrentRow(5)
                self.window.pages.setCurrentIndex(5)
                self.app.processEvents()  # the settings page has been shown
                del self.asked[:]
                with self.answer(False):
                    leave()
                self.assertEqual(self.asked, [question])
                self.assertEqual((self.window.pages.currentIndex(), self.window.navigation.currentRow()), (5, 5))
        del self.asked[:]
        with self.answer(True):
            self.click_page(1)
        self.assertEqual((self.window.pages.currentIndex(), self.asked), (1, [question]))
        del self.asked[:]
        with self.answer(True):
            self.click_page(5)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.panel.fee_discount.text(), '0.25')  # the draft outlived the visit elsewhere

    def test_a_route_that_only_passes_through_the_settings_page_asks_nothing(self):
        # The research views move the navigation to "settings" and show their own panel in the same call.
        self.dirty_tab('fees')
        research = QWidget()
        self.window.pages.addWidget(research)
        self.window.navigation.setCurrentRow(1)
        QTest.qWait(20)
        del self.asked[:]
        self.window.navigation.setCurrentRow(5)
        self.window.pages.setCurrentWidget(research)
        QTest.qWait(20)
        self.assertEqual((self.asked, self.window.pages.currentWidget()), ([], research))

    def show_research(self, _page):
        self.window.pages.setCurrentWidget(self.research)

    def test_a_clean_page_is_left_without_a_question(self):
        with self.answer(False):
            for row in (0, 5, 2, 5):
                self.click_page(row)
                self.assertEqual(self.window.pages.currentIndex(), row)
        self.assertEqual(self.asked, [])

    def test_closing_the_window_with_a_draft_asks_first(self):
        self.window.show()
        self.dirty_tab('connection')
        self.window.setProperty('allow_close_for_tests', False)
        try:
            with self.answer(False):
                self.assertFalse(self.window.close())
            self.assertEqual(self.asked, [ui_text('ux2.settings.leave_close').format(ui_text('ux2.settings.tab.connection'))])
            self.assertTrue(self.window.isVisible())
            del self.asked[:]
            with self.answer(True):
                self.assertTrue(self.window.close())
            self.assertEqual(len(self.asked), 2)  # the draft question, then the usual close summary
        finally:
            self.window.setProperty('allow_close_for_tests', True)

    def test_every_tab_can_be_opened_by_name_from_any_page(self):
        for row in (0, 1, 5):
            for key in KEYS:
                with self.subTest(page=row, tab=key):
                    self.window.navigation.setCurrentRow(row)
                    open_settings(self.window, key)
                    self.app.processEvents()
                    self.assertEqual((self.window.pages.currentIndex(), self.tabs.widget.currentIndex()), (5, KEYS.index(key)))

    def test_the_wizard_button_opens_the_tab_its_reason_points_at(self):
        for environment, key in ((Environment.LOCAL, 'account'), (Environment.BROKER_SIMULATION, 'connection'), (Environment.LIVE, 'connection')):
            with self.subTest(environment=environment.value):
                self.apply(environment=environment, strategy_products=())
                self.show_tab('backup')
                self.window.navigation.setCurrentRow(1)

                def press(wizard):
                    wizard.show()
                    wizard.next()
                    self.app.processEvents()
                    self.assertTrue(wizard.market_settings.isVisible())
                    QTest.mouseClick(wizard.market_settings, Qt.MouseButton.LeftButton)
                    return wizard.result()

                with patch.object(StrategyWizard, 'exec', press):
                    self.window.new_strategy_button.click()
                self.app.processEvents()
                self.assertEqual((self.window.pages.currentIndex(), self.tabs.widget.currentIndex()), (5, KEYS.index(key)))

    def test_polling_keeps_the_tab_the_drafts_the_caret_the_focus_and_the_scroll(self):
        self.show_tab('connection')
        self.dirty_tab('connection')
        field = self.panel.key_ref
        field.setCursorPosition(4)
        page = self.window.pages.widget(5)
        page.verticalScrollBar().setValue(40)
        field.setFocus()
        scrolled = page.verticalScrollBar().value()
        with self.answer(False):
            for revision in (self.panel.view.revision, self.panel.view.revision + 1):
                self.apply(sinopac_connection=replace(connected_view(revision), settings=ACCEPTED), quote_revision=revision)
                self.tabs.refresh()
        self.assertEqual((field.text(), field.cursorPosition(), self.tabs.widget.currentIndex()), (DRAFT_KEY, 4, 0))
        self.assertIs(self.window.focusWidget(), field)
        self.assertEqual((page.verticalScrollBar().value(), self.asked), (scrolled, []))
        self.show_tab('account')  # no question: the answer above was never needed
        self.show_tab('fees')
        self.dirty_tab('fees')
        self.panel.fee_discount.setCursorPosition(2)
        self.apply(sinopac_connection=replace(connected_view(self.panel.view.revision + 1), settings=ACCEPTED))
        self.assertEqual((self.panel.fee_discount.text(), self.panel.fee_discount.cursorPosition()), ('0.25', 2))

    def test_fees_follow_newly_accepted_values_while_only_the_connection_has_a_draft(self):
        self.dirty_tab('connection')
        newer = replace(ACCEPTED, fee_discount=Decimal('0.9'))
        self.apply(sinopac_connection=replace(connected_view(self.panel.view.revision + 1), settings=newer))
        self.assertEqual((self.panel.fee_discount.text(), self.panel.key_ref.text()), ('0.9', DRAFT_KEY))
        self.assertEqual(self.tabs.unsaved(), ('connection',))

    def test_reading_the_tab_order_leaves_no_layout_item_behind(self):
        # Disconnecting deletes the account boxes; a kept wrapper of their layout item would then point at freed memory.
        self.tabs.refresh()
        self.assertEqual(pinned_items(self.panel._accounts_layout, self.panel.layout(), *self.tabs.layouts.values()), [])

    def test_each_tab_fits_both_sizes_and_every_control_is_named_and_reachable(self):
        self.window.advanced.setChecked(True)
        self.panel.certificate_group.setChecked(True)
        page = self.window.pages.widget(5)
        for width, height in ((1366, 768), (1920, 1080), (910, 512)):
            self.window.resize(width, height)
            for key in KEYS:
                with self.subTest(size=(width, height), tab=key):
                    self.show_tab(key)
                    self.assertEqual(page.horizontalScrollBar().maximum(), 0)
                    shown = self.tabs.widget.currentWidget()
                    for control in shown.findChildren(QWidget):
                        if isinstance(control, (QAbstractButton, QLineEdit, QComboBox, QAbstractSpinBox)) and control.isVisibleTo(shown):
                            if isinstance(control.parentWidget(), (QAbstractSpinBox, QComboBox)):
                                continue
                            self.assertTrue(control.accessibleName() or getattr(control, 'text', str)(), control.objectName())
                            self.assertNotEqual(control.focusPolicy(), Qt.FocusPolicy.NoFocus, control.objectName())
                            self.assertLessEqual(control.mapTo(shown, QPoint(control.width(), 0)).x(), shown.width(), control.objectName())

    def test_a_short_tab_does_not_scroll_like_the_longest_one(self):
        self.window.resize(1366, 768)
        page = self.window.pages.widget(5)
        self.show_tab('connection')
        longest = page.verticalScrollBar().maximum()
        self.show_tab('notifications')
        self.assertGreater(longest, 0)
        self.assertEqual(page.verticalScrollBar().maximum(), 0)

    def test_the_settings_page_still_has_one_primary_button(self):
        page = self.window.pages.widget(5)
        primaries = [button.objectName() for button in page.findChildren(QPushButton) if button.property('role') == 'primary']
        self.assertEqual(primaries, ['sinopac_save_connect'])

    def test_disconnect_still_asks_with_cancel_as_default(self):
        defaults = []
        self.confirm.stop()  # the real dialog, answered at the Qt level
        with patch.object(QMessageBox, 'exec', lambda box: defaults.append(box.defaultButton().text()) or QMessageBox.StandardButton.Cancel):
            self.show_tab('connection')
            self.click(self.panel.disconnect_button)
        self.assertEqual(defaults, [ui_text('v2.cancel')])
        self.assertEqual([command.action for command in self.facade.commands if command.action is UiAction.DISCONNECT_SINOPAC], [])

    def test_environment_badge_exposes_live_scope_in_whats_this_while_backup_tab_hides_account_combos(self):
        from PySide6.QtGui import QAccessible

        badge = self.window.environment_badge
        iface = QAccessible.queryAccessibleInterface(badge)
        self.assertIsNotNone(iface)

        # Open Settings -> 備份與更新: close controls are visible, account comboboxes stay on the hidden account tab,
        # and the persistent header badge still exposes exact localized Name and two-line HelpText/whatsThis.
        self.window.navigation.setCurrentRow(5)
        self.show_tab('backup')
        self.assertTrue(self.window.shutdown_button.isVisibleTo(self.window))
        self.assertTrue(self.window.close_ui_button.isVisibleTo(self.window))
        self.assertFalse(self.window.environment.isVisibleTo(self.window))
        self.assertFalse(self.window.account.isVisibleTo(self.window))
        self.assertTrue(badge.isVisibleTo(self.window))

        cases = (
            (Environment.LOCAL, 'local-stock', '環境：本機模擬'),
            (Environment.BROKER_SIMULATION, 'sim-fut-1', '環境：券商模擬'),
            (Environment.LIVE, 'live-stock', '環境：正式環境（預設停用）'),
            (Environment.LOCAL, 'local-stock', '環境：本機模擬'),
        )
        for env, account_ref, expected_name in cases:
            with self.subTest(environment=env.value, account_ref=account_ref):
                self.apply(environment=env, account_ref=account_ref)
                self.assertEqual(badge.accessibleName(), expected_name)
                self.assertEqual(iface.text(QAccessible.Text.Name), expected_name)
                self.assertEqual(badge.whatsThis(), badge.toolTip())
                self.assertEqual(iface.text(QAccessible.Text.Help), badge.toolTip())
                lines = badge.whatsThis().split('\n')
                self.assertEqual(len(lines), 2)
                self.assertTrue(lines[0].strip())
                self.assertEqual(lines[1], account_ref)


class LineFacade(sinopac.ConnectionFacade):
    """The connection answers like the real one; every other command gives `answer`, and one state read can be held."""

    answer = UiReceipt(True, 'completed', '')
    gate = None

    def snapshot(self):
        gate, self.gate = self.gate, None  # only the read that was running when it was set
        if gate is not None and not gate.wait(3):
            raise TimeoutError('fixture gate was not opened')
        return super().snapshot()

    def execute(self, command):
        if command.action in sinopac.CONNECTION_ACTIONS:
            return super().execute(command)
        self.commands.append(command)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class FeedbackOwnerTests(unittest.TestCase):
    """The line says what became of the last command; an outcome of the connection only replaces a line of its own."""

    setUpClass = classmethod(sinopac.SinopacWindowUiTests.setUpClass.__func__)
    tearDown = sinopac.SinopacWindowUiTests.tearDown
    drain = sinopac.SinopacWindowUiTests.drain

    BUTTONS = {
        'stop all': 'persistent_stop_all',
        'stop new': 'stop_button',
        'cancel entries': 'cancel_entries_button',
        'flatten': 'flatten_button',
        'resume': 'resume_button',
        'reconcile': 'reconcile_button',
    }
    ANSWERS = {
        'accepted': (UiReceipt(True, 'completed', 'the engine did it'), 'the engine did it'),
        'refused': (UiReceipt(False, 'operation_failed', 'the engine refused it'), 'the engine refused it'),
        'unanswered': (ConnectionError('private'), ui_text('v2.connection_failed') + ' ' + ui_text('v2.failure_code').format('ConnectionError')),
    }
    OUTCOMES = {
        'connected': {'phase': 'CONNECTED'},
        'failed': {'phase': 'DISCONNECTED', 'error_code': 'broker_login_failed'},
        'still connecting': {'phase': 'CONNECTING'},
    }
    SENT = '已送出，結果請看「設定」的「連線」分頁。'

    def setUp(self):
        self.facade = LineFacade()
        self.facade.state = replace(self.facade.state, sinopac_connection=replace(connected_view(), settings=ACCEPTED))
        self.window = sinopac.TradingWindow(self.facade, self.facade.snapshot())
        self.window.poll.stop()
        self.window.setProperty('allow_close_for_tests', True)
        self.window.show()
        self.app.processEvents()
        confirm = patch.object(self.window, '_confirm', return_value=True)
        confirm.start()
        self.addCleanup(confirm.stop)
        self.panel = self.window.broker_panel

    def line(self):
        return self.window.feedback_bar.message.text()

    STOPPING = {'stop all': '停止新倉', 'stop new': '停止新倉', 'cancel entries': '撤銷進場單', 'flatten': '平倉 TWSE:2330'}

    def failed(self, name, failure, account='local-stock'):
        """The whole line of a failure: what failed, in which account, and why. Only a stop, a cancel or a close is named."""
        return f'「{self.STOPPING[name]}」沒有確認完成（帳戶 {account}）：{failure}' if name in self.STOPPING else failure

    def answered(self, name, answer):
        """What the engine answers next, and the line that has to come of it."""
        self.facade.answer, text = self.ANSWERS[answer]
        return text if answer == 'accepted' else self.failed(name, text)

    def assert_failure_first(self, name, failure, other='', account='local-stock'):
        """The failure in full, alone or above the one other thing that is said."""
        self.assertTrue(self.window.feedback_bar.isVisible())
        self.assertEqual(self.line().split('\n'), [self.failed(name, failure, account), *([other] if other else [])])

    def refresh(self):
        self.window.refresh()
        self.drain()

    def publish(self, **values):
        view = self.facade.state.sinopac_connection
        self.facade.state = replace(self.facade.state, sinopac_connection=replace(view, revision=view.revision + 1, **values))

    def ready(self, **values):
        """Connected and idle, with an empty line."""
        self.facade.answer, self.facade.reject_connection, self.facade.hold_connection = LineFacade.answer, False, False
        self.facade.connection_entered.clear()
        self.facade.connection_release.clear()
        self.publish(**{'phase': 'CONNECTED', 'error_code': '', **values})
        self.refresh()
        self.window.feedback_bar.close_button.click()
        self.window._feedback('')
        self.window.auto_connect.active = False

    def press(self, name):
        if name == 'flatten':
            self.window.positions.selectRow(0)
        control = self.window.findChild(QPushButton, self.BUTTONS[name])
        self.assertTrue(control.isEnabled(), name)
        control.click()

    def wait(self, done):
        for _ in range(400):
            self.app.processEvents()
            if done():
                return
            QTest.qWait(5)
        self.fail('timed out')

    def settle(self, outcome):
        # Connect-on-startup reports a failure of its own; it obeys the same rule.
        self.window.auto_connect.active, self.window.auto_connect.attempts = 'error_code' in outcome, 1
        self.publish(**outcome)
        for _ in range(2):  # the first brings the state, the second lets connect-on-startup see it
            self.refresh()

    def cases(self):
        return ((name, answer, outcome, name.startswith('stop')) for name in self.BUTTONS for answer in self.ANSWERS for outcome in self.OUTCOMES)

    def test_a_command_sent_while_reconnecting_keeps_its_own_answer(self):
        for name, answer, outcome, _ in self.cases():
            with self.subTest(command=name, answer=answer, connection=outcome):
                self.ready()
                self.panel.save_connect.click()
                self.drain()
                expected = self.answered(name, answer)
                self.press(name)
                self.drain()
                self.assertEqual(self.line(), expected)
                self.settle(self.OUTCOMES[outcome])
                self.assertEqual(self.line(), expected)

    def test_a_press_during_a_state_read_while_reconnecting_keeps_its_own_answer(self):
        for name, answer, outcome, stop in self.cases():
            with self.subTest(command=name, answer=answer, connection=outcome):
                self.ready()
                self.panel.save_connect.click()
                self.drain()
                expected = self.answered(name, answer)
                expected = expected if stop else self.failed(name, ui_text('ux2.not_sent'))
                gate = self.facade.gate = Event()
                sent = len(self.facade.commands)
                self.window._run(None)
                self.wait(lambda: self.facade.gate is None)
                self.press(name)
                if stop:  # the priority lane answers while the read is still running
                    self.wait(lambda: self.window._priority_operation is None)
                self.assertEqual((self.line(), len(self.facade.commands) - sent), (expected, int(stop)))
                self.publish(**self.OUTCOMES[outcome])
                gate.set()
                self.drain()
                self.assertEqual(self.line(), expected)
                self.settle(self.OUTCOMES[outcome])
                self.assertEqual(self.line(), expected)

    def test_a_press_while_the_connection_command_is_unanswered_keeps_its_own_answer(self):
        for name, answer, outcome, stop in self.cases():
            # A connection command that was not accepted starts nothing, so one later state is enough for it.
            for connection in ('accepted', 'refused', 'unanswered') if outcome == 'connected' else ('accepted',):
                with self.subTest(command=name, answer=answer, connection=outcome, connection_command=connection):
                    self.ready()
                    self.facade.hold_connection, self.facade.reject_connection = True, connection == 'refused'
                    self.panel.save_connect.click()
                    self.wait(self.facade.connection_entered.is_set)
                    expected = self.answered(name, answer)
                    expected = expected if stop else self.failed(name, ui_text('ux2.not_sent'))
                    self.press(name)
                    if stop:
                        self.wait(lambda: self.window._priority_operation is None)
                    self.assertEqual(self.line(), expected)
                    self.facade.failure = connection == 'unanswered'
                    self.facade.connection_release.set()
                    self.drain()
                    self.facade.failure = False
                    self.assertEqual(self.line(), expected)
                    self.settle(self.OUTCOMES[outcome])
                    self.assertEqual(self.line(), expected)

    def test_a_second_stop_and_the_answer_of_the_first_stay_over_the_connection(self):
        self.ready()
        self.panel.save_connect.click()
        self.drain()
        expected = self.answered('stop all', 'refused')
        gate = self.facade.gate = Event()
        self.window._run(None)
        self.wait(lambda: self.facade.gate is None)
        held = self.facade.gate = Event()
        self.press('stop all')
        self.wait(lambda: self.facade.gate is None)
        self.press('stop all')
        self.assertEqual(self.line(), ui_text('ux2.stop_already_sent'))
        self.publish(phase='CONNECTED')
        gate.set()
        self.wait(lambda: self.window._operation is None)
        self.assertEqual(self.line(), ui_text('ux2.stop_already_sent'))
        held.set()
        self.drain()
        self.settle(self.OUTCOMES['connected'])
        self.assertEqual(self.line(), expected)

    def test_the_automatic_reconciliation_and_resume_keep_their_answer_too(self):
        self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, environment=Environment.BROKER_SIMULATION)
        controls = self.window.automatic_controls
        for name, press in (('reconcile', controls.reconcile), ('resume', controls.resume)):
            for outcome in self.OUTCOMES:
                with self.subTest(command=name, connection=outcome):
                    self.facade.state = replace(self.facade.state, reconciliation_verified=True)
                    self.ready()
                    controls.reconciled_scope = controls.scope(self.window.state)
                    self.facade.hold_connection = True
                    self.panel.save_connect.click()
                    self.wait(self.facade.connection_entered.is_set)
                    press()
                    self.assertIn(self.line(), (ui_text('v2.working'), controls._refusal('automatic_request_not_sent')))
                    self.facade.connection_release.set()
                    self.drain()
                    answer = ui_text('v2.event_reconciled') if name == 'reconcile' else controls._refusal('automatic_request_not_sent')
                    self.assertEqual(self.line(), answer)
                    self.settle(self.OUTCOMES[outcome])
                    self.assertEqual(self.line(), answer)

    def send(self, name):
        view = self.panel.view
        stamp = {'connection_revision': view.revision, 'connection_generation': view.generation}
        if name == 'save':
            self.panel.save_connect.click()
        elif name == 'fees':
            self.panel.fee_save.click()
        elif name == 'accounts':
            self.panel.account_boxes['future-1'].click()
        elif name == 'certificate':
            self.window.command(UiAction.ACTIVATE_SINOPAC_CA, sinopac_settings=view.settings, **stamp)
        else:
            self.panel.disconnect_button.click()
        self.assertEqual(self.line(), ui_text('v2.working'))

    def test_every_connection_command_says_only_what_is_certain(self):
        sim, reason = ' · ' + ui_text('v2.broker_sim'), ui_text('m2.connection.permission_denied')
        pending, connected = ui_text('m2.connection.pending') + sim, ui_text('m2.connection.connected') + sim
        disconnected = ui_text('m2.connection.disconnected')
        lost = {'phase': 'DISCONNECTED', 'error_code': 'broker_login_failed'}
        login = disconnected + sim + ' · ' + ui_text('m2.connection.login_failed')
        for name, answered, success, done, failure, failed in (
            ('save', pending, {'phase': 'CONNECTED'}, connected, lost, login),
            ('fees', pending, {'phase': 'CONNECTED'}, connected, lost, login),
            ('accounts', self.SENT, {}, self.SENT, {'error_code': 'account_query_failed'}, ui_text('m2.connection.account_unavailable')),
            (
                *('certificate', self.SENT, {}, self.SENT),
                *({'error_code': 'certificate_failed', 'certificate_status': 'FAILED'}, ui_text('m2.connection.certificate_failed')),
            ),
            (
                *('disconnect', disconnected, {}, disconnected),
                *({'error_code': 'logout_unconfirmed'}, disconnected + ' · ' + ui_text('m2.connection.logout_unconfirmed')),
            ),
        ):
            with self.subTest(command=name, result='success'):
                self.ready()
                self.send(name)
                self.drain()
                self.assertEqual(self.line(), answered)
                self.settle(success)
                self.assertEqual(self.line(), done)
            with self.subTest(command=name, result='refused'):
                self.ready()
                self.facade.reject_connection = True
                self.send(name)
                self.drain()
                refused = self.line()
                self.assertTrue(refused.startswith(reason), refused)
                self.publish()
                self.refresh()
                self.assertEqual(self.line(), refused)
            with self.subTest(command=name, result='fails later'):
                self.ready(**({'environment': Environment.BROKER_SIMULATION}))
                self.send(name)
                self.drain()
                self.publish(**failure)
                self.refresh()
                self.assertEqual(self.line(), failed)
            with self.subTest(command=name, result='unanswered'):
                self.ready(**({'environment': Environment.BROKER_SIMULATION}))
                self.facade.hold_connection = True
                self.send(name)
                self.wait(self.facade.connection_entered.is_set)
                self.facade.failure = True
                self.facade.connection_release.set()
                self.drain()
                self.assertTrue(self.line().startswith(ui_text('v2.connection_failed')))
                self.facade.failure = False
                self.refresh()
                self.assertEqual(self.line(), '')

    def test_a_failure_from_before_is_not_reported_as_the_answer(self):
        for name in ('accounts', 'certificate'):
            with self.subTest(command=name):
                self.ready(error_code='account_query_failed')
                self.send(name)
                self.drain()
                self.publish()
                self.refresh()
                self.assertEqual(self.line(), self.SENT)

    def test_a_lost_engine_is_said_until_it_answers_again(self):
        self.ready()
        self.facade.failure = True
        for _ in range(2):
            self.refresh()
            self.assertTrue(self.line().startswith(ui_text('v2.connection_failed')))
        self.facade.failure = False
        self.refresh()
        self.assertEqual(self.line(), '')

    def test_a_failed_stop_outlives_every_other_outcome_until_it_is_closed_or_repeated(self):
        done = UiReceipt(True, 'completed', 'the other one is done')
        lost = self.ANSWERS['unanswered'][1]
        for name, answer in product(self.STOPPING, ('refused', 'unanswered')):
            with self.subTest(command=name, answer=answer):
                self.ready()
                self.facade.answer, failure = self.ANSWERS[answer]
                self.press(name)
                self.drain()
                self.assert_failure_first(name, failure)
                self.facade.answer = done
                self.press('reconcile')
                self.drain()
                self.assert_failure_first(name, failure, done.message)
                self.facade.failure = True
                for _ in range(2):
                    self.refresh()
                    self.assert_failure_first(name, failure, lost)
                self.facade.failure = False
                for _ in range(2):
                    self.refresh()
                    self.assert_failure_first(name, failure)
                self.panel.save_connect.click()
                self.drain()
                self.settle(self.OUTCOMES['connected'])
                self.assert_failure_first(name, failure, ui_text('m2.connection.connected') + ' · ' + ui_text('v2.broker_sim'))
                other = 'flatten' if name != 'flatten' else 'cancel entries'
                self.press(other)
                self.drain()
                self.assert_failure_first(name, failure, done.message)
                self.press(name)
                self.drain()
                self.assertEqual(self.line(), done.message, 'the next one of its kind has its own answer')
                self.facade.answer = self.ANSWERS[answer][0]
                self.press(name)
                self.drain()
                self.window.feedback_bar.close_button.click()
                self.refresh()
                self.assertFalse(self.window.feedback_bar.isVisible())
                self.facade.answer = done
                self.press('reconcile')
                self.drain()
                self.assertEqual(self.line(), done.message)

    def held(self, *actions):
        """Commands of these actions wait for their gate; the engine answers each with what `answers` holds then."""
        gates, answers = {action: Event() for action in actions}, {}

        def execute(command):
            self.assertTrue(gates[command.action].wait(3))
            if isinstance(answers[command.action], Exception):
                raise answers[command.action]
            return answers[command.action]

        held = patch.object(self.facade, 'execute', side_effect=execute)
        held.start()
        self.addCleanup(held.stop)
        return gates, answers

    def test_a_stop_that_failed_beside_a_running_command_is_not_covered_by_its_answer(self):
        gates, answers = self.held(UiAction.RECONCILE, UiAction.STOP_NEW)
        for answer, stop_first in product(('refused', 'unanswered'), (True, False)):
            with self.subTest(answer=answer, stop_first=stop_first):
                self.ready()
                for gate in gates.values():
                    gate.clear()
                answers[UiAction.RECONCILE] = UiReceipt(True, 'completed', 'reconciled')
                answers[UiAction.STOP_NEW], failure = self.ANSWERS[answer]
                self.press('reconcile')
                self.press('stop all')
                self.assertIsNotNone(self.window._priority_operation)
                if stop_first:
                    gates[UiAction.STOP_NEW].set()
                    self.wait(lambda: self.window._priority_operation is None)
                    self.assert_failure_first('stop all', failure)
                gates[UiAction.RECONCILE].set()
                self.wait(lambda: self.window._operation is None)
                gates[UiAction.STOP_NEW].set()
                self.drain()
                self.assert_failure_first('stop all', failure, 'reconciled' if stop_first else '')

    def test_a_refused_stop_is_said_even_when_its_state_is_older_than_the_one_on_screen(self):
        gates, answers = self.held(UiAction.STOP_NEW)
        self.ready()
        answers[UiAction.STOP_NEW], failure = self.ANSWERS['refused']
        self.window._run(None)
        self.press('stop all')
        self.wait(lambda: self.window._operation is None)
        self.window.apply_state(replace(self.window.state, version=self.window.state.version + 5))
        gates[UiAction.STOP_NEW].set()
        self.drain()
        self.assert_failure_first('stop all', failure)

    def test_every_command_is_answered_when_its_state_is_older_than_the_one_on_screen(self):
        """The newer state stays on screen; the line about the work in hand gives way to the answer, or to "no answer"."""
        actions = (UiAction.RECONCILE, UiAction.STOP_NEW, UiAction.CANCEL_ENTRIES, UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME, UiAction.SAVE_SETTINGS)
        for changed in ({'version': 5}, {'version': 5, 'context_epoch': 5}):
            for action in (*actions, UiAction.FLATTEN, UiAction.CHECK_PREFLIGHT):
                for name, (answer, words) in self.ANSWERS.items():
                    with self.subTest(changed=tuple(changed), action=action.value, answer=name):
                        self.ready()
                        self.facade.answer, older = answer, self.facade.state
                        newer = replace(older, **{field: getattr(older, field) + more for field, more in changed.items()})
                        send = self.facade.execute
                        with patch.object(self.facade, 'execute', side_effect=lambda command, send=send, newer=newer: (self.become(newer), send(command))[1]):
                            self.window.command(action, 'lot-1' if action is UiAction.FLATTEN else '')
                            self.drain()
                        self.assertEqual(self.window.state.version, newer.version)
                        self.assertNotIn(ui_text('v2.working'), self.window.notice.text())
                        self.assertNotIn(ui_text('v2.working'), self.line())
                        if action not in (UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME):
                            self.assertIn(words, self.line())
                        elif name != 'accepted':
                            self.assertNotIn(ui_text('v2.completed'), self.line())
                            self.assertTrue(self.line())
                        self.facade.state = newer

    def become(self, state):
        """Another reading was quicker: `state` is on screen before the answer comes, and the line still speaks of the work."""
        self.window.state = state

    def test_a_change_of_context_is_answered_when_its_state_is_older(self):
        """Its command is stamped anew before it is sent, so the line belongs to the command that was pressed."""
        self.ready()
        self.facade.answer = UiReceipt(False, 'operation_failed', 'not switched')
        older, snapshot = self.facade.state, self.facade.snapshot
        newer = replace(older, version=older.version + 5, context_epoch=older.context_epoch + 5)
        with patch.object(self.facade, 'snapshot', side_effect=lambda: (self.become(newer), snapshot())[1]):
            self.window.command(UiAction.SWITCH_CONTEXT, environment=older.environment, account_ref='other')
            self.drain()
        self.assertIn('not switched', self.line())
        self.assertNotIn(ui_text('v2.working'), self.line())

    def test_a_late_answer_does_not_speak_in_the_context_that_took_the_line(self):
        gates, answers = self.held(UiAction.RECONCILE)
        self.ready()
        answers[UiAction.RECONCILE] = UiReceipt(True, 'completed', 'reconciled')
        self.press('reconcile')
        state = self.window.state
        self.window.apply_state(replace(state, version=state.version + 5, context_epoch=state.context_epoch + 5, account_ref='other'))
        self.assertEqual(self.line(), '')
        gates[UiAction.RECONCILE].set()
        self.drain()
        self.assertEqual(self.line(), '')

    def test_a_connection_that_changes_the_context_is_still_answered(self):
        """As at the start of the program: signing in brings the accounts, and with them another context."""
        self.ready()
        send = self.facade.execute

        def execute(command):
            receipt = send(command)
            state = self.facade.state
            self.facade.state = replace(state, version=state.version + 1, context_epoch=state.context_epoch + 1, account_ref='signed-in')
            return receipt

        view = self.window.state.sinopac_connection
        with patch.object(self.facade, 'execute', side_effect=execute):
            self.window.command(
                UiAction.SAVE_AND_CONNECT_SINOPAC, sinopac_settings=view.settings, connection_revision=view.revision, connection_generation=view.generation
            )
            self.drain()
        self.assertEqual(self.window.state.account_ref, 'signed-in')
        self.assertNotIn(ui_text('v2.working'), self.line())
        self.assertTrue(self.line())

    def test_a_press_that_was_not_sent_stays_as_well(self):
        gates, answers = self.held(UiAction.RECONCILE)
        for name in ('cancel entries', 'flatten'):
            with self.subTest(command=name):
                self.ready()
                gates[UiAction.RECONCILE].clear()
                answers[UiAction.RECONCILE] = UiReceipt(True, 'completed', 'reconciled')
                self.press('reconcile')
                self.press(name)
                gates[UiAction.RECONCILE].set()
                self.drain()
                self.assert_failure_first(name, ui_text('ux2.not_sent'), 'reconciled')
                self.facade.failure = True
                self.refresh()
                self.facade.failure = False
                self.refresh()
                self.assert_failure_first(name, ui_text('ux2.not_sent'))

    def test_a_stop_whose_facts_changed_during_its_confirmation_stays_too(self):
        self.ready()

        def confirm(_text):
            self.publish()
            self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1)
            self.window.apply_state(self.facade.state)
            return True

        with patch.object(self.window, '_confirm', side_effect=confirm):
            self.press('stop all')
        self.assertEqual(self.facade.commands, [])
        self.press('reconcile')
        self.drain()
        self.assert_failure_first('stop all', ui_text('v2.state_conflict'), ui_text('v2.completed'))

    def switch(self, account):
        """Another account comes on screen, as after a change of the context."""
        state = self.facade.state
        self.facade.state = replace(state, version=state.version + 1, context_epoch=state.context_epoch + 1, account_ref=account)
        self.refresh()
        self.assertEqual(self.window.state.account_ref, account)

    def test_another_account_does_not_take_the_failure_or_answer_for_it(self):
        self.ready()
        self.facade.answer, failure = self.ANSWERS['refused']
        self.press('stop all')
        self.drain()
        self.switch('other-account')
        self.assert_failure_first('stop all', failure, account='local-stock')
        self.facade.answer = UiReceipt(True, 'completed', 'the other account stopped')
        self.press('stop all')
        self.drain()
        self.assert_failure_first('stop all', failure, 'the other account stopped', account='local-stock')

    def test_an_unanswered_stop_names_its_account_through_a_change_of_account_and_a_silent_engine(self):
        self.ready()
        self.facade.answer, failure = self.ANSWERS['unanswered']
        self.press('stop all')
        self.drain()
        self.assert_failure_first('stop all', failure, account='local-stock')
        self.switch('other-account')
        self.assert_failure_first('stop all', failure, account='local-stock')
        self.facade.failure = True
        self.refresh()
        self.assert_failure_first('stop all', failure, failure, account='local-stock')
        self.facade.failure = False
        for _ in range(2):
            self.refresh()
            self.assert_failure_first('stop all', failure, account='local-stock')

    def test_a_closed_failure_leaves_the_details_as_well(self):
        issue = '一項待處理'
        for issues, rest in ((), ui_text('v2.no_issues')), ((issue,), ui_text('v2.issue_summary').format(1, issue)):
            with self.subTest(issues=issues):
                self.ready()
                self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, issues=issues)
                self.facade.answer, failure = self.ANSWERS['unanswered']
                self.press('stop all')
                self.drain()
                self.refresh()
                self.assertIn(self.failed('stop all', failure), self.window.notice.text())
                self.facade.failure = True  # no further state comes that would draw the details again
                self.refresh()
                self.window.feedback_bar.close_button.click()
                self.assertNotIn(self.failed('stop all', failure), self.window.notice.text())
                self.facade.failure = False
                self.refresh()
                self.assertEqual(self.window.notice.text(), rest)

    def test_a_refused_connection_names_its_reason_once(self):
        reason = ui_text('m2.connection.permission_denied')
        self.ready(phase='DISCONNECTED', error_code='permission_denied')
        self.facade.reject_connection = True
        self.panel.save_connect.click()
        self.drain()
        self.assertTrue(self.line().startswith(reason))
        self.assertEqual(self.line().count(reason), 1, self.line())
        self.assertIn(ui_text('m2.connection.disconnected'), self.line())

    def test_silence_of_the_engine_is_said_once_and_never_over_an_unanswered_command(self):
        self.ready()
        self.facade.answer, failure = ConnectionError('private'), self.ANSWERS['unanswered'][1]
        self.press('resume')
        self.drain()
        self.assertEqual(self.line(), failure)
        self.facade.failure = True
        self.refresh()
        self.facade.failure = False
        self.refresh()
        self.assertEqual(self.line(), failure, 'the reading that failed after it does not own the line')
        self.facade.failure = True
        self.refresh()
        self.window.feedback_bar.close_button.click()
        self.refresh()
        self.assertFalse(self.window.feedback_bar.isVisible(), 'closed is closed, however long the engine stays silent')

    def test_the_end_of_an_engine_connection_does_not_replace_a_later_answer(self):
        for later in (True, False):
            with self.subTest(another_command=later):
                self.ready()
                self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, engine_state='CONNECTING')
                self.facade.answer = UiReceipt(True, 'connection_pending', '')
                self.press('reconcile')
                self.drain()
                self.assertEqual(self.line(), ui_text('v2.connection_pending'))
                if later:
                    self.facade.answer, expected = self.ANSWERS['accepted']
                    self.press('stop all')
                    self.drain()
                else:
                    expected = ui_text('v2.connection_request_finished')
                self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, engine_state='RUNNING')
                self.refresh()
                self.assertEqual(self.line(), expected)

    def test_an_unanswered_connection_command_is_not_described_by_the_old_state(self):
        self.ready()
        self.facade.hold_connection = True
        self.panel.save_connect.click()
        self.wait(self.facade.connection_entered.is_set)
        self.window.apply_state(self.window.state)  # what a declined change of the account does
        self.assertEqual(self.line(), ui_text('v2.working'))
        self.facade.connection_release.set()
        self.drain()
        self.assertNotEqual(self.line(), ui_text('v2.working'))


if __name__ == '__main__':
    unittest.main()
