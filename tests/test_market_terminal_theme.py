"""Scoped terminal selectors preserve dynamic theme, convention and muted states."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QThreadPool
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolButton, QVBoxLayout, QWidget
import shiboken6

from desktop_app.components.charts import CandlestickChart
from desktop_app.features.market.workspace import WorkspacePanel
from desktop_app.features.trading.market_terminal import MarketTerminalWidget
from desktop_app.features.trading.market_terminal_layout import PANEL_IDS, terminal_preset
from desktop_app.shell import theme
from desktop_app.strings.catalog import ui_text
from quantlab.research_core.adapters.market_layout import LayoutStore
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.watch import FIXED_INDICES, WatchInstrument, WatchKind
from tests.test_b4_appearance import contrast_ratio
from tests.test_market_terminal_ui import FakeFacade, STOCK, quote
import trading_runtime

FUTURE = WatchInstrument('TAIFEX:TXFR1', WatchKind.FUTURE, 'TAIFEX', 'TXFR1', '臺股期貨近月')


class TerminalThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = QWidget()
        self.host.setProperty('appearanceTheme', 'light')
        self.host.setProperty('appearanceConvention', 'red_up')
        self.facade = FakeFacade((STOCK.instrument_id,))
        self.widget = MarketTerminalWidget(
            self.facade,
            CandlestickChart(),
            self.facade.state,
            self.host,
            layout_store=LayoutStore(panel_ids=PANEL_IDS, default_layout=terminal_preset()),
            index_chart=CandlestickChart(show_volume=False),
            panel_factory=WorkspacePanel,
            colours=lambda widget: theme.up_down_colors(theme.appearance(widget)[1], theme=theme.appearance(widget)[0], context='market'),
            style_terminal=theme._apply_terminal_theme,
        )
        QVBoxLayout(self.host).addWidget(self.widget)
        self.widget.select_instrument(STOCK.instrument_id)
        self.host.resize(1366, 768)
        self.host.show()
        deadline = time.monotonic() + 3
        while self.widget._requests and time.monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(5)
        self.assertFalse(self.widget._requests)

    def tearDown(self):
        QThreadPool.globalInstance().waitForDone(3000)
        self.app.processEvents()
        shiboken6.delete(self.host)
        self.app.processEvents()

    def colour(self, widget):
        widget.ensurePolished()
        return widget.palette().color(QPalette.ColorRole.WindowText).name()

    def test_live_theme_and_convention_update_labels_and_table_without_new_market_data(self):
        index = replace(quote(FIXED_INDICES[0]), change=Decimal('-1'))
        self.widget.render(replace(self.facade.state, market_watch=(quote(), index)))
        for name in ('dark', 'light'):
            self.host.setProperty('appearanceTheme', name)
            for convention in ('red_up', 'green_up'):
                with self.subTest(theme=name, convention=convention):
                    self.host.setProperty('appearanceConvention', convention)
                    theme.apply_theme(self.host)
                    rise, fall = theme.up_down_colors(convention, theme=name, context='market')
                    self.assertEqual(self.colour(self.widget.title), rise)
                    self.assertEqual(self.colour(self.widget.index_title), fall)
                    self.assertEqual(self.widget.table.item(0, 2).foreground().color().name(), rise)
                    self.assertEqual(self.widget.index_table.item(0, 2).foreground().color().name(), fall)
                    self.assertEqual(self.colour(self.widget.freshness), theme.THEMES[name]['success'])

    def test_a_switch_reaches_every_coloured_cell_without_new_market_data(self):
        """After hours nothing is quoted, so nothing else would draw the cells again."""
        falling = replace(quote(FUTURE), change=Decimal('-1'))
        flat = replace(FUTURE, instrument_id='TAIFEX:MXFR1', code='MXFR1')
        self.widget._directory = (*self.widget._directory, FUTURE, flat)
        self.widget.render(replace(self.facade.state, market_watch=(quote(), falling, replace(quote(flat), change=Decimal(0)))))
        deadline = time.monotonic() + 3
        while self.widget._requests and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        book = self.widget.order_book
        cells = {
            'rise': [self.widget.table.item(0, 3), book.ladder.item(9, 0), book.ladder.item(9, 1)],
            'fall': [self.widget.future_table.item(0, 3), book.ladder.item(0, 1), book.ladder.item(0, 2)],
        }
        sides = {self.colour_of(book.tape.item(row, 1)): row for row in range(book.tape.rowCount())}
        rise, fall = self.widget.colours(self.widget)
        cells['rise'].append(book.tape.item(sides[rise], 1))
        cells['fall'].append(book.tape.item(sides[fall], 1))
        tint = QColor(rise)
        tint.setAlpha(40)
        book.ladder.item(0, 0).setBackground(tint)
        for name, convention in (('dark', 'red_up'), ('dark', 'green_up'), ('light', 'green_up'), ('light', 'red_up'), ('dark', 'green_up')):
            with self.subTest(theme=name, convention=convention):
                self.host.setProperty('appearanceTheme', name)
                self.host.setProperty('appearanceConvention', convention)
                theme.apply_theme(self.host)
                rise, fall = theme.up_down_colors(convention, theme=name, context='market')
                self.assertEqual({self.colour_of(item) for item in cells['rise']}, {rise})
                self.assertEqual({self.colour_of(item) for item in cells['fall']}, {fall})
                self.assertEqual(self.colour_of(self.widget.future_table.item(1, 3)), theme.THEMES[name]['text'], 'an unchanged price')
                shown = book.ladder.item(0, 0).background().color()
                self.assertEqual((shown.name(), shown.alpha()), (rise, 40), 'a tint stays a tint')

    @staticmethod
    def colour_of(item):
        return item.foreground().color().name()

    def test_a_selected_row_is_readable(self):
        for name in ('dark', 'light'):
            self.host.setProperty('appearanceTheme', name)
            theme.apply_theme(self.host)
            self.widget.table.ensurePolished()
            shown = self.widget.table.palette().color(QPalette.ColorRole.HighlightedText)
            self.assertGreaterEqual(contrast_ratio(shown, QColor(theme.THEMES[name]['market_selection'])), 4.5, name)

    def test_figures_are_shown_in_full_in_the_narrowest_column(self):
        """1920x1080 at 150 % is a window of 1280x720."""
        theme.apply_theme(self.host)
        index = replace(quote(FIXED_INDICES[0]), price=Decimal('28123.45'), change=Decimal('-1234.56'), change_percent=Decimal('-4.21'), total_volume=None)
        future = replace(quote(FUTURE), price=Decimal('28123'), change=Decimal('-1234'), change_percent=Decimal('-10.00'), total_volume=123456)
        stock = replace(quote(), price=Decimal('1085'), change=Decimal('-120'), change_percent=Decimal('-10.00'), total_volume=123456)
        self.widget._directory = (*self.widget._directory, FUTURE)
        self.widget.render(replace(self.facade.state, market_watch=(stock, index, future)))
        for number, table in enumerate((self.widget.table, self.widget.index_table, self.widget.future_table)):
            self.widget.tabs.setCurrentIndex(number)
            figures = [column for column in range(6) if column != 1]
            needed = sum(max(table.sizeHintForColumn(column), table.horizontalHeader().sectionSizeHint(column)) for column in figures)
            for name_width, complete in ((36, True), (300, True), (36, True), (-60, False)):  # the font of this run decides the pixels
                with self.subTest(table=table.objectName(), name_width=name_width):
                    table.setFixedWidth(needed + name_width + table.width() - table.viewport().width())
                    self.app.processEvents()
                    self.assertEqual(sum(table.columnWidth(column) for column in range(6)), table.viewport().width(), 'nothing is out of sight')
                    self.assertGreaterEqual(table.columnWidth(1), 36)
                    for column in figures:
                        self.assertEqual(table.columnWidth(column) >= table.sizeHintForColumn(column), complete, column)

    def test_freshness_and_unknown_financial_values_use_muted_style(self):
        for name in ('dark', 'light'):
            self.host.setProperty('appearanceTheme', name)
            for freshness in ('DELAYED', 'STOPPED', 'CLOSED', 'UNKNOWN'):
                with self.subTest(theme=name, freshness=freshness):
                    view = replace(quote(freshness=freshness), price=None, change=None, change_percent=None)
                    self.widget.render(replace(self.facade.state, market_watch=(view,)))
                    theme.apply_theme(self.host)
                    expected = theme.THEMES[name]['warning' if freshness == 'DELAYED' else 'disabled_text']
                    self.assertEqual(self.colour(self.widget.freshness), expected)
                    self.assertEqual(self.widget.table.item(0, 2).foreground().color().name(), '#808080')
                    self.assertEqual(self.widget.title.property('terminalDirection'), 'FLAT')
                    self.assertEqual(self.colour(self.widget.title), self.widget.palette().text().color().name())

    def test_every_quote_tab_fits_the_left_column_of_the_smallest_window(self):
        theme.apply_theme(self.host)
        self.app.processEvents()
        bar = self.widget.tabs.tabBar()
        self.assertEqual(bar.count(), 5)
        for list_id in ('SURGE', 'BREAKOUT', 'DOWNLOADED'):
            self.widget.screener.list_id = list_id
            self.widget.screener.on_list_changed()
            title = self.widget.screener.tab_title()
            for column in (354, 328, 220):  # at 1366 and at 1280 pixels, and the least a user can give it
                with self.subTest(list_id=list_id, column=column):
                    self.widget.tabs.setFixedWidth(column)
                    self.app.processEvents()
                    arrows = [item for item in bar.findChildren(QToolButton) if item.isVisible()]
                    if column == 220:  # the font decides whether the shortened names fit
                        self.assertTrue(arrows or bar.tabRect(4).right() <= column, 'a tab that is not on screen can be reached')
                    else:
                        self.assertLessEqual(bar.tabRect(4).right(), column)
                        self.assertFalse(arrows, 'every tab is on screen')
            self.assertEqual(bar.tabToolTip(3), title)
        self.assertEqual([bar.tabToolTip(index) for index in range(5)], [bar.tabText(index) for index in range(5)])
        self.widget.screener.list_id = 'SURGE'
        self.widget.screener.on_list_changed()
        self.assertLessEqual(sum(bar.tabSizeHint(index).width() for index in range(5)), 350, 'the default list is not shortened')

    def test_the_search_icon_is_drawn_in_the_text_colour_of_the_theme(self):
        icon = self.widget.search.icon
        for name in ('dark', 'light', 'dark'):
            self.host.setProperty('appearanceTheme', name)
            theme.apply_theme(self.host)
            self.app.processEvents()
            image, wanted = icon.grab().toImage(), QColor(theme.THEMES[name]['text'])
            pixels = [image.pixelColor(x, y) for x in range(image.width()) for y in range(image.height())]
            closest = min(sum(abs(a - b) for a, b in zip(pixel.getRgb()[:3], wanted.getRgb()[:3])) for pixel in pixels)
            self.assertLess(closest, 60, name)

    def test_period_style_is_scoped_and_existing_control_names_remain(self):
        for name, button in self.widget.period_buttons.items():
            self.assertTrue(button.property('terminalPeriod'))
            self.assertEqual(button.objectName(), 'watch_period_' + name)
            self.assertTrue(button.accessibleName())
            self.assertEqual(button.styleSheet(), '')
        stylesheet = self.widget.styleSheet()
        self.assertIn('QPushButton#terminal_status { text-align:left;', stylesheet)
        self.assertIn('QWidget#market_terminal QPushButton[terminalPeriod="true"]:checked', stylesheet)
        self.assertNotIn('@', stylesheet)
        self.assertEqual(self.widget.freshness.styleSheet(), '')
        self.assertEqual(self.widget.title.styleSheet(), '')
        self.assertEqual(self.widget.index_title.styleSheet(), '')


class ColourCompositionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_the_application_gives_every_market_panel_the_colours_of_its_theme(self):
        """Nothing is started: the window is replaced by the first thing that would need it. The application is a stand-in
        too, because the start writes its name, its icon and its services into the one all tests share."""

        class Assembled(Exception):
            pass

        alerts, terminal, board = Mock(), Mock(), Mock(side_effect=Assembled)
        with (
            patch('PySide6.QtWidgets.QApplication'),
            patch('desktop_app.components.icon.application_icon'),
            patch('quantlab.autostart.installed_autostart'),
            patch('quantlab.autostart.repair_autostart', return_value=''),
            patch.object(trading_runtime, 'RuntimeContextManager'),
            patch.object(trading_runtime, 'CompositeFacade'),
            patch('quantlab.research_core.adapters.market_layout.LayoutStore'),
            patch('desktop_app.features.trading.market_alerts_ui.AlertPanelController', alerts),
            patch('desktop_app.features.trading.market_terminal.MarketTerminalWidget', terminal),
            patch('desktop_app.features.trading.sector_board.SectorBoardWidget', board),
            self.assertRaises(Assembled),
        ):
            trading_runtime._run_window(Path('unused'))
        terminal.return_value._market_environment.return_value = Environment.BROKER_SIMULATION
        terminal.return_value._view.side_effect = lambda key: quote(replace(STOCK, instrument_id=key), 'DELAYED')
        self.assertEqual(board.call_args.kwargs['chart_labels']('TWSE:2330'), (ui_text('terminal.source_sim'), '延遲'))
        terminal.return_value._view.assert_called_once_with('TWSE:2330')
        self.assertEqual([call.args[1]._compact_header for call in (terminal.call_args, board.call_args)], [True, True])
        host = QWidget()
        self.addCleanup(host.deleteLater)
        terminal.return_value.property, terminal.return_value.parentWidget = host.property, host.parentWidget
        for name in theme.THEMES:
            for convention in theme.CONVENTIONS:
                host.setProperty('appearanceTheme', name)
                host.setProperty('appearanceConvention', convention)
                expected = theme.up_down_colors(convention, theme=name)
                with self.subTest(theme=name, convention=convention):
                    self.assertEqual(alerts.call_args.args[6](), expected)
                    self.assertEqual(terminal.call_args.kwargs['colours'](host), expected)
                    self.assertEqual(board.call_args.kwargs['colours'](host), expected)


if __name__ == '__main__':
    unittest.main()
