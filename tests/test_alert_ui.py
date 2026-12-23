"""Offscreen alert forms, validation, record navigation and local notification."""

from dataclasses import replace
from datetime import timedelta
import unittest

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QHeaderView, QPushButton

from desktop_app.features.trading import alert_panel
from desktop_app.features.trading.alert_panel import AlertPanel, AlertRuleDialog
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.alert_service import AlertService
from quantlab.trading.domain.alerts import RULE_KINDS, AlertKind
from tests.test_alert_rules import ID, NOW, fixtures


class MemoryStore:
    warning = ''

    def __init__(self):
        self.rules = ()
        self.events = ()

    def load_rules(self):
        return self.rules

    def save_rules(self, rules):
        self.rules = rules

    def load_events(self, now):
        return self.events

    def append_event(self, event):
        self.events = (*self.events, event)


class AlertUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_exact_twelve_labels_order_and_dynamic_scope_fields(self):
        dialog = AlertRuleDialog(ID)
        self.addCleanup(dialog.deleteLater)
        expected = (
            '價格突破／跌破',
            '漲跌幅超過',
            '短時間急漲急跌',
            '創當日新高／新低',
            '突破前日高／跌破前日低',
            '量能放大',
            '均線交叉',
            'KD 黃金／死亡交叉',
            '漲停相關',
            '跌停相關',
            '1 秒急漲急跌',
            '爆量大單',
        )
        self.assertEqual(12, dialog.kind.count())
        self.assertEqual(expected, tuple(dialog.kind.itemText(i) for i in range(12)))
        self.assertEqual(list(RULE_KINDS), [dialog.kind.itemData(i) for i in range(12)])
        self.assertEqual({'price', 'direction'}, set(dialog.editors))
        self.assertEqual(2, dialog.scope.count())
        for index, kind in enumerate(RULE_KINDS):
            dialog.kind.setCurrentIndex(index)
            self.assertEqual(3 if index >= 8 else 2, dialog.scope.count())
            self.assertTrue(dialog.kind.accessibleName())
            self.assertTrue(dialog.scope.accessibleName())
            self.assertTrue(dialog.cooldown.accessibleName())
            for editor in dialog.editors.values():
                self.assertTrue(editor.accessibleName())
            if kind == AlertKind.VOLUME_SURGE:
                self.assertEqual(3, dialog.editors['period'].count())
            if kind == AlertKind.MA_CROSS:
                self.assertEqual(4, dialog.editors['period'].count())
        for button in dialog.findChildren(QPushButton):
            self.assertTrue(button.accessibleName())

    def test_validation_beside_field_and_creation(self):
        dialog = AlertRuleDialog(ID)
        self.addCleanup(dialog.deleteLater)
        dialog.editors['price'].setText('0')
        dialog.create_rule()
        self.assertIsNone(dialog.rule)
        self.assertEqual(ui_text('alert.invalid'), dialog.error.text())
        self.assertEqual(ui_text('alert.invalid'), dialog.field_errors['price'].text())
        dialog.editors['price'].setText('600.00')
        dialog.create_rule()
        self.assertEqual('600.00', str(dialog.rule.params['price']))
        self.assertEqual(60, dialog.rule.cooldown_seconds)
        self.assertEqual(ID, dialog.rule.instrument_id)

    def test_record_navigation_taipei_order_colors_notification_and_clear(self):
        service = AlertService(MemoryStore(), now=NOW)
        select, notify, status = [], [], []
        panel = AlertPanel(
            service,
            lambda: ID,
            lambda *args: select.append(args),
            instrument_name=lambda key: '台積電',
            notify=notify.append,
            rise_fall_colors=lambda: ('#ff0000', '#00ff00'),
        )
        self.addCleanup(panel.deleteLater)
        panel.latest_changed.connect(status.append)
        rule, observation = next(fixtures())
        service.add_rule(rule)
        service.observe(observation)
        panel.refresh()
        self.assertEqual('08:00:00', panel.table.item(0, 0).text())
        self.assertEqual('台積電', panel.table.item(0, 1).text())
        self.assertEqual('#ff0000', panel.table.item(0, 2).foreground().color().name())
        self.assertEqual([panel.table.horizontalHeaderItem(column).text() for column in range(panel.table.columnCount())], ['時間', '名稱', '內容'])
        for column in range(3):  # what the table no longer shows is one hover away, whatever cell is hovered
            for part in ('08:00:00', '2330', '台積電', alert_panel.KIND_LABELS[rule.kind], panel.table.item(0, 2).text()):
                self.assertIn(part, panel.table.item(0, column).toolTip())
        panel.resize(330, 200)
        panel.show()
        QApplication.processEvents()
        header = panel.table.horizontalHeader()
        self.assertGreater(header.sectionSize(2), header.sectionSize(0) + header.sectionSize(1))
        self.assertFalse(panel.table.horizontalScrollBar().isVisible())
        panel.select_event(panel.table.item(0, 0))
        self.assertEqual([(ID, NOW)], select)
        self.assertEqual(1, len(notify))
        self.assertEqual(notify, status)
        panel.refresh()
        self.assertEqual(1, len(notify))
        panel.clear_events()
        self.assertEqual(0, panel.table.rowCount())

    def test_historical_events_are_not_announced_again(self):
        store = MemoryStore()
        service = AlertService(store, now=NOW)
        rule, observation = next(fixtures())
        service.add_rule(rule)
        service.observe(observation)
        notify = []
        panel = AlertPanel(service, lambda: ID, lambda *args: None, notify=notify.append)
        self.addCleanup(panel.deleteLater)
        self.assertEqual(1, panel.table.rowCount())
        self.assertEqual([], notify)

    def log(self, count, *, name='台積電'):
        """A panel whose log holds `count` events, the newest last."""
        service = AlertService(MemoryStore(), now=NOW)
        rule, observation = next(fixtures())
        service.add_rule(rule)
        service.observe(observation)
        first = service.events[0]
        service.events = tuple(replace(first, event_id=str(n), occurred_at=first.occurred_at + timedelta(seconds=n)) for n in range(count))
        panel = AlertPanel(service, lambda: ID, lambda *args: None, instrument_name=lambda key: name)
        self.addCleanup(panel.deleteLater)
        panel.resize(330, 200)
        panel.show()
        QApplication.processEvents()
        return service, panel

    def test_no_column_is_measured_while_the_log_is_filled(self):
        """The log holds up to 500 events and is refreshed every second in the thread that also serves the stop button."""
        service, panel = self.log(3)
        header, fill, modes = panel.table.horizontalHeader(), panel.table.setItem, set()
        panel.table.setItem = lambda *args: (modes.update(header.sectionResizeMode(n) for n in range(3)), fill(*args))
        service.events = (*service.events, replace(service.events[-1], event_id='new'))
        panel.refresh()
        self.assertTrue(modes)
        self.assertNotIn(QHeaderView.ResizeMode.ResizeToContents, modes)
        self.assertGreaterEqual(panel.table.columnWidth(0), panel.table.sizeHintForColumn(0), 'and afterwards the time is shown in full')

    def test_a_refresh_without_news_leaves_the_table_alone(self):
        service, panel = self.log(3)
        kept = [panel.table.item(row, 0) for row in range(3)]
        panel.refresh()
        self.assertTrue(all(panel.table.item(row, 0) is item for row, item in enumerate(kept)))
        for change in (
            lambda: setattr(panel, 'instrument_name', lambda key: '別名'),
            lambda: setattr(panel, 'rise_fall_colors', lambda: ('#010203', '#040506')),
        ):
            kept = panel.table.item(0, 0)
            change()
            panel.refresh()
            self.assertIsNot(panel.table.item(0, 0), kept)
        self.assertEqual((panel.table.item(0, 1).text(), panel.table.item(0, 1).foreground().color().name()), ('別名', '#010203'))

    @staticmethod
    def shown(panel, row):
        return panel.table.item(row, 0).data(Qt.ItemDataRole.UserRole).event_id

    def test_a_new_alert_moves_neither_the_selection_nor_the_view(self):
        """The newest is on top, so every row below it shifts. Reading an older one must not be interrupted."""
        service, panel = self.log(100)
        table, model = panel.table, panel.table.selectionModel()
        for row in (2, 4):
            model.select(table.model().index(row, 0), model.SelectionFlag.Select | model.SelectionFlag.Rows)
        model.setCurrentIndex(table.model().index(4, 1), model.SelectionFlag.NoUpdate)
        chosen, current = {self.shown(panel, 2), self.shown(panel, 4)}, self.shown(panel, 4)
        table.verticalScrollBar().setValue(50)
        read = self.shown(panel, table.rowAt(0))
        for number in range(3):
            service.events = (*service.events, replace(service.events[-1], event_id=f'new{number}'))
            panel.refresh()
            QApplication.processEvents()
            self.assertEqual(self.shown(panel, table.rowAt(0)), read)
            self.assertEqual({self.shown(panel, index.row()) for index in model.selectedRows()}, chosen)
            self.assertEqual((self.shown(panel, table.currentRow()), table.currentColumn()), (current, 1))
        table.verticalScrollBar().setValue(0)
        service.events = (*service.events, replace(service.events[-1], event_id='newest'))
        panel.refresh()
        QApplication.processEvents()
        self.assertEqual(self.shown(panel, table.rowAt(0)), 'newest', 'at the top the newest one is what the user watches')

    def test_an_alert_that_left_the_log_leaves_no_other_one_selected(self):
        service, panel = self.log(5)
        panel.table.selectRow(4)
        service.events = (*service.events[1:], replace(service.events[-1], event_id='new'))
        panel.refresh()
        self.assertEqual((panel.table.selectionModel().selectedRows(), panel.table.currentRow()), ([], -1))

    def test_a_long_name_leaves_the_content_its_room(self):
        _, panel = self.log(2, name='二十個字的族群名稱二十個字的族群名稱長度')
        header = panel.table.horizontalHeader()
        for width in (330, 600):
            panel.resize(width, 200)
            QApplication.processEvents()
            self.assertGreater(header.sectionSize(2), header.sectionSize(1), width)
            self.assertFalse(panel.table.horizontalScrollBar().isVisible(), width)
        self.assertIn('二十個字的族群名稱二十個字的族群名稱長度', panel.table.item(0, 1).toolTip())

    def test_a_screen_reader_gets_what_the_three_columns_leave_out(self):
        _, panel = self.log(1)
        for column in range(3):
            item = panel.table.item(0, column)
            self.assertEqual(item.data(Qt.ItemDataRole.AccessibleDescriptionRole), item.toolTip())


if __name__ == '__main__':
    unittest.main()
