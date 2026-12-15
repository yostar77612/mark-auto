"""Offscreen Qt tests for the M7 ResearchStrategyPanel and its tab in MarketTerminalWidget."""

from datetime import date
from decimal import Decimal
import os
from pathlib import Path
import re
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtWidgets import QApplication, QScrollArea
import shiboken6

from desktop_app.components.charts import CandlestickChart
from desktop_app.features.market.workspace import WorkspacePanel
from desktop_app.features.trading.market_terminal import MarketTerminalWidget
from desktop_app.features.trading.market_terminal_layout import PANEL_IDS, terminal_preset
from desktop_app.features.trading.research_strategy_panel import ResearchStrategyPanel, _points_text
from desktop_app.strings.catalog import ui_text
from desktop_app.strings.research_strategies import ENTRIES as RESEARCH_STRAT_ENTRIES
from quantlab.research_core.adapters.market_layout import LayoutStore
from quantlab.trading.application.research_strategy_contracts import (
    Ds18ForwardView,
    Ds18TradeView,
    ResearchStrategyRow,
    ResearchStrategyView,
    ResearchTradeView,
)
from tests.test_market_terminal_ui import FakeFacade

D = Decimal


def _sample_trades() -> tuple[ResearchTradeView, ...]:
    return (
        ResearchTradeView('leg1', 1, date(2026, 3, 2), D('20000'), date(2026, 3, 4), D('20125'), D('125'), 'rule_exit'),
        ResearchTradeView('leg2', 1, date(2026, 3, 10), D('20100'), date(2026, 3, 12), D('20040'), D('-60'), 'max_hold'),
        ResearchTradeView('leg3', -1, date(2026, 3, 20), D('20500'), date(2026, 3, 21), D('20620'), D('-120'), 'stop'),
        ResearchTradeView('leg4', 1, date(2026, 4, 2), D('19800'), date(2026, 4, 7), D('19247'), D('-553'), 'stop_gap'),
        ResearchTradeView('leg5', -1, date(2026, 4, 15), D('20400'), date(2026, 4, 15), D('20250'), D('150'), 'settlement_forced_close'),
        ResearchTradeView('leg1', 1, date(2026, 5, 4), D('20100'), date(2026, 5, 6), D('20180'), D('80'), 'skipped_session_exit'),
    )


def _ready_view(
    es10_row: ResearchStrategyRow,
    es18_row: ResearchStrategyRow,
    *,
    next_settlement=date(2026, 6, 17),
    session_in_progress: bool = False,
    stale: bool = False,
) -> ResearchStrategyView:
    return ResearchStrategyView(
        instrument_id='TAIFEX:TMFR1',
        state='READY',
        data_date=date(2026, 6, 12),
        last_close=D('21500'),
        capital=D('1000000'),
        first_date=date(2025, 6, 12),
        sessions=240,
        next_settlement=next_settlement,
        rows=(es10_row, es18_row),
        session_in_progress=session_in_progress,
        stale=stale,
    )


class _DummyHost:
    def __init__(self, facade=None):
        self.facade = facade
        self.colours = lambda widget: ('#c62828', '#16803c')


class ResearchStrategyPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = _DummyHost()
        self.panel = ResearchStrategyPanel(self.host)

    def tearDown(self):
        if shiboken6.isValid(self.panel):
            shiboken6.delete(self.panel)
        self.app.processEvents()

    def test_object_names_accessible_names_defaults_and_fixed_note(self):
        self.assertEqual(self.panel.tab_label, '研究策略')
        self.assertNotIn('▼', self.panel.tab_label)
        self.assertEqual(self.panel.objectName(), 'terminal_research_strategy_panel')
        self.assertTrue(self.panel.accessibleName())
        for widget, expected_name in (
            (self.panel.strategy_buttons['ES10'], 'research_strategy_es10'),
            (self.panel.strategy_buttons['ES18'], 'research_strategy_es18'),
            (self.panel.scroll, 'research_scroll'),
            (self.panel._content, 'research_scroll_content'),
            (self.panel.info, 'research_info'),
            (self.panel.action, 'research_action'),
            (self.panel.position, 'research_position'),
            (self.panel.summary, 'research_summary'),
            (self.panel.table, 'research_strategy_trades'),
            (self.panel.note, 'research_note'),
        ):
            self.assertEqual(widget.objectName(), expected_name)
            self.assertTrue(widget.accessibleName(), expected_name)
        self.assertTrue(self.panel.strategy_buttons['ES10'].isChecked())
        self.assertFalse(self.panel.strategy_buttons['ES18'].isChecked())
        self.assertTrue(self.panel.action.font().bold())
        note = self.panel.note.text()
        self.assertIn('ES10', note)
        self.assertIn('ES18', note)
        self.assertIn('+2.48%', note)
        self.assertIn('研究模型，只顯示建議動作，不會自動下單；請自行判斷。', note)

    def test_strategy_switch_all_four_actions_position_summary_and_trades_table(self):
        es10_enter = ResearchStrategyRow(
            'ES10',
            action='ENTER',
            side=1,
            leg='leg1',
            stop_points=D('245.5'),
            risk_per_contract=D('3520'),
            contracts=8,
            trades=_sample_trades(),
            trade_count=20,
            win_count=13,
            net_points=D('23634'),
        )
        es18_hold = ResearchStrategyRow(
            'ES18',
            action='HOLD',
            side=-1,
            leg='leg5',
            position_side=-1,
            position_leg='leg5',
            position_entry_date=date(2026, 6, 11),
            position_entry_price=D('21600'),
            position_stop=D('21980'),
            position_sessions=1,
            position_max_sessions=2,
            trades=_sample_trades(),
            trade_count=22,
            win_count=14,
            net_points=D('0'),
        )
        view = _ready_view(es10_enter, es18_hold)
        self.panel.render_view(view)

        self.assertEqual(
            self.panel.info.text(),
            '微台近月 TMFR1 日盤 · 資料到 2026-06-12（240 個交易日） · 下次結算 2026-06-17（當天 13:25 前平倉）',
        )
        self.assertEqual(
            self.panel.action.text(),
            '下一個開盤：做多 8 口（每 100 萬資金，每筆風險 3%） · 停損距離約 246 點 · 每口風險約 3,520 元 · 依據：均線＋收盤位置',
        )
        self.assertEqual(self.panel.position.text(), '模型部位：空手')
        self.assertEqual(self.panel.summary.text(), '近一年模型交易 20 筆，獲利 13 筆，合計每口 +23,634 點（含滑價、未含手續費稅）')

        # Table headers and newest-on-top ordering + colours + ASCII minus.
        headers = [self.panel.table.horizontalHeaderItem(i).text() for i in range(self.panel.table.columnCount())]
        self.assertEqual(headers, ['進場日', '出場日', '方向', '依據', '點數', '出場原因'])
        self.assertEqual(self.panel.table.rowCount(), 6)
        # Row 0 is the newest trade (2026-05-04, +80, skipped_session_exit).
        self.assertEqual([self.panel.table.item(0, c).text() for c in range(6)], ['2026-05-04', '2026-05-06', '做多', '均線＋收盤位置', '+80', '資料缺漏平倉'])
        self.assertEqual(self.panel.table.item(0, 4).foreground().color().name(), '#c62828')
        # Row 1 is leg5 short +150 settlement_forced_close.
        self.assertEqual([self.panel.table.item(1, c).text() for c in range(6)], ['2026-04-15', '2026-04-15', '做空', '爆量長黑長紅', '+150', '結算日平倉'])
        # Row 2 is leg4 -553 stop_gap (green/down color, ASCII minus, no U+2212).
        self.assertEqual([self.panel.table.item(2, c).text() for c in range(6)], ['2026-04-02', '2026-04-07', '做多', 'RSI(2) 超買超賣', '-553', '跳空停損'])
        self.assertNotIn('\u2212', self.panel.table.item(2, 4).text())
        self.assertEqual(self.panel.table.item(2, 4).foreground().color().name(), '#16803c')
        self.assertEqual(self.panel.table.item(3, 5).text(), '停損')
        self.assertEqual(self.panel.table.item(4, 5).text(), '持有到期')
        self.assertEqual(self.panel.table.item(5, 5).text(), '收盤突破前高／跌破前低或 RSI 回中')

        # Switch to ES18 -> HOLD + open short position + zero summary shows '0'.
        self.panel.strategy_buttons['ES18'].click()
        self.assertTrue(self.panel.strategy_buttons['ES18'].isChecked())
        self.assertFalse(self.panel.strategy_buttons['ES10'].isChecked())
        self.assertEqual(self.panel.action.text(), '下一個開盤：續抱空單（第 1／2 天） · 停損 21980')
        self.assertEqual(self.panel.position.text(), '模型部位：空單，2026-06-11 進場 21600，停損 21980')
        self.assertEqual(self.panel.summary.text(), '近一年模型交易 22 筆，獲利 14 筆，合計每口 0 點（含滑價、未含手續費稅）')

        # Test session_in_progress=True uses '今日開盤（已開盤）：' prefix for HOLD and ENTER; stale appends warning.
        self.panel.render_view(_ready_view(es10_enter, es18_hold, session_in_progress=True))
        self.assertEqual(self.panel.action.text(), '今日開盤（已開盤）：續抱空單（第 1／2 天） · 停損 21980')
        self.panel.strategy_buttons['ES10'].click()
        self.assertEqual(
            self.panel.action.text(),
            '今日開盤（已開盤）：做多 8 口（每 100 萬資金，每筆風險 3%） · 停損距離約 246 點 · 每口風險約 3,520 元 · 依據：均線＋收盤位置',
        )
        self.assertNotIn('資料可能不是最新', self.panel.info.text())

        # Test EXIT and NONE actions too, missing next_settlement, and stale warning.
        es10_exit = ResearchStrategyRow('ES10', action='EXIT', side=1, leg='leg1', action_reason='rule_exit')
        es18_none = ResearchStrategyRow('ES18', action='NONE')
        self.panel.strategy_buttons['ES18'].click()
        self.panel.render_view(_ready_view(es10_exit, es18_none, next_settlement=None, stale=True))
        self.assertEqual(self.panel.action.text(), '下一個開盤：不動作')
        self.assertNotIn('下次結算', self.panel.info.text())
        self.assertIn(' · 資料可能不是最新，請確認 K 線已更新', self.panel.info.text())
        self.panel.strategy_buttons['ES10'].click()
        self.assertEqual(self.panel.action.text(), '下一個開盤：平倉多單（收盤突破前高／跌破前低或 RSI 回中）')

        # Test ENTER with 0 contracts (risk exceeds 3% of 1M capital) vs >=1 contracts, plus integer point rounding.
        es10_enter_zero = ResearchStrategyRow(
            'ES10',
            action='ENTER',
            side=1,
            leg='leg1',
            stop_points=D('4191.9'),
            risk_per_contract=D('42007'),
            contracts=0,
            capital_per_contract=D('1410000'),
        )
        es18_enter_one = ResearchStrategyRow(
            'ES18',
            action='ENTER',
            side=-1,
            leg='leg5',
            stop_points=D('200.5'),
            risk_per_contract=D('3520'),
            contracts=8,
            capital_per_contract=D('120000'),
        )
        self.panel.render_view(_ready_view(es10_enter_zero, es18_enter_one))
        self.assertEqual(
            self.panel.action.text(),
            '下一個開盤：做多訊號，但每 100 萬資金不足 1 口（每口風險約 42,007 元，超過資金 3%；約需 141 萬元資金才做 1 口） · 停損距離約 4,192 點 · 依據：均線＋收盤位置',
        )
        self.assertNotIn('0 口', self.panel.action.text())
        self.panel.strategy_buttons['ES18'].click()
        self.assertEqual(
            self.panel.action.text(),
            '下一個開盤：做空 8 口（每 100 萬資金，每筆風險 3%） · 停損距離約 201 點 · 每口風險約 3,520 元 · 依據：爆量長黑長紅',
        )

        # Verify _points_text helper edge cases, no '.00', no '明日開盤', and no banned glyphs anywhere.
        self.assertEqual(_points_text(D('4191.9')), '4,192')
        self.assertEqual(_points_text(D('23634'), signed=True), '+23,634')
        self.assertEqual(_points_text(D('-553'), signed=True), '-553')
        self.assertEqual(_points_text(D('0'), signed=True), '0')
        self.assertEqual(_points_text(None), ui_text('watch.unknown'))
        banned = ('\u25b8', '\u25be', '\u2212')
        all_texts = [
            self.panel.info.text(),
            self.panel.action.text(),
            self.panel.position.text(),
            self.panel.summary.text(),
            self.panel.note.text(),
            *[self.panel.table.item(r, c).text() for r in range(self.panel.table.rowCount()) for c in range(6)],
        ]
        for text in all_texts:
            self.assertNotIn('.00', text)
            self.assertNotIn('明日開盤', text)
            for ch in banned:
                self.assertNotIn(ch, text)

    def test_non_ready_states_clear_detail_and_ipc_error_preserves_previous_view(self):
        es10 = ResearchStrategyRow('ES10', action='NONE', trades=_sample_trades(), trade_count=6, win_count=3, net_points=D('10'))
        es18 = ResearchStrategyRow('ES18', action='NONE')
        self.panel.render_view(_ready_view(es10, es18))
        self.assertEqual(self.panel.table.rowCount(), 6)

        # Simulate IPC failure via inline _submit -> info shows load_failed, previous action/table preserved!
        self.host.facade = type('FailFacade', (), {'research_strategies': lambda _self, q: (_ for _ in ()).throw(RuntimeError('offline'))})()
        self.panel._submit = lambda op, cb: cb(None, RuntimeError('offline'))
        self.panel.refresh()
        self.assertEqual(self.panel.info.text(), ui_text('research_strat.load_failed'))
        self.assertEqual(self.panel.action.text(), '下一個開盤：不動作')
        self.assertEqual(self.panel.table.rowCount(), 6)

        # Non-READY states clear detail labels and table (ACCUMULATING with stale shows stale note too).
        for state_view, expected_fragment in (
            (ResearchStrategyView('TAIFEX:TMFR1', 'OFFLINE'), 'K 線資料庫未連線'),
            (ResearchStrategyView('TAIFEX:TMFR1', 'EMPTY', code='kline_store_unavailable'), '原因：kline_store_unavailable'),
            (ResearchStrategyView('TAIFEX:TMFR1', 'ACCUMULATING', sessions=42, progress_needed=81, stale=True), '42/81'),
        ):
            with self.subTest(state=state_view.state):
                self.panel.render_view(state_view)
                self.assertIn(expected_fragment, self.panel.info.text())
                if state_view.stale:
                    self.assertIn('資料可能不是最新，請確認 K 線已更新', self.panel.info.text())
                self.assertEqual(self.panel.action.text(), '')
                self.assertEqual(self.panel.position.text(), '')
                self.assertEqual(self.panel.summary.text(), '')
                self.assertEqual(self.panel.table.rowCount(), 0)

    def test_table_displays_exact_12_newest_trades_when_row_has_12(self):
        trades = tuple(
            ResearchTradeView(
                'leg1',
                1,
                date(2026, 1, 2 + i),
                D('20000'),
                date(2026, 1, 3 + i),
                D('20050'),
                D(50 + i),
                'rule_exit',
            )
            for i in range(12)
        )
        row = ResearchStrategyRow('ES10', action='NONE', trades=trades, trade_count=15, win_count=10, net_points=D('600'))
        self.panel.render_view(_ready_view(row, ResearchStrategyRow('ES18', action='NONE')))
        self.assertEqual(self.panel.table.rowCount(), 12)
        self.assertEqual(self.panel.table.item(0, 0).text(), '2026-01-13')
        self.assertEqual(self.panel.table.item(11, 0).text(), '2026-01-02')

    def test_compact_pane_uses_scroll_area_without_clipping_and_shows_six_table_rows(self):
        trades = tuple(
            ResearchTradeView(
                'leg1',
                1,
                date(2026, 1, 2 + i),
                D('20000'),
                date(2026, 1, 3 + i),
                D('20050'),
                D(50 + i),
                'rule_exit',
            )
            for i in range(12)
        )
        es10_row = ResearchStrategyRow(
            'ES10',
            action='ENTER',
            side=1,
            leg='leg1',
            stop_points=D('4191.9'),
            risk_per_contract=D('42007'),
            contracts=0,
            capital_per_contract=D('1410000'),
            trades=trades,
            trade_count=15,
            win_count=10,
            net_points=D('23634'),
        )
        view = _ready_view(es10_row, ResearchStrategyRow('ES18', action='NONE'), next_settlement=date(2026, 12, 16), stale=True)
        self.panel.render_view(view)
        self.panel.resize(300, 260)
        self.panel.show()
        self.app.processEvents()

        scroll = self.panel.findChild(QScrollArea, 'research_scroll')
        self.assertIs(scroll, self.panel.scroll)
        self.assertTrue(scroll.widgetResizable())
        self.assertEqual(scroll.horizontalScrollBarPolicy(), Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        content = scroll.widget()
        children = (self.panel.info, self.panel.action, self.panel.position, self.panel.summary, self.panel.table, self.panel.note)
        for child in children:
            self.assertTrue(content.isAncestorOf(child), child.objectName())
        for button in self.panel.strategy_buttons.values():
            self.assertFalse(content.isAncestorOf(button), button.objectName())

        for label in (self.panel.info, self.panel.action, self.panel.position, self.panel.summary, self.panel.note):
            self.assertTrue(label.wordWrap(), label.objectName())
            self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()), label.objectName())

        required_sum = sum(child.heightForWidth(child.width()) if child.hasHeightForWidth() else child.minimumHeight() for child in children)
        self.assertGreaterEqual(content.height(), required_sum)

        row_height = self.panel.table.verticalHeader().defaultSectionSize()
        header_height = max(self.panel.table.horizontalHeader().height(), self.panel.table.horizontalHeader().sizeHint().height())
        self.assertGreater(row_height, 0)
        self.assertGreater(header_height, 0)
        self.assertGreaterEqual(self.panel.table.minimumHeight(), header_height + 6 * row_height + 2 * self.panel.table.frameWidth())
        self.assertGreaterEqual(self.panel.table.height(), self.panel.table.minimumHeight())
        self.assertGreaterEqual(self.panel.table.viewport().height(), 6 * row_height)

    def test_ds18_button_forward_record_three_blocks_scroll_and_string_source(self):
        ds18_btn = self.panel.strategy_buttons['DS18']
        self.assertEqual(ds18_btn.objectName(), 'research_strategy_ds18')
        self.assertTrue(ds18_btn.accessibleName())
        self.assertFalse(ds18_btn.isChecked())

        trades = (
            Ds18TradeView(date(2026, 12, 2), 'ds18_morn_L', 1, 1, 46, D('21501'), D('21301'), 141, D('21620'), 'time_exit', D('5850')),
            Ds18TradeView(date(2026, 12, 4), 'ds18_aft_S', -1, 1, 151, D('21400'), D('21600'), 295, D('21460'), 'forced_close', D('-3120')),
        )
        ds18_ready = Ds18ForwardView(
            state='READY',
            latest_date=date(2026, 12, 4),
            latest_trades=(trades[1],),
            today_status='incomplete',
            trading_days=4,
            trade_count=2,
            win_count=1,
            net_pnl=D('2730'),
            return_pct=D('0.91'),
            max_drawdown=D('3120'),
            max_drawdown_pct=D('1.04'),
            worst_trade=D('-3120'),
            last_updated=date(2026, 12, 4),
            trades=trades,
        )
        view = ResearchStrategyView(
            instrument_id='TAIFEX:TMFR1',
            state='ACCUMULATING',
            data_date=date(2026, 12, 4),
            sessions=4,
            progress_needed=81,
            ds18=ds18_ready,
        )
        self.panel.render_view(view)
        # Switch to DS18: shows all three blocks even while ES is ACCUMULATING!
        ds18_btn.click()
        self.assertTrue(ds18_btn.isChecked())
        self.assertFalse(self.panel.strategy_buttons['ES10'].isChecked())

        self.assertIn('30 萬資金、每次 1 口小台（模擬計算）', self.panel.info.text())
        self.assertIn('2026-12-04', self.panel.info.text())
        self.assertIn('今日資料不完整，顯示最近完整交易日', self.panel.info.text())
        self.assertIn('最近交易日 2026-12-04', self.panel.action.text())
        self.assertIn('午盤做空', self.panel.action.text())
        self.assertIn('11:16', self.panel.action.text())
        self.assertIn('21400', self.panel.action.text())
        self.assertIn('21600', self.panel.action.text())
        self.assertIn('收盤平倉', self.panel.action.text())
        self.assertIn('-3,120', self.panel.action.text())
        self.assertNotIn('\u2212', self.panel.action.text())

        self.assertIn('2026-12-01 起', self.panel.position.text())
        self.assertIn('交易日 4 天', self.panel.position.text())
        self.assertIn('交易 2 筆', self.panel.position.text())
        self.assertIn('50.0%', self.panel.position.text())
        self.assertIn('+2,730 元', self.panel.position.text())
        self.assertIn('+0.91%', self.panel.position.text())

        self.assertIn('最大回撤 3,120 元（1.04%）', self.panel.summary.text())
        self.assertIn('最差單筆 -3,120 元', self.panel.summary.text())
        self.assertIn('最後更新 2026-12-04', self.panel.summary.text())

        headers = [self.panel.table.horizontalHeaderItem(i).text() for i in range(self.panel.table.columnCount())]
        self.assertEqual(headers, ['日期', '腿／方向', '進場', '出場', '出場原因', '淨損益（元）'])
        self.assertEqual(self.panel.table.rowCount(), 2)
        self.assertEqual(self.panel.table.item(0, 0).text(), '2026-12-04')
        self.assertEqual(self.panel.table.item(0, 1).text(), '午盤做空')
        self.assertEqual(self.panel.table.item(0, 5).text(), '-3,120')
        self.assertEqual(self.panel.table.item(1, 0).text(), '2026-12-02')
        self.assertEqual(self.panel.table.item(1, 1).text(), '早盤做多')
        self.assertEqual(self.panel.table.item(1, 5).text(), '+5,850')

        self.assertIn('DS18 微台當沖（早盤順勢、午盤空頭），1 分 K，當天平倉。只顯示模型在已收盤交易日的結果，不下單。', self.panel.note.text())
        self.assertIn('研究期未通過全部門檻；保留段 2026-09～11 破例只跑一次 +6.9%（跌勢、多為空單）；前瞻紀錄從 2026-12-01 起。', self.panel.note.text())

        # N6: DS18 mode sets DS18-specific accessibleNames (not ES '模型部位' / '近一年統計').
        self.assertEqual(self.panel.action.accessibleName(), ui_text('research_strat.ds18_action_name'))
        self.assertEqual(self.panel.position.accessibleName(), ui_text('research_strat.ds18_position_name'))
        self.assertEqual(self.panel.summary.accessibleName(), ui_text('research_strat.ds18_summary_name'))
        self.assertEqual(self.panel.table.accessibleName(), ui_text('research_strat.ds18_table_name'))

        # No-signal latest day renders 無訊號.
        no_sig_view = ResearchStrategyView(
            instrument_id='TAIFEX:TMFR1',
            state='ACCUMULATING',
            ds18=Ds18ForwardView(
                state='READY',
                latest_date=date(2026, 12, 5),
                latest_trades=(),
                trading_days=5,
                last_updated=date(2026, 12, 5),
            ),
        )
        self.panel.render_view(no_sig_view)
        self.assertEqual(self.panel.action.text(), '最近交易日 2026-12-05：無訊號')

        # Compact resize keeps all DS18 labels wrapped inside research_scroll.
        self.panel.resize(300, 260)
        self.panel.show()
        self.app.processEvents()
        for label in (self.panel.info, self.panel.action, self.panel.position, self.panel.summary, self.panel.note):
            self.assertTrue(label.wordWrap())
            self.assertTrue(self.panel.scroll.widget().isAncestorOf(label))

        # Switching back to ES10 restores ES headers, ES note, and ES accessibleNames cleanly.
        self.panel.strategy_buttons['ES10'].click()
        es_headers = [self.panel.table.horizontalHeaderItem(i).text() for i in range(self.panel.table.columnCount())]
        self.assertEqual(es_headers, ['進場日', '出場日', '方向', '依據', '點數', '出場原因'])
        self.assertEqual(self.panel.note.text(), ui_text('research_strat.note'))
        self.assertEqual(self.panel.action.accessibleName(), ui_text('research_strat.action_name'))
        self.assertEqual(self.panel.position.accessibleName(), ui_text('research_strat.position_name'))
        self.assertEqual(self.panel.summary.accessibleName(), ui_text('research_strat.summary_name'))
        self.assertEqual(self.panel.table.accessibleName(), ui_text('research_strat.table_name'))

        # All research_strat.* keys used in research_strategy_panel.py come from desktop_app/strings/research_strategies.py.
        declared = {key for _phase, _order, key, _text in RESEARCH_STRAT_ENTRIES}
        panel_src = (Path(__file__).resolve().parents[1] / 'desktop_app/features/trading/research_strategy_panel.py').read_text(encoding='utf-8')
        used = set(re.findall(r"'(research_strat\.[a-z0-9_]+)'", panel_src))
        self.assertTrue(used)
        self.assertTrue(used.issubset(declared), f'Missing keys: {sorted(used - declared)}')


class MarketTerminalResearchTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        QThreadPool.globalInstance().waitForDone(3000)
        self.app.processEvents()

    def test_research_tab_is_fifth_tab_after_screener_with_plain_label(self):
        facade = FakeFacade()
        facade.research_strategies = lambda query: ResearchStrategyView(query.instrument_id, 'OFFLINE')
        widget = MarketTerminalWidget(
            facade,
            CandlestickChart(),
            facade.state,
            layout_store=LayoutStore(panel_ids=PANEL_IDS, default_layout=terminal_preset()),
            index_chart=CandlestickChart(show_volume=False),
            panel_factory=WorkspacePanel,
        )
        try:
            self.assertEqual(widget.tabs.count(), 5)
            self.assertIs(widget.tabs.widget(3), widget.screener)
            self.assertIs(widget.tabs.widget(4), widget.research)
            self.assertEqual(widget.tabs.tabText(4), '研究策略')
            # Clicking tab 4 does not open the screener drop-down menu.
            widget.tabs.tabBar().tabBarClicked.emit(4)
            self.assertIsNone(widget.screener._menu)
        finally:
            QThreadPool.globalInstance().waitForDone(3000)
            self.app.processEvents()
            if shiboken6.isValid(widget):
                shiboken6.delete(widget)
            self.app.processEvents()


if __name__ == '__main__':
    unittest.main()
