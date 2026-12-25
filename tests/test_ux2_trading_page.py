"""UX-2 section 4 on the real window: what comes first, whom a button acts on, and why it is off. No broker, no order."""

from dataclasses import replace
from decimal import Decimal
from itertools import product
import threading
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QGroupBox, QInputDialog, QLabel, QLineEdit, QSpinBox, QTableWidget, QWidget

from desktop_app.features.trading.manual_presenter import reason_text
from desktop_app.features.trading.widgets import selected_id
from desktop_app.shell.theme import _apply_trading_page_theme, apply_theme, style_automatic_controls
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import AutomaticView, ManualTradingView, OrderView, ReconciliationView, UiAction, UiReceipt
from quantlab.trading.domain.models import QuantityUnit, Side
from tests.test_ux2_trading_commands import FAULT, LIVE, LOCAL, SIM, TradingPageCase

PROMISES = (  # what may never be said of an engine that failed or does not answer
    ui_text('m2t.stop_hint'),
    ui_text('u4.stop_semantics'),
    ui_text('m2t.resume_hint'),
    ui_text('m2t.reconcile_hint'),
    ui_text('m2t.cancel_hint'),
    ui_text('u4.running'),
    ui_text('u4.reconcile_first'),
    ui_text('ux2.trading.auto_running'),
    ui_text('ux2.trading.auto_resume_ready'),
)
ACTIONS = ('flatten_button', 'transfer_button', 'manual_cancel', 'manual_amend')
ACCOUNT_ACTIONS = ('stop_button', 'cancel_entries_button', 'reconcile_button', 'resume_button', 'trading_auto_reconcile', 'trading_auto_resume')


def difference(**changes):
    row = ReconciliationView('sim-stock', 'TWSE:2330', 1000, 0, 0, QuantityUnit.SHARE, 'POSITION', '', 'OPEN', '2026-12-24T01:00:00Z')
    return replace(row, **changes)


def not_closed(reason, instrument='TWSE:2330'):
    """The whole line of a position that was not closed."""
    return f'「平倉 {instrument}」沒有確認完成（帳戶 sim-stock）：{reason}'


class PageCase(TradingPageCase):
    def widget(self, name, kind=QWidget):
        found = self.window.findChild(kind, name)
        self.assertIsNotNone(found, name)
        return found

    def positions(self, *names, **changes):
        base = self.facade.state.positions[0] if self.facade.state.positions else self.held
        self.held = base
        return tuple(replace(base, lot_id=name, instrument_id=f'TWSE:{name[-4:]}', **changes) for name in names)

    def caption(self, bar='position_actions'):
        shown = self.widget(bar)
        return self.widget(bar + '_caption', QLabel).text() if shown.isVisible() else ''

    def top(self, widget):
        return widget.mapTo(self.window.pages.widget(3).widget(), QPoint(0, 0)).y()


class LayoutTests(PageCase):
    def test_sections_from_the_top_and_both_tables_on_the_first_screen(self):
        for theme in (_apply_trading_page_theme, lambda window: (window.setProperty('appearanceTheme', 'dark'), apply_theme(window))):
            theme(self.window)
            self.enter(SIM, 'fault')
            self.pick(self.window.positions)
            self.pick(self.window.orders)
            page = self.window.pages.widget(3)
            page.verticalScrollBar().setValue(0)
            self.app.processEvents()
            automatic = self.widget('trading_automatic_status').parentWidget()
            places = [self.top(item) for item in (self.window.trading_environment, self.window.positions, self.window.orders, automatic)]
            places.append(self.top(self.widget('trading_advanced')))
            self.assertEqual(places, sorted(places))
            for table in (self.window.positions, self.window.orders):
                self.assertLessEqual(self.top(table) + table.height(), page.viewport().height())
                self.assertGreaterEqual(table.height(), 165)
            self.assertEqual(page.horizontalScrollBar().maximum(), 0)

    def test_selecting_a_row_does_not_move_the_rows_under_the_pointer(self):
        self.enter(SIM)
        before = self.top(self.window.positions)
        self.pick(self.window.positions)
        self.assertTrue(self.caption())
        self.assertEqual(self.top(self.window.positions), before)

    def test_account_actions_are_two_groups_and_only_the_first_is_dangerous(self):
        groups = {group.title(): group for group in self.widget('trading_advanced').findChildren(QGroupBox)}
        for title, names, role in (
            ('停止與撤單', ('stop_button', 'cancel_entries_button'), 'danger'),
            ('對帳與恢復', ('reconcile_button', 'resume_button'), 'secondary'),
        ):
            buttons = groups[title].findChildren(QAbstractButton)
            self.assertEqual({button.objectName() for button in buttons}, set(names))
            for environment in (LOCAL, SIM, LIVE):
                self.enter(environment)
                self.assertEqual({button.property('role') for button in buttons}, {role})

    def test_stop_all_stays_where_it_is_whatever_the_page_shows(self):
        stop = self.window.automatic_controls.stop
        places = set()
        for condition in ('normal', 'fault', 'unreachable'):
            self.enter(SIM, condition)
            for row in (self.window.positions, self.window.orders):
                self.pick(row)
                self.assertTrue(stop.isVisible() and stop.isEnabled())
                places.add((stop.mapTo(self.window, QPoint(stop.width(), 0)).toTuple()))
        self.assertEqual(len(places), 1)


class SelectionTests(PageCase):
    def flatten_target(self):
        (sent,), _ = self.click('flatten_button')
        self.assertIs(sent.action, UiAction.FLATTEN)
        return sent.target_id

    def test_the_actions_show_only_with_a_row_and_name_it(self):
        self.enter(LOCAL)
        for bar, names in (('position_actions', ACTIONS[:2]), ('order_actions', ACTIONS[2:])):
            self.assertFalse(self.widget(bar).isVisible())
            for name in names:
                self.assertFalse(self.control(name).isVisible())
                self.assertTrue(self.widget(bar).isAncestorOf(self.control(name)))
        self.pick(self.window.positions)
        self.assertEqual(self.caption(), '已選取：TWSE:2330 · 做多／買進 1 張 · 帳戶 local-stock · strategy-1 v1')
        self.assertFalse(self.widget('order_actions').isVisible())
        self.pick(self.window.orders)
        self.assertEqual(self.caption('order_actions'), '已選取：TWSE:2330 · 做多／買進 · 1 張 · 已受理 · 帳戶 local-stock')

    def test_the_target_follows_its_row_through_updates_and_new_orders_of_rows(self):
        self.enter(LOCAL)
        first, second, third = self.positions('lot-1111', 'lot-2222', 'lot-3333')
        self.apply(positions=(first, second, third))
        self.pick(self.window.positions, 1)
        for rows in ((third, first, second), (second, first, third), (second,), (first, replace(second, quantity=2000)), (third, third_twin(third), second)):
            with self.subTest([row.lot_id for row in rows]):
                self.apply(positions=rows)
                self.assertEqual(selected_id(self.window.positions), 'lot-2222')
                self.assertIn('TWSE:2222', self.caption())
                self.assertEqual(self.flatten_target(), 'lot-2222')

    def test_a_position_that_is_gone_takes_its_actions_with_it(self):
        self.enter(LOCAL)
        rows = self.positions('lot-1111', 'lot-2222', 'lot-3333')
        for index in range(3):
            with self.subTest(index):
                self.apply(positions=rows)
                self.pick(self.window.positions, index)
                self.assertTrue(self.caption())
                self.control('transfer_button').setFocus()
                self.apply(positions=rows[:index] + rows[index + 1 :])
                self.assertEqual((selected_id(self.window.positions), self.caption()), ('', ''))
                self.assertIs(self.window.focusWidget(), self.window.positions, 'the next press must not fall on another button')
                self.window.flatten_selected()
                self.assertEqual(self.window.notice.text(), ui_text('v2.select_position'))
        self.assertEqual(self.facade.commands, [])

    def test_a_row_nobody_chose_is_never_chosen_when_the_table_shrinks(self):
        """Qt selects the neighbour of a removed current row; a table that was only tabbed into, or cleared, has one."""
        self.enter(LOCAL)
        rows = self.positions('lot-1111', 'lot-2222')
        orders = tuple(replace(self.facade.state.orders[0], order_id=name) for name in ('order-1', 'order-2'))
        for table, fact, values in ((self.window.positions, 'positions', rows), (self.window.orders, 'orders', orders)):
            for how in ('cleared', 'tabbed'):
                with self.subTest(table=table.objectName(), how=how):
                    self.apply(**{fact: values})
                    if how == 'cleared':
                        self.pick(table, 1)
                        table.clearSelection()
                    else:
                        table.setFocus()
                        table.selectionModel().setCurrentIndex(table.model().index(1, 0), table.selectionModel().SelectionFlag.NoUpdate)
                    self.assertEqual((table.currentRow(), selected_id(table)), (1, ''))
                    self.apply(**{fact: values[:1]})
                    self.assertEqual(selected_id(table), '')
                    self.assertFalse(self.widget('position_actions').isVisible() or self.widget('order_actions').isVisible())

    def test_the_same_instrument_in_two_accounts_keeps_its_account(self):
        self.enter(LOCAL)
        base = self.facade.state.positions[0]
        mine, other = replace(base, lot_id='lot-a', account_ref='local-stock'), replace(base, lot_id='lot-b', account_ref='local-future')
        self.apply(positions=(mine, other))
        self.pick(self.window.positions, 1)
        self.assertIn('帳戶 local-future', self.caption())
        self.apply(positions=(other, mine))
        self.assertIn('帳戶 local-future', self.caption())
        (sent,), (asked,) = self.click('flatten_button')
        self.assertEqual(sent.target_id, 'lot-b')
        self.assertIn('帳戶：local-future', asked)
        self.apply(positions=(mine,))
        self.assertEqual(self.caption(), '')

    def test_two_rows_with_one_identity_offer_no_action(self):
        self.enter(LOCAL)
        base = self.facade.state.positions[0]
        self.apply(positions=(base, replace(base, account_ref='local-future')))
        self.pick(self.window.positions, 1)
        self.assertEqual(self.caption(), '')

    def test_a_broker_difference_and_a_position_are_never_selected_together(self):
        self.enter(LOCAL, reconciliation=(difference(), difference(instrument_id='TWSE:2317')))
        self.pick(self.window.positions)
        self.assertTrue(self.caption())
        self.pick(self.window.reconciliation, 1)
        self.assertEqual((selected_id(self.window.positions), self.caption()), ('', ''))
        self.window.flatten_selected()
        self.assertEqual(self.window.notice.text(), ui_text('v2.reconciliation_cannot_flatten'))
        self.pick(self.window.positions)
        self.assertEqual(selected_id(self.window.reconciliation), '')
        self.assertTrue(self.caption())
        self.pick(self.window.reconciliation)
        self.apply(positions=())
        self.assertTrue(selected_id(self.window.reconciliation), 'a position that goes away does not take the other selection')
        self.assertEqual(self.facade.commands, [])

    def test_the_selected_order_follows_its_row_and_leaves_with_it(self):
        self.enter(SIM)
        owned = self.facade.state.orders[0]
        others = tuple(replace(owned, order_id=name) for name in ('strategy-order-1', 'strategy-order-2'))
        self.apply(orders=(*others, owned))
        self.pick(self.window.orders, 2)
        self.apply(orders=(owned, *others))
        self.assertEqual(selected_id(self.window.orders), 'owned-order')
        (sent,), _ = self.click('manual_cancel')
        self.assertEqual(sent.manual_mutation.order_id, 'owned-order')
        self.control('manual_cancel').setFocus()
        self.apply(orders=others)
        self.assertEqual((selected_id(self.window.orders), self.caption('order_actions')), ('', ''))
        self.assertIs(self.window.focusWidget(), self.window.orders)

    def test_a_position_that_changes_during_the_confirmation_is_not_replaced_by_another(self):
        self.enter(SIM)
        held = self.facade.state.positions[0]
        self.pick(self.window.positions)
        asked = []

        def vanish(text):
            asked.append(text)
            self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, positions=(replace(held, lot_id='another'),))
            self.window.apply_state(self.facade.state)
            return True

        with patch.object(self.window, '_confirm', side_effect=vanish):
            QTest.mouseClick(self.control('flatten_button'), Qt.MouseButton.LeftButton)
            self.drain()
        self.assertEqual(([command.action for command in self.facade.commands], len(asked)), ([UiAction.PREVIEW_MANUAL], 1))
        # The other one looks the same, so the line says which of the two it speaks of.
        pressed = 'TWSE:2330 · 做多／買進 1 張 · manual-1 v1 · 2026-10-23 進場 · 按下時在第 1 列'
        self.assertEqual(self.window.notice.text(), not_closed(ui_text('v2.state_conflict'), pressed))
        self.assertEqual(self.caption(), '')


def third_twin(position):
    return replace(position, lot_id='lot-4444', instrument_id='TWSE:4444')


class ReasonTests(PageCase):
    def texts(self):
        """Everything the page itself says, and every hint of its buttons and of the stop in the top bar."""
        page = self.window.pages.widget(3).widget()
        shown = [label.text() for label in page.findChildren(QLabel) if label.isVisible()]
        controls = [*page.findChildren(QAbstractButton), self.window.automatic_controls.stop, self.window.automatic_controls.header_resume]
        header = self.window.automatic_controls.header
        return '\n'.join([*shown, *(control.toolTip() for control in controls if control.isVisible()), header.text(), header.toolTip()])

    def test_every_button_in_every_state_works_or_says_why_not(self):
        automatic = {
            'running': AutomaticView('RUNNING', ()),
            'waiting': AutomaticView('WAITING_SESSION', ('daily_waiting_session',)),
            'paused': AutomaticView('PAUSED_WAITING_RESUME', ('program_restarted',)),
            'unknown': AutomaticView('A_LATER_STATE', ()),
            'fault': FAULT['automatic'],
        }
        manual = self.facade.state.manual
        books = {'ready': manual, 'halted': replace(manual, halted=True), 'missing': ManualTradingView(reasons=('not_connected',))}
        checked = 0
        for environment, reachable, (name, view), (book, values), held in product(
            (LOCAL, SIM, LIVE), (True, False), automatic.items(), books.items(), (True, False)
        ):
            with self.subTest(environment=environment.value, reachable=reachable, automatic=name, book=book, held=held):
                facts = dict(automatic=view, manual=values)
                if name == 'fault':
                    facts = {**FAULT, 'manual': replace(values, can_mutate=False, reasons=('engine_fault',))}
                if not held:
                    self.positions('lot-1')
                    facts.update(positions=(), orders=())
                self.enter_held(environment, reachable, facts)
                if held:
                    self.window.positions.selectRow(0)
                    self.window.orders.selectRow(0)
                sound = reachable and name != 'fault'
                usable = environment is SIM and sound and book != 'missing'
                expected = {
                    'flatten_button': environment is LOCAL or usable,
                    'transfer_button': True,
                    'manual_cancel': usable,
                    'manual_amend': usable,
                    'stop_button': True,
                    'cancel_entries_button': environment is not LIVE,
                    'reconcile_button': True,
                    # After a fault it stays as it was before the redesign: the engine refuses, and the hint says so.
                    'resume_button': environment is LOCAL or (environment is SIM and reachable and book == 'halted'),
                    'trading_auto_reconcile': True,
                    'trading_auto_resume': False,  # nothing was reconciled here
                }
                for control in ACTIONS:
                    self.assertEqual(self.control(control).isVisible(), held, control)
                for control, enabled in expected.items():
                    button = self.control(control)
                    if button.isVisible():
                        self.assertEqual(button.isEnabled(), enabled, control)
                        self.assertTrue(button.toolTip() and button.toolTip() == button.accessibleDescription(), control)
                        self.assertNotEqual(button.toolTip(), button.text())
                if not sound:
                    said = self.texts()
                    for promise in PROMISES:
                        self.assertNotIn(promise, said)
                    self.assertIn('引擎故障' if name == 'fault' else '讀不到引擎', self.window.trading_environment_notice.text())
                self.assert_reasons_are_visible(environment, held, expected)
                checked += 1
        self.assertEqual(checked, 180)
        self.assertEqual(self.facade.commands, [])

    def enter_held(self, environment, reachable, facts):
        if not self.facade.state.positions:
            state = self.facade.state
            self.facade.state = replace(state, positions=(self.held,), orders=(self.order(),))
        self.enter(environment, 'normal' if reachable else 'unreachable', **facts)

    @staticmethod
    def order():
        return OrderView('owned-order', 'TWSE:2330', Side.BUY, 1000, 0, QuantityUnit.SHARE, 'ACCEPTED', False, 'sim-stock')

    def assert_reasons_are_visible(self, environment, held, expected):
        for names, line in (
            (ACTIONS[:2], 'position_actions_reason'),
            (ACTIONS[2:], 'order_actions_reason'),
            (('stop_button', 'cancel_entries_button'), 'trading_stop_reason'),
            (('reconcile_button', 'resume_button'), 'trading_resume_reason'),
        ):
            if (held or names[0] not in ACTIONS) and not all(expected[name] for name in names):
                self.assertTrue(self.widget(line, QLabel).isVisible() and self.widget(line, QLabel).text(), line)

    def test_an_automatic_state_this_version_does_not_know_is_not_called_running(self):
        self.window.style_automatic_controls = style_automatic_controls
        self.enter(SIM, automatic=AutomaticView('A_LATER_STATE', ()))
        resume = self.control('trading_auto_resume')
        self.assertEqual((resume.isEnabled(), resume.toolTip()), (False, ui_text('ux2.trading.auto_unknown')))
        self.assertEqual(self.widget('trading_auto_resume_reason', QLabel).text(), ui_text('ux2.trading.auto_unknown'))
        self.assertEqual(self.window.automatic_controls.header.property('status'), 'warning')
        self.enter(SIM)
        self.assertEqual(self.window.automatic_controls.header.property('status'), 'success')
        self.assertEqual(resume.toolTip(), '自動執行中，不需要恢復。')

    def test_the_words_leave_when_the_engine_answers_again_at_the_same_version(self):
        self.window.style_automatic_controls = style_automatic_controls
        for environment in (LOCAL, SIM):
            self.enter(environment)
            self.pick(self.window.positions)
            before = self.texts()
            self.facade.failure = True
            self.window.refresh()
            self.drain()
            controls = self.window.automatic_controls
            self.assertEqual((controls.header.text(), controls.header.property('status')), (ui_text('ux2.unknown_state'), 'warning'))
            self.assertIn('讀不到引擎', self.window.reconciliation_status.text())
            self.assertIn('不能確定停止指令會送達', controls.stop.toolTip())
            self.assertIn('不能確定停止指令會送達', self.window.stop_button.toolTip())
            self.assertTrue(self.window.trading_environment_notice.property('engineWarning'))
            self.facade.failure = False
            self.window.refresh()
            self.drain()
            self.assertEqual(self.texts(), before)
            self.assertFalse(self.window.trading_environment_notice.property('engineWarning'))

    def test_a_failed_stop_is_said_on_the_page_as_well(self):
        self.enter(SIM)
        gate = threading.Event()
        snapshot = self.facade.snapshot
        with patch.object(self.facade, 'snapshot', side_effect=lambda: (gate.wait(2), snapshot())[1]), patch.object(self.window, '_confirm', return_value=True):
            self.window.refresh()
            self.window.stop_button.click()
            self.facade.failure = True
            gate.set()
            self.drain()
        self.assertFalse(self.window._engine_reachable)
        self.assertIn('不能確定停止指令會送達', self.window.stop_button.toolTip())
        self.assertIn('不能確定停止指令會送達', self.window.automatic_controls.stop.toolTip())
        self.facade.failure = False

    def test_after_a_fault_nobody_is_sent_to_a_reconciliation_or_a_broker_that_is_not_there(self):
        for environment, place in ((LOCAL, '重新啟動程式'), (SIM, '券商端')):
            self.enter(environment, 'fault')
            self.assertEqual(self.window.reconciliation_status.text(), '引擎故障，無法對帳；重新啟動程式後再對帳。')
            for control in (self.window.stop_button, self.window.overview_stop, self.window.automatic_controls.stop):
                self.assertIn('按這個按鈕不會撤單', control.toolTip())
                self.assertIn(place, control.toolTip())
            if environment is LOCAL:
                self.assertNotIn('券商端', self.window.stop_button.toolTip())

    def test_why_a_position_cannot_be_closed_here(self):
        self.enter(SIM)
        held, manual = self.facade.state.positions[0], self.facade.state.manual
        for name, facts, reason in (
            ('another book', dict(positions=(replace(held, strategy_id='strategy-1'),)), 'ux2.trading.not_manual_position'),
            ('another account', dict(positions=(replace(held, account_ref='sim-other'),)), 'ux2.trading.other_account'),
            ('no book', dict(manual=replace(manual, confirmed=False)), 'm2m.need_book'),
            ('not reconciled', dict(manual=replace(manual, can_mutate=False, reasons=('reconciliation_required',))), 'm2m.need_observation'),
            ('no connection', dict(manual=ManualTradingView(reasons=('not_connected',))), 'm2m.need_connection'),
        ):
            with self.subTest(name):
                self.enter(SIM, **{'positions': (held,), 'manual': manual, **facts})
                self.pick(self.window.positions)
                self.assertFalse(self.window.flatten_button.isEnabled())
                self.assertEqual(self.widget('position_actions_reason', QLabel).text(), ui_text(reason))
                self.assertEqual(self.click('flatten_button'), ((), ()))

    def test_no_strategy_can_take_a_position_over(self):
        self.enter(LOCAL, strategies=())
        self.pick(self.window.positions)
        self.assertEqual(self.widget('position_actions_reason', QLabel).text(), ui_text('ux2.trading.no_destination'))


class EverySecondTests(PageCase):
    def test_scroll_selection_and_focus_survive_the_reading_of_every_second(self):
        self.enter(SIM)
        orders = tuple(replace(self.facade.state.orders[0], order_id=f'order-{index}') for index in range(30))
        manual = replace(self.facade.state.manual, halted=True)
        self.apply(positions=self.positions(*(f'lot-{1000 + index}' for index in range(30))), orders=(*orders, self.facade.state.orders[0]), manual=manual)
        page, positions, order_table = self.window.pages.widget(3), self.window.positions, self.window.orders
        self.pick(positions, 12)
        self.pick(order_table, 30)
        # Qt itself scrolls a clicked row fully into view once the time for a double click is over; that is not a reading.
        QTest.qWait(QApplication.doubleClickInterval() + 200)
        form = self.window.manual_controls.form
        for control in (self.window.flatten_button, self.window.manual_controls.cancel, self.window.resume_button, form.preview_button, form.price, positions):
            control.setFocus()
            page.verticalScrollBar().setValue(140)
            places = [bar.value() for bar in (page.verticalScrollBar(), positions.verticalScrollBar(), order_table.verticalScrollBar())]
            for changed in (False, True):
                with self.subTest(focus=control.objectName(), changed=changed):
                    if changed:
                        state = self.facade.state
                        self.facade.state = replace(state, version=state.version + 1, quote_revision=state.quote_revision + 1, daily_pnl=Decimal(state.version))
                    self.window.refresh()
                    self.drain()
                    self.assertIs(self.window.focusWidget(), control)
                    self.assertEqual((selected_id(positions), selected_id(order_table)), ('lot-1012', 'owned-order'))
                    now = [bar.value() for bar in (page.verticalScrollBar(), positions.verticalScrollBar(), order_table.verticalScrollBar())]
                    self.assertEqual(now, places)
                    self.assertTrue(control.isEnabled())

    def held_reading(self):
        """A reading of the state that has not come back yet."""
        gate, entered, snapshot = threading.Event(), threading.Event(), self.facade.snapshot

        def wait():
            entered.set()
            gate.wait(2)
            return snapshot()

        patcher = patch.object(self.facade, 'snapshot', side_effect=wait)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.window.refresh()
        self.assertTrue(entered.wait(1))
        return gate

    def test_a_press_during_a_reading_is_answered_and_not_sent_later(self):
        self.enter(SIM, manual=replace(self.facade.state.manual, halted=True))
        self.pick(self.window.positions)
        self.pick(self.window.orders)
        form = self.window.manual_controls.form
        form.price.setText('40')
        form.stop.setText('39')
        for name in ('flatten_button', 'manual_cancel', 'manual_amend', 'resume_button', 'manual_preview', 'manual_test'):
            with self.subTest(name):
                gate = self.held_reading()
                self.window.feedback_bar.close_button.click()
                self.window._feedback('')
                self.window._not_sent = ''
                with patch.object(self.window, '_confirm') as confirm:
                    QTest.mouseClick(self.control(name), Qt.MouseButton.LeftButton)
                confirm.assert_not_called()
                refused = ui_text('ux2.not_sent')
                self.assertEqual(self.window.feedback_bar.message.text(), not_closed(refused) if name == 'flatten_button' else refused)
                gate.set()
                self.drain()
                self.assertEqual(self.facade.commands, [])

    def test_what_was_confirmed_during_a_reading_and_is_not_sent_is_said(self):
        self.enter(SIM, manual=replace(self.facade.state.manual, halted=True))
        self.pick(self.window.orders)
        for name in ('manual_cancel', 'resume_button'):
            with self.subTest(name):
                gates = []
                with patch.object(self.window, '_confirm', side_effect=lambda _text: (gates.append(self.held_reading()), True)[1]):
                    QTest.mouseClick(self.control(name), Qt.MouseButton.LeftButton)
                self.assertEqual(self.window.feedback_bar.message.text(), ui_text('ux2.not_sent'))
                gates[0].set()
                self.drain()
                self.assertEqual(self.facade.commands, [])

    def test_a_position_that_was_not_closed_is_said_until_it_is_closed_or_tried_again(self):
        """Closing in the simulation takes a preview, a question and an order; each of them can fail."""
        self.enter(SIM)
        self.pick(self.window.positions)
        send, bar = self.facade.execute, self.window.feedback_bar
        refusals = {
            'preview refused': (UiAction.PREVIEW_MANUAL, UiReceipt(False, 'risk_rejected', 'refused')),
            'order refused': (UiAction.SUBMIT_MANUAL, UiReceipt(False, 'risk_rejected', 'refused')),
            'changed while asking': (None, None),
        }
        for name, (action, receipt) in refusals.items():
            with self.subTest(name):
                self.enter(SIM)

                def answer(_text):
                    if action is None:
                        self.apply(daily_pnl=Decimal(7))
                    return True

                with (
                    patch.object(self.facade, 'execute', side_effect=lambda command: receipt if command.action is action else send(command)),
                    patch.object(self.window, '_confirm', side_effect=answer),
                ):
                    self.control('flatten_button').click()
                    self.drain()
                failure = not_closed('refused' if receipt else ui_text('v2.state_conflict'))
                self.assertEqual(bar.message.text(), failure)
                self.window.manual_controls.intents.pending.clear()
                self.window.command(UiAction.RECONCILE)
                self.drain()
                self.assertEqual(bar.message.text().split('\n'), [failure, ui_text('v2.completed')])
                for self.facade.failure in (True, False):
                    self.window.refresh()
                    self.drain()
                self.assertEqual(bar.message.text(), failure)
        with patch.object(self.window, '_confirm', return_value=True):
            self.control('flatten_button').click()
            self.drain()
        self.assertEqual(bar.message.text(), ui_text('v2.completed'))

    def test_a_position_that_cannot_be_closed_now_stays_said_as_well(self):
        send, bar = self.facade.execute, self.window.feedback_bar

        def not_allowed(command):
            receipt = send(command)
            manual = self.facade.state.manual
            if command.action is UiAction.PREVIEW_MANUAL:
                self.facade.state = replace(
                    self.facade.state, manual=replace(manual, preview=replace(manual.preview, allowed=False, reasons=('risk_rejected',)))
                )
            return receipt

        ready, held = self.facade.state.manual, self.facade.state.positions[0]
        silent = replace(ready, instruments=tuple(replace(item, bid=None, ask=None) for item in ready.instruments))
        owned = replace(held, account_ref='sim-stock', strategy_id='manual-1')
        for name, failure, facts in (
            ('not allowed', reason_text('risk_rejected'), {}),
            ('no quote', ui_text('m2m.stale_quote'), {'manual': silent}),
            ('nothing to sell', ui_text('u2.exit_unavailable'), {'positions': (replace(owned, sellable_quantity=0),)}),
        ):
            with self.subTest(name):
                self.enter(SIM, **{'manual': ready, **facts})
                self.pick(self.window.positions)
                with patch.object(self.facade, 'execute', side_effect=not_allowed), patch.object(self.window, '_confirm') as confirm:
                    self.control('flatten_button').click()
                    self.drain()
                confirm.assert_not_called()
                self.window.command(UiAction.RECONCILE)
                self.drain()
                self.assertEqual(bar.message.text().split('\n'), [not_closed(failure), ui_text('v2.completed')])

    def test_a_flatten_pressed_during_another_command_stays_refused_in_sight(self):
        self.enter(SIM)
        self.pick(self.window.positions)
        gate = self.held_reading()
        self.control('flatten_button').click()
        gate.set()
        self.drain()
        self.window.command(UiAction.RECONCILE)
        self.drain()
        self.assertEqual(self.window.feedback_bar.message.text().split('\n'), [not_closed(ui_text('ux2.not_sent')), ui_text('v2.completed')])

    def test_closing_another_position_does_not_hide_the_one_that_was_not_closed(self):
        bar = self.window.feedback_bar
        for environment, account in ((SIM, 'sim-stock'), (LOCAL, 'local-stock')):
            with self.subTest(environment.value):
                held = replace(self.facade.state.positions[0], account_ref=account, strategy_id='manual-1', sellable_quantity=1000)
                manual = self.facade.state.manual
                quoted = (manual.instruments[0], replace(manual.instruments[0], instrument_id='TWSE:2317'))
                self.enter(
                    environment,
                    positions=(replace(held, lot_id='lot-1', instrument_id='TWSE:2330'), replace(held, lot_id='lot-2', instrument_id='TWSE:2317')),
                    manual=replace(manual, instruments=quoted, preview=None),
                )
                bar.close_button.click()
                refusal = patch.object(self.facade, 'execute', side_effect=lambda command: UiReceipt(False, 'risk_rejected', 'refused'))
                failure = f'「平倉 TWSE:2330」沒有確認完成（帳戶 {account}）：refused'
                self.pick(self.window.positions, 0)
                with refusal:
                    self.click('flatten_button')
                self.assertEqual(bar.message.text(), failure)
                self.pick(self.window.positions, 1)
                sent, _ = self.click('flatten_button')
                self.assertEqual(sent[-1].manual_order.exit_lot_id if environment is SIM else sent[-1].target_id, 'lot-2')
                self.assertEqual(bar.message.text().split('\n'), [failure, ui_text('v2.completed')])
                self.pick(self.window.positions, 0)
                self.click('flatten_button')
                self.assertEqual(bar.message.text(), ui_text('v2.completed'))

    REFUSED = UiReceipt(False, 'risk_rejected', 'refused')

    def two_lots(self, environment, account, **second):
        """Two positions of one instrument; `second` is how the later one differs."""
        held = replace(
            self.facade.state.positions[0], account_ref=account, strategy_id='manual-1', sellable_quantity=1000, quantity=1000, entry_day='2026-12-01'
        )
        manual = self.facade.state.manual
        lots = (replace(held, lot_id='lot-1'), replace(held, lot_id='lot-2', **second))
        self.enter(environment, positions=lots, manual=replace(manual, instruments=manual.instruments[:1], preview=None))
        self.window.feedback_bar.close_button.click()
        return tuple(f'TWSE:2330 · 做多／買進 1 張 · manual-1 v{lot.strategy_version} · {lot.entry_day} 進場' for lot in lots)

    def close_lot(self, row, *, refused=False, confirm=True):
        self.pick(self.window.positions, row)
        send = self.facade.execute
        with patch.object(self.facade, 'execute', side_effect=lambda command: self.REFUSED if refused else send(command)):
            sent, asked = self.click('flatten_button', confirm=confirm)
        self.window.manual_controls.intents.pending.clear()
        return sent, asked

    def lines(self):
        return self.window.feedback_bar.message.text().split('\n')

    def test_two_positions_of_one_instrument_each_keep_their_own_failure(self):
        for environment, account in ((SIM, 'sim-stock'), (LOCAL, 'local-stock')):
            for name, second in (('entry day', {'entry_day': '2026-12-02'}), ('strategy version', {'strategy_version': 9}), ('alike', {})):
                with self.subTest(environment.value, differs=name):
                    first, other = self.two_lots(environment, account, **second)
                    if not second:
                        first, other = first + ' · 按下時在第 1 列', other + ' · 按下時在第 2 列'
                    failures = [f'「平倉 {lot}」沒有確認完成（帳戶 {account}）：refused' for lot in (first, other)]
                    self.assertNotEqual(*failures)
                    self.close_lot(0, refused=True)
                    self.assertEqual(self.lines(), failures[:1])
                    self.close_lot(1, refused=True)
                    self.assertEqual(self.lines(), failures)
                    self.assertNotIn('lot-', self.window.feedback_bar.message.text())
                    self.close_lot(0)
                    self.assertEqual(self.lines(), [failures[1], ui_text('v2.completed')])
                    self.close_lot(1)
                    self.assertEqual(self.lines(), [ui_text('v2.completed')])

    def test_a_close_that_was_declined_takes_no_failure_away(self):
        for environment, account in ((SIM, 'sim-stock'), (LOCAL, 'local-stock')):
            for row in (1, 0):  # the other position, and the very one that was refused
                with self.subTest(environment.value, row=row):
                    first, _ = self.two_lots(environment, account, entry_day='2026-12-02')
                    self.close_lot(0, refused=True)
                    failure = f'「平倉 {first}」沒有確認完成（帳戶 {account}）：refused'
                    _, asked = self.close_lot(row, confirm=False)
                    self.assertEqual(len(asked), 1)
                    self.assertEqual(self.lines()[0], failure)

    def test_failures_of_two_lots_differ_even_when_each_was_alone_when_it_was_pressed(self):
        first, other = self.two_lots(LOCAL, 'local-stock', entry_day='2026-12-02')
        lots = self.facade.state.positions
        for lot in lots:
            self.apply(positions=(lot,))
            self.close_lot(0, refused=True)
        self.assertEqual(self.lines(), [f'「平倉 {lot}」沒有確認完成（帳戶 local-stock）：refused' for lot in (first, other)])

    def test_a_position_that_was_alone_gets_its_detail_when_another_of_the_instrument_comes(self):
        for name, second in (('entry day', {'entry_day': '2026-12-02'}), ('alike', {})):
            with self.subTest(differs=name):
                first, _ = self.two_lots(LOCAL, 'local-stock', **second)
                lots = self.facade.state.positions
                self.apply(positions=lots[:1])
                self.close_lot(0, refused=True)
                alone = '「平倉 TWSE:2330」沒有確認完成（帳戶 local-stock）：refused'
                self.assertEqual(self.lines(), [alone])
                self.apply(positions=lots)
                first += '' if second else ' · 按下時在第 1 列'
                self.assertEqual(self.lines(), [f'「平倉 {first}」沒有確認完成（帳戶 local-stock）：refused'])
                self.assertIn(first, self.window.notice.text())
                self.apply(positions=lots[:1])
                self.assertEqual(self.lines(), [alone])

    def test_a_close_keeps_the_row_it_was_pressed_in_when_the_preview_brings_another_order(self):
        first, _ = self.two_lots(SIM, 'sim-stock')
        lots, send, sent = self.facade.state.positions, self.facade.execute, []
        self.pick(self.window.positions, 0)

        def execute(command):
            if command.action is not UiAction.PREVIEW_MANUAL:
                sent.append(command.manual_order.exit_lot_id)
                return self.REFUSED
            receipt = send(command)
            self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, positions=lots[::-1])
            return receipt

        with patch.object(self.facade, 'execute', side_effect=execute), patch.object(self.window, '_confirm', return_value=True):
            self.window.flatten_button.click()
            self.drain()
        self.assertEqual([lot.lot_id for lot in self.window.state.positions], ['lot-2', 'lot-1'])
        self.assertEqual(sent, ['lot-1'])
        self.assertEqual(self.lines(), [f'「平倉 {first} · 按下時在第 1 列」沒有確認完成（帳戶 sim-stock）：refused'])

    def test_a_close_is_named_by_the_account_it_was_pressed_in(self):
        """The account changes, and the position leaves, while the question is open or the preview is answered."""
        held = self.facade.state.positions
        for environment, account in ((SIM, 'sim-stock'), (LOCAL, 'local-stock')):
            with self.subTest(environment.value):
                self.apply(positions=held)
                self.two_lots(environment, account)
                self.apply(positions=self.facade.state.positions[:1])
                self.pick(self.window.positions, 0)
                send = self.facade.execute

                def leave():
                    self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, account_ref='other', positions=())

                def execute(command):
                    if command.action is not UiAction.PREVIEW_MANUAL:
                        return self.REFUSED
                    receipt = send(command)
                    leave()
                    return receipt

                def ask(_text):
                    leave()
                    self.window.apply_state(self.facade.state)
                    return True

                with patch.object(self.facade, 'execute', side_effect=execute), patch.object(self.window, '_confirm', side_effect=ask):
                    self.window.flatten_button.click()
                    self.drain()
                self.assertEqual(self.window.state.account_ref, 'other')
                self.assertEqual(
                    self.lines(), [f'「平倉 TWSE:2330」沒有確認完成（帳戶 {account}）：' + (ui_text('v2.state_conflict') if environment is SIM else 'refused')]
                )

    def test_a_stop_of_one_environment_does_not_speak_for_the_other(self):
        """Before the first sign-in the account has the same name in both."""
        name = 'sinopac-pending'
        self.enter(SIM, account_ref=name)
        with patch.object(self.facade, 'execute', side_effect=lambda command: self.REFUSED):
            self.window.command(UiAction.STOP_NEW)
            self.drain()
        self.assertEqual(self.lines(), [f'「停止新倉」沒有確認完成（帳戶 {name}）：refused'])
        self.enter(LIVE, account_ref=name)
        elsewhere = f'「停止新倉」沒有確認完成（帳戶 {name} · 券商模擬）：refused'
        self.assertEqual(self.lines(), [elsewhere])
        self.window.command(UiAction.STOP_NEW)
        self.drain()
        self.assertEqual(self.lines(), [elsewhere, ui_text('v2.completed')])
        self.enter(SIM, account_ref=name)
        self.assertEqual(self.lines()[0], f'「停止新倉」沒有確認完成（帳戶 {name}）：refused')
        self.window.command(UiAction.STOP_NEW)
        self.drain()
        self.assertEqual(self.lines(), [ui_text('v2.completed')])

    def test_a_refused_change_of_environment_leaves_no_button_on_that_was_off(self):
        self.enter(SIM, positions=(replace(self.facade.state.positions[0], account_ref='sim-stock', strategy_id='strategy-1'),))
        self.pick(self.window.positions)
        self.assertFalse(self.window.flatten_button.isEnabled())
        with patch.object(self.window, '_confirm', return_value=False):
            self.window.trading_environment.setCurrentIndex(self.window.trading_environment.findData(LIVE))
        self.assertFalse(self.window.flatten_button.isEnabled() or self.window.resume_button.isEnabled())
        self.assertEqual(self.facade.commands, [])


class KeyboardTests(PageCase):
    def test_tab_walks_the_page_from_top_to_bottom_and_leaves_every_table(self):
        self.enter(SIM, manual=replace(self.facade.state.manual, halted=True), reconciliation=(difference(),))
        self.pick(self.window.positions)
        self.pick(self.window.orders)
        page = self.window.pages.widget(3).widget()
        self.window.activateWindow()
        self.window.trading_environment.setFocus()
        seen = [self.window.trading_environment]
        for _ in range(60):
            QTest.keyClick(self.window.focusWidget(), Qt.Key.Key_Tab)
            focused = self.window.focusWidget()
            if not page.isAncestorOf(focused):
                break
            seen.append(focused)
        self.assertFalse(page.isAncestorOf(self.window.focusWidget()), 'Tab never leaves the page')
        self.assertEqual(len(seen), len(set(map(id, seen))))
        places = [self.top(widget) for widget in seen]
        for (first, above), (second, below) in zip(zip(seen, places), zip(seen[1:], places[1:])):
            beside = second.mapTo(page, QPoint(0, 0)).x() > first.mapTo(page, QPoint(0, 0)).x()  # the next group in the same row
            self.assertTrue(below >= above - 5 or beside, (first.objectName(), second.objectName()))
        names = [widget.objectName() for widget in seen]
        for name in ('positions', *ACTIONS[:2], 'orders', *ACTIONS[2:], 'stop_button', 'cancel_entries_button', 'reconcile_button', 'resume_button'):
            self.assertIn(name, names)
        reachable = [
            widget
            for kind in (QAbstractButton, QComboBox, QLineEdit, QSpinBox, QTableWidget)
            for widget in page.findChildren(kind)
            if widget.isVisible() and widget.isEnabled() and widget.focusPolicy() & Qt.FocusPolicy.TabFocus
        ]
        missing = [widget.objectName() for widget in reachable if widget not in seen and not isinstance(widget.parentWidget(), QSpinBox)]
        self.assertEqual(missing, [])
        for widget in reachable:
            if not isinstance(widget.parentWidget(), QSpinBox):
                self.assertTrue(widget.accessibleName(), widget.objectName())

    def test_a_position_is_chosen_and_closed_with_the_keyboard_alone(self):
        self.enter(LOCAL)
        self.window.activateWindow()
        self.window.positions.setFocus()
        self.assertEqual(self.caption(), '')
        QTest.keyClick(self.window.positions, Qt.Key.Key_Space)
        self.assertIn('TWSE:2330', self.caption())
        QTest.keyClick(self.window.positions, Qt.Key.Key_Tab)
        self.assertIs(self.window.focusWidget(), self.window.flatten_button)
        with patch.object(self.window, '_confirm', return_value=True) as confirm:
            QTest.keyClick(self.window.flatten_button, Qt.Key.Key_Space)
            self.drain()
        confirm.assert_called_once()
        self.assertEqual([(command.action, command.target_id) for command in self.facade.commands], [(UiAction.FLATTEN, 'lot-1')])

    def test_the_focus_never_falls_on_a_button_that_sends_without_asking(self):
        for name, stay in (('manual_cancel', True), ('manual_amend', True), ('manual_cancel', False)):
            with self.subTest(name, pressed=stay):
                self.enter(SIM)
                self.pick(self.window.orders)
                self.window.activateWindow()
                control, visited = self.control(name), []
                control.setFocus()
                self.assertIs(self.window.focusWidget(), control)
                self.app.focusChanged.connect(lambda _old, new, seen=visited: seen.append(new))
                self.addCleanup(self.app.focusChanged.disconnect)
                with patch.object(self.window, '_confirm', return_value=True), patch.object(QInputDialog, 'getText', return_value=('41', True)):
                    if stay:
                        QTest.keyClick(control, Qt.Key.Key_Space)
                    else:  # the button goes off by itself
                        self.apply(manual=replace(self.facade.state.manual, can_mutate=False))
                    self.assertIs(self.window.focusWidget(), self.window.orders)
                    self.drain()
                self.app.focusChanged.disconnect()
                self.doCleanups()
                self.assertIs(self.window.focusWidget(), self.window.orders)
                self.assertFalse({self.window.reconcile_button, self.control('trading_auto_reconcile')} & set(visited))
                self.apply(manual=replace(self.facade.state.manual, can_mutate=True))
        self.assertEqual([command.action for command in self.facade.commands], [UiAction.CANCEL_MANUAL, UiAction.AMEND_MANUAL])


if __name__ == '__main__':
    unittest.main()
