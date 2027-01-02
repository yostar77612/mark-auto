"""Synthetic offscreen display regressions, including the production research mount."""

from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QRectF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QListWidget, QMessageBox

from desktop_app.components.chart_geometry import _prepare_chart_geometry
from desktop_app.components.charts import CandlestickChart
from desktop_app.components.expiry_inputs import ExpiryPicker
from desktop_app.components.result_widgets import KpiCards, ResultTable, shown
from desktop_app.features.compare.compare_table import FIELDS, SavedResultsTable, SideBySideTable
from desktop_app.features.market.workspace import WorkspacePanel
from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.market_terminal import MarketTerminalWidget
from desktop_app.features.trading.market_terminal_layout import PANEL_IDS, terminal_preset
from desktop_app.features.trading.market_terminal_rows import price_number
from desktop_app.features.trading.market_terminal_widgets import QuoteItem, QuoteTable
from desktop_app.features.trading.screener_panel import ScreenerPanel
from desktop_app.research_session import ResearchSession, UnifiedResearch
from desktop_app.shell import theme
from desktop_app.strings import compare, quick_start
from desktop_app.strings.catalog import ui_text
from quantlab.research_core.adapters.market_layout import LayoutStore
from quantlab.taifex_expiries import load_expiries
from quantlab.trading.application.screener_contracts import ScreenerRowView
from quantlab.trading.domain.watch import FIXED_INDICES, WatchInstrument, WatchKind, watch_future
from tests.test_chart_data import bar
from tests.test_market_terminal_ui import FakeFacade, STOCK
from tests.test_t9_onboarding import sandbox_ui


class DisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_sharpe_and_units(self):
        for value, expected in (
            ('-0.35', '-0.35'),
            ('-0.8123', '-0.8123'),
            ('-0.0001', '-0.0001'),
            ('-0.00001', '0'),
            ('-1234.5', '-1,234.5'),
            ('-1.35', '-1.35'),
            ('0.35', '0.35'),
            ('0', '0'),
            ('1234567', '1,234,567'),
        ):
            with self.subTest(value=value):
                self.assertEqual(shown(value, 'sharpe'), expected)
        self.assertEqual(shown('-1234.5', 'net_pnl'), '-1,234.5 TWD')
        self.assertEqual(shown('-0.35', 'return'), '-35.00%')

    def test_sharpe_cards_walk_forward_and_compare(self):
        rows = [{'sharpe': s} for s in ('0.1', '-0.35', '-0.8123')]
        cards = KpiCards(('sharpe',))
        cards.set_values(rows[1])
        folds = ResultTable()
        folds.set_rows(rows)
        saved = SavedResultsTable(QListWidget())
        saved.set_saved(list(zip('abc', rows)))
        comparison = SideBySideTable(saved)
        comparison.set_rows(rows)
        self.assertEqual(cards.labels['sharpe'].text(), '-0.35')
        self.assertEqual(comparison.item(2, 2).text(), '-0.35')
        for table, column in ((folds, 0), (saved, FIELDS.index('sharpe'))):
            table.sortItems(column, Qt.SortOrder.AscendingOrder)
            self.assertEqual([table.item(i, column).text() for i in range(3)], ['-0.8123', '-0.35', '0.1'])

    def test_prices(self):
        etf = WatchInstrument('TWSE:0050', WatchKind.STOCK, 'TSE', '0050', 'ETF')
        for price in ('187.35', '50.05', '512.5', '49.99'):
            with self.subTest(price=price):
                self.assertEqual(price_number(Decimal(price), etf), format(Decimal(price), '.2f'))
        for price in ('49.95', '92.3', '123.5', '1080', '512.125'):
            self.assertEqual(price_number(Decimal(price), STOCK), price)
        self.assertEqual(price_number(Decimal('20123'), watch_future('TXFR1')), '20123')
        self.assertEqual(price_number(Decimal('20123'), FIXED_INDICES[0]), '20123.00')
        self.assertEqual(price_number(Decimal('12.345'), STOCK, Decimal('0.1')), '12.345')

    def test_screener_etf_price_above_50(self):
        panel = ScreenerPanel(None)
        row = ScreenerRowView('TWSE:0050', '0050', 'ETF', Decimal('187.3'), Decimal('1'))
        self.assertEqual(panel._row_cells('SURGE', row)[2][0], '187.30')

    def test_price_geometry(self):
        chart = CandlestickChart()
        rect = QRectF(0, 0, 500, 300)
        for lo, hi in (('12', '12.15'), ('12', '12'), ('20000', '20100')):
            with self.subTest(lo=lo, hi=hi):
                chart.set_series([bar(0, lo), bar(1, hi)])
                _, low, high, _, _, y, *_ = _prepare_chart_geometry(chart, chart.fontMetrics(), lambda *args: None, 0, 2, chart.bars, rect)
                self.assertFalse(chart.grab().isNull())
                if lo == hi:
                    self.assertGreater(high, low)
                elif lo == '12':
                    self.assertGreaterEqual(y(lo) - y(hi), rect.height() * 0.8)
                else:
                    self.assertEqual((low, high), (19994, 20106))

    def test_quote_sort(self):
        self._sorts = {}
        table = QuoteTable(4, 1)
        for i, value in enumerate((None, 20, None, 3)):
            table.setItem(i, 0, QuoteItem(str(value), value))
        table.selectRow(1)
        selected = table.currentItem()
        for expected in ([3, 20], [20, 3], [3, 20]):
            MarketTerminalWidget.sort_quotes(self, table, 0)
            self.assertEqual([table.item(i, 0).sort_value for i in range(4)], expected + [None, None])
            self.assertIs(table.currentItem(), selected)

    def test_chinese_copy(self):
        for _, _, key, text in compare.ENTRIES + quick_start.ENTRIES:
            with self.subTest(key=key):
                self.assertNotRegex(text, '[A-Za-z]{2,}')
        self.assertIn('不補值', ui_text('compare.overlay.normalisation'))
        for key in ('confirm', 'disclaimer'):
            self.assertIn('合成資料，並非真實行情', ui_text('quick_start.' + key))
            self.assertIn('不保證績效', ui_text('quick_start.' + key))

    def test_expiry_coverage(self):
        data = load_expiries()
        for entries in (data['expiries'], data['expiries'][1:-1]):
            with patch('desktop_app.components.expiry_inputs.load_expiries', return_value=dict(data, expiries=entries)):
                picker = ExpiryPicker()
                self.assertIn(entries[0]['contract_month'] + '–' + entries[-1]['contract_month'], picker.summary.text())

    @contextmanager
    def embedded(self, root):
        facade = FakeFacade()
        terminal = MarketTerminalWidget(
            facade,
            CandlestickChart(compact_header=True),
            facade.snapshot(),
            layout_store=LayoutStore(panel_ids=PANEL_IDS, default_layout=terminal_preset()),
            index_chart=CandlestickChart(show_volume=False),
            panel_factory=WorkspacePanel,
            colours=theme.rise_fall_colors,
            style_terminal=theme._apply_terminal_theme,
        )
        outer = TradingWindow(facade, facade.snapshot(), market_watch=terminal)
        outer.poll.stop()
        outer.setProperty('allow_close_for_tests', True)
        theme._apply_trading_page_theme(outer)
        session = ResearchSession(outer, bootstrap=Path(root), restore_login=False)
        outer.unified_research = UnifiedResearch(outer, session=session)
        try:
            outer.unified_research.show('settings')
            self.assertIs(session.window.window(), outer)
            yield outer, session.window, terminal
        finally:
            session.state.jobs.close()
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                self.assertTrue(outer.close())
            self.app.processEvents()
            outer.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_embedded_privacy(self):
        from quantlab.reporting import demo_config, export_report, synthetic_dataset
        from quantlab.backtest import run_backtest
        from quantlab.strategies import builtin_strategies

        with sandbox_ui(), tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'workspace'
            result = run_backtest(synthetic_dataset(30), builtin_strategies()[0], demo_config())

            def exported():
                target = Path(folder) / 'export'
                export_report(result, target)
                return {p.relative_to(target): p.read_bytes() for p in target.rglob('*') if p.is_file()}

            with self.embedded(root) as (_, host, terminal):
                before = exported()
                self.assertTrue(before)
                host.backtest_page.kpis.set_values({'net_pnl': 123456})
                money = host.backtest_page.kpis.labels['net_pnl']
                table = host.compare_page.findChild(SavedResultsTable)
                table.set_saved([('a', {'net_pnl': 123456})])
                cell = table.item(0, FIELDS.index('net_pnl'))
                host.paper_card.set_values({'cash': 123456, 'account_id': 'ACCOUNT-12345678'})
                card = host.paper_card.label
                raw = money.text(), cell.text(), card.text()
                self.assertEqual(raw[:2], ('123,456 TWD',) * 2)
                self.assertIn('ACCOUNT-12345678', card.text())
                host.market.chart.set_series([bar(0, '123.45')])
                popup = host.market.popout.open(visible=False).chart
                popup.crosshair_index = 0
                popup.grab()
                self.assertIn('123.45', popup.toolTip())
                host.privacy.toggle.click()
                with self.subTest('immediate'):
                    self.assertEqual((money.text(), cell.text(), cell.toolTip()), ('••••',) * 3)
                    self.assertNotIn('123,456', card.text())
                    self.assertNotIn('123456', card.text())
                    self.assertIn('••••5678', card.text())
                    self.assertEqual(terminal.chart.price_text(123), '123')
                with self.subTest('popup'):
                    popup.grab()
                    self.assertIn('••••', popup.toolTip())
                    self.assertNotIn('123.45', popup.toolTip())
                QTest.qWait(5000)
                with self.subTest('refresh'):
                    self.assertTrue(host.privacy.toggle.isChecked())
                    self.assertIn('只遮蔽研究頁面', host.privacy.notice.text())
                self.assertEqual(exported(), before)
                host.privacy.toggle.click()
                self.assertEqual((money.text(), cell.text(), card.text()), raw)
                self.assertEqual(popup.price_text('123.45'), '123.45')
                host.privacy.toggle.setChecked(True)
            with self.embedded(root) as (_, host, terminal):
                host.backtest_page.kpis.set_values({'net_pnl': 123456})
                self.assertTrue(host.privacy.toggle.isChecked())
                self.assertEqual(host.backtest_page.kpis.labels['net_pnl'].text(), '••••')

    def test_embedded_appearance(self):
        with sandbox_ui(), tempfile.TemporaryDirectory() as root:
            with self.embedded(root) as (outer, host, terminal):
                table = host.compare_page.findChild(SavedResultsTable)
                table.set_saved([('a', {'net_pnl': 10})])
                for name, convention in (('light', 'red_up'), ('dark', 'red_up'), ('dark', 'green_up'), ('light', 'green_up')):
                    for key, value in (('theme', name), ('convention', convention)):
                        combo = host.findChild(QComboBox, 'appearance_' + key)
                        combo.setCurrentIndex(combo.findData(value))
                    with self.subTest(name=name, convention=convention):
                        for widget in (outer, host, host.market.chart, terminal.chart):
                            self.assertEqual(theme.appearance(widget), (name, convention))
                        self.assertIn(theme.build_app_stylesheet(name, convention), outer.styleSheet())
                        self.assertEqual(host.styleSheet(), theme.build_app_stylesheet(name, convention))
                        self.assertEqual(host.market.chart.grab().toImage().pixelColor(0, 0).name(), theme.CHART_COLORS[name]['background'])
                        for chart in (host.market.chart, terminal.chart):
                            self.assertEqual(chart.UP.name(), theme.up_down_colors(convention, theme=name)[0])
                        cell = table.item(0, FIELDS.index('net_pnl'))
                        self.assertEqual(cell.foreground().color().name(), theme.up_down_colors(convention, theme=name, context='market')[0])
            with self.embedded(root) as (outer, host, terminal):
                for widget in (outer, host.market.chart, terminal.chart):
                    self.assertEqual(theme.appearance(widget), ('light', 'green_up'))
