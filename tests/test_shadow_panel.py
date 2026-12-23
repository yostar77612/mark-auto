"""Offscreen Qt tests of 執行對照 in the research tab."""

import csv
from datetime import date, timedelta
from decimal import Decimal
import io
import os
from pathlib import Path
import re
import tempfile
from time import monotonic
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication
import shiboken6

from desktop_app.features.trading import shadow_panel
from desktop_app.features.trading.research_strategy_panel import ResearchStrategyPanel
from desktop_app.features.trading.shadow_panel import ShadowPanel, reason_text
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.shadow_contracts import ShadowComparison, ShadowMinuteDifference, ShadowView

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 3, 10)


def comparison(number=0, result='MATCH', **values) -> ShadowComparison:
    day = DAY - timedelta(days=number)
    fields = dict(
        side=1,
        reason='time_exit',
        model_entry_minute=46,
        model_entry_price=D('20093'),
        model_exit_minute=141,
        model_exit_price=D('20089'),
        model_net_pnl=D('-280'),
        shadow_entry_minute=46,
        shadow_entry_price=D('20092'),
        shadow_exit_minute=141,
        shadow_exit_price=D('20090'),
        shadow_net_pnl=D('-280'),
        entry_delay_seconds=D('1.200'),
        exit_delay_seconds=D('0.400'),
        leg='ds18_morn_L',
        exit_date=day,
        quantity=1,
        price_gap_points=D('0'),
        price_gap_twd=D('0'),
    )
    fields.update(values)
    return ShadowComparison(day, result, **fields)


def view(strategy_id='ES10', rows=(), **values) -> ShadowView:
    fields = dict(state='RECORDING', observed_days=3, unobserved_days=1, trade_count=2, match_rate=D('0.5'), mean_price_gap=D('1.5'))
    fields.update(model_net_pnl=D('1200'), shadow_net_pnl=D('900'), version='E-0057.abcd1234', comparisons=tuple(rows))
    fields.update(values)
    return ShadowView(strategy_id, **fields)


class Facade:
    def __init__(self):
        self.queries, self.answer, self.error = [], view(), None

    def shadow_record(self, query):
        self.queries.append(query)
        if self.error:
            raise self.error
        return self.answer


class Host:
    def __init__(self, facade):
        self.facade = facade
        self.colours = lambda widget: ('#c62828', '#16803c')


class ShadowPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.facade = Facade()
        self.panel = ShadowPanel(Host(self.facade))

    def tearDown(self):
        if shiboken6.isValid(self.panel):
            shiboken6.delete(self.panel)
        self.app.processEvents()

    def wait(self, condition):
        deadline = monotonic() + 5
        while not condition() and monotonic() < deadline:
            self.app.processEvents()
        self.assertTrue(condition())

    def test_the_summary_the_thresholds_and_the_missing_futures_account(self):
        self.panel.render_view(view(rows=[comparison()]))
        self.assertIn('記錄中', self.panel.state_line.text())
        summary = self.panel.summary.text()
        for part in ('完整觀測日 3 天', '未觀測 1 天', '已結束交易 2 筆', '50%', '+1.5 點', '+1,200 元', '+900 元', '-300 元'):
            self.assertIn(part, summary)
        self.assertIn('樣本不足（完整觀測日 3/20）', self.panel.threshold.text())
        self.assertIn('樣本不足（已結束交易 2/60）', self.panel.threshold.text())
        self.assertEqual(self.panel.simulated.text(), '模擬單：尚無期貨帳戶')
        self.assertNotIn('0', self.panel.simulated.text())
        self.assertIn('不含買賣價差，不是實際成交價', self.panel.note.text())
        self.panel.render_view(view(observed_days=20, trade_count=60))
        self.assertNotIn('樣本不足', self.panel.threshold.text())
        self.assertIn('不會自動開啟任何下單', self.panel.threshold.text())

    def test_nothing_counted_yet_shows_dashes_and_not_zeros(self):
        self.panel.render_view(
            view(observed_days=0, unobserved_days=0, trade_count=0, match_rate=None, mean_price_gap=None, model_net_pnl=None, shadow_net_pnl=None)
        )
        self.assertIn('一致率（動作相同，含價格差）— · 平均每邊價差 —', self.panel.summary.text())
        self.assertIn('模型淨損益 — 元 · 影子淨損益 — 元', self.panel.summary.text())
        self.assertEqual(self.panel.minutes_title.text(), ui_text('shadow.empty'))
        self.assertFalse(self.panel.export.isEnabled())

    def test_a_row_shows_both_sides_and_each_result_has_words(self):
        rows = [comparison(number, result) for number, result in enumerate(('MATCH', 'PRICE', 'TIME', 'MISSED', 'EXTRA', 'UNOBSERVED'))]
        waiting = comparison(0, 'PENDING', leg='ds18_aft_S', side=-1, model_entry_price=None, model_exit_price=None, price_gap_points=None, price_gap_twd=None)
        self.panel.render_view(view(rows=rows, today=(waiting,)))
        table = self.panel.table
        self.assertEqual(table.rowCount(), 7)
        self.assertEqual([table.item(row, 1).text() for row in range(7)], ['待收盤對照', '一致', '價格差', '時間差', '漏訊號', '多訊號', '未觀測'])
        self.assertEqual(table.item(1, 3).text(), '09:31 20,093／11:06 20,089')
        self.assertEqual(table.item(1, 4).text(), '09:31 20,092／11:06 20,090')
        self.assertEqual(table.item(1, 6).text(), '1.2／0.4')
        self.assertEqual(table.item(1, 8).text(), ui_text('research_strat.ds18_reason_time_exit'))
        self.assertEqual(table.item(0, 3).text(), '—／—')

    def test_a_refresh_keeps_the_selection_the_scroll_and_the_focus(self):
        rows = [comparison(number) for number in range(20)]
        self.facade.answer = view(rows=rows)  # the answer to the read that choosing a row makes
        self.panel.resize(500, 700)
        self.panel.show()
        self.panel.render_view(view(rows=rows))
        table = self.panel.table
        table.setFocus()
        table.selectRow(12)
        self.wait(lambda: len(self.facade.queries) == 1 and not self.panel._inflight)
        self.app.processEvents()
        table.verticalScrollBar().setValue(table.verticalScrollBar().maximum() // 2)
        table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
        down, across = table.verticalScrollBar().value(), table.horizontalScrollBar().value()
        self.assertGreater(down, 0)
        self.assertGreater(across, 0)
        for gap in (D('2'), D('-1')):
            self.panel.render_view(view(rows=[comparison(number, price_gap_points=gap, price_gap_twd=gap * 50) for number in range(20)]))
            self.app.processEvents()
            self.assertEqual((table.verticalScrollBar().value(), table.horizontalScrollBar().value()), (down, across))
            self.assertEqual({index.row() for index in table.selectionModel().selectedRows()}, {12})
            self.assertIs(self.app.focusWidget(), table)
        # A new trade above it: the same trade stays selected, one row down.
        self.panel.render_view(view(rows=[comparison(-1), *rows]))
        self.assertEqual({index.row() for index in table.selectionModel().selectedRows()}, {13})
        self.assertEqual(len(self.facade.queries), 1)  # rewriting rows asks for nothing

    def test_choosing_a_row_shows_the_minutes_that_differ(self):
        rows = [comparison(0, 'MISSED', shadow_entry_minute=None, shadow_entry_price=None)]
        self.facade.answer = view(rows=rows)
        self.panel.refresh()
        self.wait(lambda: self.panel.table.rowCount() == 1)
        differences = (
            ShadowMinuteDifference(46, (), (D('1'), D('2'), D('1'), D('2'))),
            ShadowMinuteDifference(47, (D('1'), D('2'), D('1'), D('2')), (D('1'), D('3'), D('1'), D('2'))),
            ShadowMinuteDifference(48, (D('1'), D('2'), D('1'), D('2')), (D('1'), D('2'), D('1'), D('2')), True),
        )
        self.facade.answer = view(rows=rows, differences=differences, differences_date=DAY)
        self.panel.table.selectRow(0)
        self.wait(lambda: self.panel.minutes.rowCount() == 3)
        self.assertEqual(self.facade.queries[-1].trade_date, DAY)
        self.assertEqual([self.panel.minutes.item(row, 0).text() for row in range(3)], ['09:31', '09:32', '09:33'])
        self.assertEqual([self.panel.minutes.item(row, 3).text() for row in range(3)], ['即時沒有', '價格不同', '即時不完整'])
        self.assertIn('2026-03-10', self.panel.minutes_title.text())

    def test_the_export_writes_every_comparison_as_csv(self):
        rows = [comparison(number) for number in range(25)]
        self.facade.answer = view(rows=rows, today=(comparison(-1, 'PENDING'),))
        self.panel.render_view(view(rows=rows[:20]))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'out.csv'
            self.panel.choose_path = lambda default: str(path)
            self.panel.export.click()
            self.wait(lambda: self.panel.export_status.text() != '')
            self.assertEqual(self.panel.export_status.text(), '已匯出 26 筆')
            self.assertTrue(self.facade.queries[-1].all_rows)
            data = path.read_bytes()
            self.assertTrue(data.startswith(b'\xef\xbb\xbf'))
            table = list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))
            self.assertEqual(len(table), 27)
            self.assertEqual(table[0][-1], '規則版本')
            row = dict(zip(table[0], table[2]))
            self.assertEqual(
                (row['日期'], row['模型進場時間'], row['模型進場價'], row['進場看到價'], row['口數']), ('2026-03-10', '09:31', '20093', '20092', '1')
            )
            self.panel.export_status.setText('')
            self.panel.choose_path = lambda default: str(Path(folder) / 'missing' / 'out.csv')
            self.panel.export.click()
            self.wait(lambda: self.panel.export_status.text() != '')
            self.assertEqual(self.panel.export_status.text(), '匯出失敗')

    def test_a_stopped_record_and_a_failed_read_are_said(self):
        self.panel.render_view(view(state='STOPPED', code='shadow_store_damaged'))
        self.assertIn('已停止（行情、對帳與出場照常）', self.panel.state_line.text())
        self.assertIn('原檔保留、不會覆蓋', self.panel.state_line.text())
        self.facade.error = RuntimeError('x')
        self.panel.refresh()
        self.wait(lambda: self.panel.state_line.text() == '影子紀錄讀取失敗')

    def test_an_answer_for_the_strategy_left_behind_is_dropped(self):
        self.panel.refresh()
        self.panel.set_strategy('DS18')
        self.wait(lambda: not self.panel._inflight)
        self.assertEqual(self.panel.summary.text(), '')

    def test_every_code_the_record_can_report_has_words(self):
        source = ''.join(
            (ROOT / name).read_text(encoding='utf-8')
            for name in (
                'quantlab/trading/application/shadow_record.py',
                'quantlab/trading/adapters/storage/shadow_store.py',
                'quantlab/trading/domain/shadow_events.py',
            )
        )
        codes = set(re.findall(r"'((?:shadow|market_data|journal|kline_store|research_model)_[a-z_]+)'", source))
        codes -= {'shadow_entry', 'shadow_exit'}  # names of the two sides of a comparison
        self.assertGreater(len(codes), 8)
        for code in {*codes, 'subscription_limit_reached', 'market_data_subscription_failed', 'kline_store_unavailable', 'kline_store_checking'}:
            self.assertNotEqual(reason_text(code), code, code)

    def test_the_research_tab_carries_it_and_follows_the_strategy_buttons(self):
        panel = ResearchStrategyPanel(Host(self.facade))
        try:
            self.assertIsInstance(panel.shadow, ShadowPanel)
            panel.set_strategy('ES18')
            self.assertEqual(panel.shadow.strategy_id, 'ES18')
        finally:
            shiboken6.delete(panel)

    def test_display_only(self):
        source = Path(shadow_panel.__file__).read_text(encoding='utf-8')
        self.assertEqual(set(re.findall(r'facade\.(\w+)', source)), {'shadow_record'})


if __name__ == '__main__':
    unittest.main()
