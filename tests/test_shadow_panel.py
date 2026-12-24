"""Offscreen Qt tests of 執行對照 in the research tab."""

import csv
from datetime import date, timedelta
from decimal import Decimal
import io
import os
from pathlib import Path
import re
import tempfile
import struct
from time import monotonic
from types import SimpleNamespace
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFontDatabase, QFontMetrics, QKeyEvent
from PySide6.QtWidgets import QApplication, QHeaderView, QScrollArea, QStyle, QStyleOptionViewItem, QVBoxLayout, QWidget
import shiboken6

from desktop_app.features.trading import shadow_panel
from desktop_app.features.trading.research_strategy_panel import ResearchStrategyPanel
from desktop_app.features.trading.shadow_panel import ShadowPanel, reason_text
from desktop_app.shell.theme import apply_theme
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.shadow_contracts import ShadowComparison, ShadowMinuteDifference, ShadowView
from quantlab.trading.domain.models import Environment, Market

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 3, 10)
STOCK_ACCOUNT = SimpleNamespace(market=Market.STOCK, environment=Environment.BROKER_SIMULATION)


def measuring_font() -> bytes:
    """A font whose letters are boxes as wide as those of Microsoft JhengHei UI, the font of the program.

    An offscreen test may have no font at all: every letter is then a full square and no measurement says anything about
    the program. The advances (in 1/1000 of the size) were read from msjh.ttc; a letter not listed is as wide as a digit.
    """
    advances = (571, 571, 214, 286, 429, 714, 1000)
    groups = ((0x20, 0x20, 3), (0x2B, 0x2B, 5), (0x2C, 0x2C, 2), (0x2D, 0x2D, 4), (0x2E, 0x2E, 2), (0x2F, 0x2F, 4), (0x3A, 0x3A, 2))
    ranges, at = [], 0x21
    for first, last, glyph in groups:
        if at < first:
            ranges.append((at, first - 1, 1))
        ranges.append((first, last, glyph))
        at = max(at, last + 1)
    ranges += [(at, 0x7E, 1), (0xB7, 0xB7, 2), (0x2014, 0x2014, 6), (0x2192, 0x2192, 6), (0x3000, 0xFFEF, 6)]
    glyphs, offsets = b'', [0]
    for width in advances:
        right = width - 60
        points = struct.pack('>4h', 60, 0, right - 60, 0) + struct.pack('>4h', 0, 700, 0, -700)
        glyphs += struct.pack('>5hHH4B', 1, 60, 0, right, 700, 3, 0, 1, 1, 1, 1) + points + b'\0\0'
        offsets.append(len(glyphs))
    count = len(advances)
    cmap = struct.pack('>HHIIIII', 13, 0, 16 + 12 * len(ranges), 0, len(ranges), *ranges[0][:2])[:16] + b''.join(struct.pack('>3I', *row) for row in ranges)
    names = [(1, 'Microsoft JhengHei UI'), (2, 'Regular'), (4, 'Microsoft JhengHei UI'), (6, 'MeasuringFont')]
    texts = [text.encode('utf-16-be') for _, text in names]
    name = struct.pack('>3H', 0, len(names), 6 + 12 * len(names))
    for index, (identity, _) in enumerate(names):
        name += struct.pack('>6H', 3, 1, 0x409, identity, len(texts[index]), sum(map(len, texts[:index])))
    tables = {
        b'cmap': struct.pack('>HHHHI', 0, 1, 3, 10, 12) + cmap,
        b'glyf': glyphs,
        b'head': struct.pack('>IIIIHHQQ4hHHhhh', 0x10000, 0x10000, 0, 0x5F0F3CF5, 0, 1000, 0, 0, 0, 0, 1000, 700, 0, 8, 2, 1, 0),
        b'hhea': struct.pack('>IhhhHhhhhhhhhhhhH', 0x10000, 1000, -286, 0, 1000, 0, 0, 940, 1, 0, 0, 0, 0, 0, 0, 0, count),
        b'hmtx': b''.join(struct.pack('>Hh', width, 60) for width in advances),
        b'loca': struct.pack(f'>{count + 1}I', *offsets),
        b'maxp': struct.pack('>I14H', 0x10000, count, 4, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0),
        b'name': name + b''.join(texts),
        b'post': struct.pack('>IIhhIIIII', 0x30000, 0, -100, 50, 0, 0, 0, 0, 0),
    }
    head, body, at = struct.pack('>IHHHH', 0x10000, len(tables), 128, 3, 16 * len(tables) - 128), b'', 12 + 16 * len(tables)
    for tag, data in sorted(tables.items()):
        head += struct.pack('>4sIII', tag, 0, at + len(body), len(data))
        body += data + bytes(-len(data) % 4)
    return head + body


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
        self.state = SimpleNamespace(environment=Environment.BROKER_SIMULATION, accounts=(STOCK_ACCOUNT,))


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
        for part in ('完整觀測日 3 天', '未觀測 1 天', '已結束交易 2 筆', '50%', '差 1.5 點', '+1,200 元', '+900 元', '-300 元'):
            self.assertIn(part, summary)
        self.assertIn('樣本不足（完整觀測日 3/20）', self.panel.threshold.text())
        self.assertFalse(self.panel.threshold.isHidden() or self.panel.simulated.isHidden())
        self.assertIn('樣本不足（已結束交易 2/60）', self.panel.threshold.text())
        self.assertEqual(self.panel.simulated.text(), '模擬單：沒有選取期貨帳戶')
        self.assertNotIn('0', self.panel.simulated.text())
        self.assertIn('不含買賣價差，不是實際成交價', self.panel.note.summary.text())
        self.assertIn('每邊 1 點滑價', self.panel.note.details.text())
        self.panel.render_view(view(observed_days=20, trade_count=60))
        self.assertNotIn('樣本不足', self.panel.threshold.text())
        self.assertIn('不會自動開啟任何下單', self.panel.threshold.text())

    def test_nothing_counted_yet_shows_dashes_and_not_zeros(self):
        self.panel.render_view(
            view(observed_days=0, unobserved_days=0, trade_count=0, match_rate=None, mean_price_gap=None, model_net_pnl=None, shadow_net_pnl=None)
        )
        self.assertIn('一致率（動作相同，含價格差）— · 平均每邊價格：—', self.panel.summary.text())
        self.assertIn('模型淨損益 — 元 · 影子淨損益 — 元', self.panel.summary.text())
        self.assertEqual(self.panel.empty.reason.text(), ui_text('shadow.empty'))
        self.assertTrue(self.panel.empty.isVisibleTo(self.panel.table))
        self.assertFalse(self.panel.minutes_title.isVisibleTo(self.panel))
        self.assertFalse(self.panel.export.isEnabled())

    def test_a_row_shows_both_sides_and_each_result_has_words(self):
        rows = [comparison(number, result) for number, result in enumerate(('MATCH', 'PRICE', 'TIME', 'MISSED', 'EXTRA', 'UNOBSERVED'))]
        waiting = comparison(0, 'PENDING', leg='ds18_aft_S', side=-1, model_entry_price=None, model_exit_price=None, price_gap_points=None, price_gap_twd=None)
        self.panel.render_view(view(rows=rows, today=(waiting,)))
        table = self.panel.table
        self.assertEqual(table.rowCount(), 7)
        self.assertEqual([table.item(row, 3).text().split('\n')[0] for row in range(7)], ['待對照', '一致', '價格差', '時間差', '漏訊號', '多訊號', '未觀測'])
        self.assertEqual(
            [table.item(1, column).text() for column in (0, 1, 3)],
            ['03/10\n做多', '09:31 20,092\n11:06 20,090', '一致\n' + ui_text('research_strat.ds18_reason_time_exit')],
        )
        self.assertEqual(table.item(1, 2).text(), '0 點\n0 元')
        self.assertFalse(self.panel.detail.isVisibleTo(self.panel))
        table.selectRow(1)
        for part in (
            '2026/03/10 做多',
            '早盤做多',
            '模型進場 09:31 20,093',
            '模型出場 11:06 20,089',
            '看到價進場 09:31 20,092',
            '看到價出場 11:06 20,090',
            '延遲秒 進 1.2／出 0.4',
            '出場原因 持有到期',
        ):
            self.assertIn(part, self.panel.detail.text())
        table.selectRow(0)
        self.assertIn('模型進場 —', self.panel.detail.text())
        self.assertIn('價差 —，—', self.panel.detail.text())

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
        down = table.verticalScrollBar().value()
        self.assertGreater(down, 0)
        self.assertEqual(table.horizontalScrollBar().maximum(), 0)
        for gap in (D('2'), D('-1')):
            self.panel.render_view(view(rows=[comparison(number, price_gap_points=gap, price_gap_twd=gap * 50) for number in range(20)]))
            self.app.processEvents()
            self.assertEqual(table.verticalScrollBar().value(), down)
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
        self.assertEqual([self.panel.minutes.item(row, 3).text() for row in range(3)], ['即時\n沒有', '價格\n不同', '即時\n不完整'])
        self.assertIn('2026/03/10', self.panel.minutes_title.text())

    def test_the_export_writes_every_comparison_as_csv(self):
        rows = [comparison(number) for number in range(25)]
        self.facade.answer = view(rows=rows, today=(comparison(-1, 'PENDING'),))
        rows[0] = comparison(0, model_net_pnl=D('-281'), shadow_net_pnl=D('-331'))
        self.facade.answer = view(rows=rows, today=self.facade.answer.today)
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
            self.assertEqual((row['模型出場價'], row['出場看到價'], row['模型淨損益'], row['影子淨損益']), ('20089', '20090', '-281', '-331'))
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

    def test_a_gap_says_worse_or_better_in_words_and_the_colour_agrees(self):
        rows = [
            comparison(0, 'PRICE', price_gap_points=D('3'), price_gap_twd=D('150')),
            comparison(1, 'PRICE', price_gap_points=D('-2'), price_gap_twd=D('-100')),
            comparison(2),
        ]
        self.panel.render_view(view(rows=rows, mean_price_gap=D('-0.5')))
        cells = [self.panel.table.item(row, 2) for row in range(3)]
        self.assertEqual([cell.text() for cell in cells], ['差 3 點\n差 150 元', '好 2 點\n好 100 元', '0 點\n0 元'])
        # The colours of a loss and of a profit; none for no difference.
        self.assertEqual([cell.foreground().color().name() for cell in cells[:2]], ['#16803c', '#c62828'])
        self.assertIsNone(cells[2].data(Qt.ItemDataRole.ForegroundRole))
        self.assertIn('平均每邊價格：好 0.5 點', self.panel.summary.text())

    def test_figures_that_round_to_zero_carry_no_sign(self):
        self.panel.render_view(view(mean_price_gap=D('-0.04'), model_net_pnl=D('0.4'), shadow_net_pnl=D('-0.05')))
        summary = self.panel.summary.text()
        self.assertIn('平均每邊價格：0.0 點', summary)
        self.assertIn('模型淨損益 0 元 · 影子淨損益 0 元 · 影子減模型 0 元', summary)

    def test_the_futures_account_is_only_missed_where_it_would_be_listed(self):
        futures = SimpleNamespace(market=Market.INDEX_FUTURE, environment=Environment.BROKER_SIMULATION)
        for environment, accounts, expected in (
            (Environment.BROKER_SIMULATION, (STOCK_ACCOUNT,), '模擬單：沒有選取期貨帳戶'),
            (Environment.BROKER_SIMULATION, (), '模擬單：還沒讀到帳戶清單'),
            (Environment.BROKER_SIMULATION, (futures,), '模擬單比對：尚未支援'),
            (Environment.LOCAL, (), '模擬單比對：尚未支援'),
        ):
            self.panel.host.state = SimpleNamespace(environment=environment, accounts=accounts)
            self.panel.render_view(view())
            self.assertEqual(self.panel.simulated.text(), expected)
        self.panel.render_view(view(simulated='NO_ACCOUNT'))
        self.assertEqual(self.panel.simulated.text(), '模擬單：尚無期貨帳戶')
        self.panel.render_view(view(simulated='READY'))
        self.assertEqual(self.panel.simulated.text(), '模擬單：已有紀錄')

    def test_a_record_that_cannot_be_read_keeps_what_was_shown(self):
        rows = [comparison(0), comparison(1)]
        self.facade.answer = view(rows=rows)
        self.panel.render_view(view(rows=rows))
        self.panel.table.selectRow(1)
        self.wait(lambda: not self.panel._inflight and self.facade.queries)
        shown = self.panel.summary.text(), self.panel.threshold.text(), self.panel.detail.text()
        self.panel.render_view(ShadowView('ES10', 'STOPPED', 'shadow_store_damaged'))
        self.assertEqual(self.panel.state_line.text(), '影子紀錄讀取失敗 · ' + reason_text('shadow_store_damaged'))
        self.assertEqual((self.panel.summary.text(), self.panel.threshold.text(), self.panel.detail.text()), shown)
        self.assertEqual(self.panel.table.rowCount(), 2)
        self.assertEqual({index.row() for index in self.panel.table.selectionModel().selectedRows()}, {1})
        self.assertTrue(self.panel.export.isEnabled())

    def test_the_place_of_the_rows_follows_a_connection_lost_after_an_empty_answer(self):
        for answer, words, link in (
            (view(rows=()), 'shadow.empty', False),
            (ShadowView('ES10', 'OFFLINE', 'market_data_not_connected'), 'shadow.empty_offline', True),
            (view(rows=()), 'shadow.empty', False),
            (ShadowView('ES10', 'STOPPED', 'shadow_store_damaged'), 'shadow.empty_failed', False),
            (view(rows=()), 'shadow.empty', False),
        ):
            with self.subTest(words):
                self.panel.render_view(answer)
                self.assertEqual(self.panel.empty.reason.text(), ui_text(words))
                self.assertEqual(self.panel.empty.reason.accessibleName(), ui_text(words))
                self.assertEqual(self.panel.empty.next.isHidden(), not link)

    def test_a_day_closed_for_missing_minutes_is_named_as_an_exit(self):
        self.panel.render_view(view(rows=[comparison(reason='skipped_session_exit')]))
        self.assertEqual(self.panel.table.item(0, 3).text(), '一致\n缺漏平倉')

    def test_a_record_never_read_shows_dashes_and_says_so(self):
        self.assertEqual(self.panel.empty.reason.text(), '影子紀錄讀取中')
        self.panel.render_view(ShadowView('ES10', 'STOPPED', 'shadow_store_damaged'))
        self.assertEqual((self.panel.summary.text(), self.panel.threshold.text(), self.panel.empty.reason.text()), ('—', '', ui_text('shadow.empty_failed')))
        self.assertTrue(self.panel.empty.next.isHidden())
        self.assertTrue(self.panel.threshold.isHidden() and self.panel.simulated.isHidden())
        self.assertEqual(self.panel.table.rowCount(), 0)
        self.assertFalse(self.panel.export.isEnabled())
        self.panel.set_strategy('DS18')
        self.facade.error = RuntimeError('x')
        self.panel.refresh()
        self.wait(lambda: self.panel.state_line.text() == '影子紀錄讀取失敗')
        self.assertEqual(self.panel.summary.text(), '—')

    def test_an_export_without_something_to_write_leaves_the_earlier_file(self):
        self.panel.render_view(view(rows=[comparison()]))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'out.csv'
            path.write_bytes(b'earlier')
            self.panel.choose_path = lambda default: str(path)
            for answer, error, expected in (
                (ShadowView('ES10', 'STOPPED', 'shadow_store_damaged'), None, '匯出失敗：影子紀錄讀取失敗，沒有寫入檔案'),
                (view(), RuntimeError('x'), '匯出失敗：影子紀錄讀取失敗，沒有寫入檔案'),
                (view(rows=()), None, '沒有可匯出的紀錄，沒有寫入檔案'),
            ):
                self.facade.answer, self.facade.error = answer, error
                self.panel.export_status.setText('')
                self.panel.export.click()
                self.wait(lambda: self.panel.export_status.text() != '')
                self.assertEqual(self.panel.export_status.text(), expected)
                self.assertEqual(path.read_bytes(), b'earlier')

    def test_an_export_of_the_strategy_left_behind_says_nothing_here(self):
        self.facade.answer = view(rows=[comparison()])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'out.csv'
            self.panel.choose_path = lambda default: str(path)
            self.panel.render_view(view(rows=[comparison()]))
            self.panel.export.click()
            self.panel.set_strategy('DS18')
            self.wait(path.exists)
            self.wait(lambda: not self.panel._requests)
            self.assertEqual(self.panel.export_status.text(), '')

    def test_a_text_that_starts_like_a_formula_is_written_as_a_text(self):
        text = shadow_panel.csv_text(view(rows=[comparison(model_net_pnl=D('-280'))], version='=1+1'))
        table = list(csv.reader(io.StringIO(text.lstrip('\ufeff'))))
        row = dict(zip(table[0], table[1]))
        self.assertEqual((row['規則版本'], row['模型淨損益']), ("'=1+1", '-280'))

    def test_the_minutes_are_those_of_the_day_the_entry_or_the_exit_explains(self):
        later = DAY + timedelta(days=2)
        for shadow_entry, expected in ((46, later), (47, DAY)):
            rows = [comparison(0, 'TIME', exit_date=later, shadow_entry_minute=shadow_entry)]
            self.facade.answer = view(rows=rows)
            self.panel.set_strategy('DS18' if self.panel.strategy_id == 'ES10' else 'ES10')
            self.facade.answer = view(self.panel.strategy_id, rows=rows)
            self.panel.render_view(self.facade.answer)
            asked = len(self.facade.queries)
            self.panel.table.selectRow(0)
            self.wait(lambda: len(self.facade.queries) > asked and not self.panel._inflight)
            self.assertEqual(self.facade.queries[-1].trade_date, expected)

    def test_a_trade_that_leaves_on_a_later_day_is_asked_for_that_day(self):
        open_still = comparison(0, 'PENDING', exit_date=None, shadow_exit_minute=None, shadow_exit_price=None, model_exit_price=None)
        self.facade.answer = view(today=(open_still,))
        self.panel.render_view(self.facade.answer)
        self.panel.table.selectRow(0)
        self.wait(lambda: self.facade.queries and not self.panel._inflight)
        self.assertEqual(self.facade.queries[-1].trade_date, DAY)
        later = DAY + timedelta(days=1)
        self.facade.answer = view(rows=[comparison(0, exit_date=later)])
        self.panel.refresh()
        self.wait(lambda: self.facade.queries[-1].trade_date == later and not self.panel._inflight)
        self.assertEqual({index.row() for index in self.panel.table.selectionModel().selectedRows()}, {0})

    def test_a_refresh_asked_while_one_runs_is_made_after_it(self):
        self.panel.refresh()
        self.panel.refresh()
        self.assertTrue(self.panel._again)
        self.wait(lambda: len(self.facade.queries) == 2 and not self.panel._inflight)

    def test_a_code_without_words_is_called_unknown_and_logged(self):
        with self.assertLogs(shadow_panel.logger, 'WARNING') as logged:
            self.panel.render_view(view(state='STOPPED', code='a_new_code', rows=[comparison(reason='new_reason', leg='new_leg')]))
        self.assertEqual(self.panel.state_line.text(), '影子紀錄：已停止（行情、對帳與出場照常） · 狀態未知')
        self.assertEqual(self.panel.table.item(0, 3).text(), '一致\n原因未知')
        self.panel.table.selectRow(0)
        self.assertIn('出場原因 原因未知', self.panel.detail.text())
        self.assertIn('a_new_code', '\n'.join(logged.output))

    def test_the_minutes_are_loading_until_those_of_the_day_arrive(self):
        rows = [comparison(0), comparison(1)]
        self.panel.render_view(view(rows=rows))
        self.facade.answer = view(rows=rows)
        self.panel.table.selectRow(1)
        self.assertEqual(self.panel.minutes_title.text(), '2026/03/09 的分鐘 K 讀取中')
        self.assertTrue(self.panel.minutes.isVisibleTo(self.panel))

    def test_choosing_another_row_does_not_move_the_page(self):
        rows = [comparison(0), comparison(1)]
        differences = (ShadowMinuteDifference(46, (), (D('1'), D('2'), D('1'), D('2'))),)
        self.facade.answer = view(rows=rows, differences=differences, differences_date=DAY)
        area = QScrollArea()
        self.addCleanup(shiboken6.delete, area)
        area.setWidgetResizable(True)
        self.panel.setParent(None)
        holder = self.panel
        area.setWidget(holder)
        area.resize(330, 320)
        area.show()
        self.panel.render_view(view(rows=rows))
        self.panel.table.selectRow(0)
        self.wait(lambda: self.panel.minutes.rowCount() == 1)
        self.app.processEvents()
        bar = area.verticalScrollBar()
        bar.setValue(bar.maximum())
        before = bar.value()
        self.assertGreater(before, 0)
        self.facade.answer = view(rows=rows)  # the second day has no minute that differs
        self.panel.table.selectRow(1)
        self.wait(lambda: not self.panel._inflight and self.panel.minutes.rowCount() == 0)
        self.app.processEvents()
        self.assertEqual(bar.value(), before)
        area.takeWidget().setParent(None)

    def themed_tab(self, width):
        """The research tab at the width the market page gives it, with the styles and the letter widths of the program."""
        identity = QFontDatabase.addApplicationFontFromData(measuring_font())
        self.assertGreaterEqual(identity, 0)
        self.addCleanup(QFontDatabase.removeApplicationFont, identity)
        window = QWidget()
        self.addCleanup(shiboken6.delete, window)
        window.setProperty('appearanceTheme', 'light')
        window.setProperty('appearanceConvention', 'red_up')
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        self.facade.research_strategies = lambda query: (_ for _ in ()).throw(RuntimeError('not of interest'))
        tab = ResearchStrategyPanel(Host(self.facade))
        layout.addWidget(tab)
        window.resize(width, 260)
        apply_theme(window)
        window.show()
        self.wait(lambda: not tab._inflight and not tab.shadow._inflight)
        self.app.processEvents()
        return tab

    def assert_nothing_cut(self, table):
        """Every line of every cell and header is painted whole, inside the part of the table that is in sight."""
        self.assertEqual(table.horizontalScrollBar().maximum(), 0)
        style, header = table.style(), table.horizontalHeader()
        margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, None, table) + 1
        self.assertEqual(header.length(), table.viewport().width())
        self.assertEqual(header.sectionResizeMode(table.columnCount() - 1), QHeaderView.ResizeMode.Stretch)  # a longer word would wrap
        for column in range(table.columnCount()):
            lines = table.horizontalHeaderItem(column).text().split('\n')
            self.assertLessEqual(max(map(header.fontMetrics().horizontalAdvance, lines)) + 10, header.sectionSize(column), lines)
            for row in range(table.rowCount()):
                index = table.model().index(row, column)
                option = QStyleOptionViewItem()
                table.initViewItemOption(option)
                option.rect = table.visualRect(index)
                table.itemDelegate().initStyleOption(option, index)
                room = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, option, table)
                metrics, lines = QFontMetrics(option.font), index.data().split('\n')
                self.assertLessEqual(max(map(metrics.horizontalAdvance, lines)), room.width() - 2 * margin, (row, lines))
                self.assertLessEqual(len(lines) * metrics.height(), room.height(), (row, lines))

    def test_the_measuring_font_is_as_wide_as_the_font_of_the_program(self):
        tab = self.themed_tab(326)
        metrics = tab.shadow.table.fontMetrics()
        self.assertEqual(tab.shadow.table.fontInfo().pixelSize(), 14)
        self.assertAlmostEqual(metrics.horizontalAdvance('差 61,700 元'), 79, delta=2)
        self.assertAlmostEqual(metrics.horizontalAdvance('09:31 32,999'), 82, delta=2)

    def test_the_widest_figures_fit_the_narrowest_column_of_the_market_page(self):
        """326 and 352 pixels: the research tab in a window of 1280x720 and of 1366x768; twenty rows, so the rows scroll."""
        reasons = [*shadow_panel._EXIT_KEYS, '']
        results = ('MATCH', 'PRICE', 'TIME', 'MISSED', 'EXTRA', 'UNOBSERVED', 'PENDING')
        for points in (D('1234'), D('-1234')):
            values = dict(price_gap_points=points, price_gap_twd=points * 50, shadow_entry_price=D('32999'), shadow_exit_price=D('34233'))
            rows = [comparison(n, results[n % 7], reason=reasons[n % 9], side=-1 if n % 2 else 1, **values) for n in range(20)]
            price = (D('32999'), D('34233'), D('32888'), D('33999'))
            differences = tuple(ShadowMinuteDifference(n, price, price, n % 2 == 0) for n in range(20))
            self.facade.answer = view(rows=rows, differences=differences, differences_date=DAY)
            for width, inner in ((326, 310), (352, 336)):
                with self.subTest(points=points, width=width):
                    panel = self.themed_tab(width).shadow
                    self.assertLessEqual(panel.width(), inner, 'not wider than in the program')
                    self.assertLessEqual(panel.minimumSizeHint().width(), 306)
                    self.assertGreater(panel.table.verticalScrollBar().maximum(), 0)
                    self.assertIn('差 61,700 元' if points > 0 else '好 61,700 元', panel.table.item(0, 2).text())
                    self.assert_nothing_cut(panel.table)
                    panel.table.selectRow(0)
                    self.wait(lambda: panel.minutes.rowCount() == 20 and not panel._inflight)
                    self.app.processEvents()
                    self.assert_nothing_cut(panel.minutes)
                    self.assert_nothing_cut(panel.table)

    def test_a_failed_read_after_choosing_a_row_ends_the_waiting(self):
        rows = [comparison(0), comparison(1)]
        for answer, error in (
            (view(rows=rows), RuntimeError('x')),
            (ShadowView('ES10', 'STOPPED', 'shadow_store_damaged'), None),
            (ShadowView('ES10', 'OFFLINE'), None),
        ):
            with self.subTest(answer=answer.state, error=error):
                self.facade.answer, self.facade.error = view(rows=rows), None
                self.panel.render_view(view(rows=rows))
                self.panel.table.clearSelection()
                self.wait(lambda: not self.panel._inflight)
                self.facade.answer, self.facade.error = answer, error
                self.panel.table.selectRow(1)
                self.assertEqual(self.panel.minutes_title.text(), '2026/03/09 的分鐘 K 讀取中')
                self.wait(lambda: not self.panel._inflight)
                self.assertEqual(self.panel.minutes_title.text(), ui_text('shadow.minutes_unread').format('2026/03/09'))
                self.panel.table.selectRow(0)  # another try, not the old failure
                self.assertEqual(self.panel.minutes_title.text(), '2026/03/10 的分鐘 K 讀取中')
                self.wait(lambda: not self.panel._inflight)
                self.facade.answer, self.facade.error = view(rows=rows, differences_date=DAY), None
                self.panel.refresh()
                self.wait(lambda: not self.panel._inflight)
                self.assertEqual(self.panel.minutes_title.text(), ui_text('shadow.minutes_same').format('2026/03/10'))

    def test_without_quotes_it_says_not_connected_and_leads_to_the_settings(self):
        opened = []
        self.panel.navigation = SimpleNamespace(setCurrentRow=opened.append)  # the panel is its own window here
        self.panel.render_view(ShadowView('ES10', 'OFFLINE'))
        self.assertEqual(self.panel.state_line.text(), '影子紀錄：行情未連線')
        self.assertEqual(self.panel.summary.text(), '—')
        self.assertEqual(self.panel.empty.reason.text(), ui_text('shadow.empty_offline'))
        self.assertFalse(self.panel.empty.next.isHidden())
        self.panel.empty.next.click()
        self.assertEqual(opened, [5])
        rows = [comparison()]
        self.panel.render_view(view(rows=rows))
        self.assertTrue(self.panel.empty.isHidden())
        self.panel.render_view(ShadowView('ES10', 'OFFLINE'))
        self.assertEqual((self.panel.state_line.text(), self.panel.table.rowCount()), ('影子紀錄：行情未連線', 1))
        self.panel.render_view(view(state='UNOBSERVED', code='market_data_not_connected'))
        self.assertFalse(self.panel.empty.next.isHidden())
        self.panel.render_view(view())
        self.assertTrue(self.panel.empty.next.isHidden())

    def test_an_export_without_quotes_names_the_reason(self):
        self.assertEqual(ShadowPanel._exported('unused', ShadowView('ES10', 'OFFLINE'), None), '匯出失敗：行情未連線，沒有寫入檔案')

    def test_tab_leaves_both_tables(self):
        self.panel.render_view(view(rows=[comparison(0), comparison(1)]))
        for table in (self.panel.table, self.panel.minutes):
            self.assertFalse(table.tabKeyNavigation(), table.objectName())
        self.panel.show()
        self.panel.table.setFocus()
        self.app.sendEvent(self.panel.table, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier))
        self.assertIsNot(self.app.focusWidget(), self.panel.table)

    def test_the_details_say_the_seen_prices_and_the_money_and_follow_a_refresh(self):
        first = comparison(0, 'PRICE', reason='rule_exit', shadow_exit_price=D('20064'), price_gap_points=D('25'), price_gap_twd=D('1250'))
        self.facade.answer = view(rows=[first])
        self.panel.render_view(view(rows=[first]))
        self.panel.table.selectRow(0)
        lines = self.panel.detail.text().split('\n')
        self.assertIn('模型出場 11:06 20,089', lines)
        self.assertIn('看到價出場 11:06 20,064', lines)
        self.assertIn('價差 差 25 點，差 1,250 元', lines)
        self.assertIn('出場原因 ' + ui_text('research_strat.reason_rule_exit'), lines)
        self.assertEqual(self.panel.table.item(0, 3).text(), '價格差\n規則出場')
        self.assertIn(ui_text('research_strat.reason_rule_exit'), self.panel.table.item(0, 3).toolTip())
        self.wait(lambda: not self.panel._inflight)
        changed = comparison(0, 'PRICE', reason='stop', shadow_exit_price=D('20101'), price_gap_points=D('-12'), price_gap_twd=D('-600'))
        self.panel.render_view(view(rows=[changed]))
        lines = self.panel.detail.text().split('\n')
        self.assertIn('看到價出場 11:06 20,101', lines)
        self.assertIn('價差 好 12 點，好 600 元', lines)
        self.assertIn('出場原因 停損', lines)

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
                'quantlab/trading/runtime/shadow.py',
            )
        )
        codes = set(re.findall(r"'((?:shadow|market_data|journal|kline_store|research_model|settlement_days)_[a-z_]+)'", source))
        self.assertIn('settlement_days_unavailable', codes)
        codes -= {'shadow_entry', 'shadow_exit'}  # names of the two sides of a comparison
        self.assertGreater(len(codes), 8)
        for code in {*codes, 'subscription_limit_reached', 'market_data_subscription_failed', 'kline_store_unavailable', 'kline_store_checking'}:
            self.assertNotIn(reason_text(code), (code, ui_text('shadow.unknown')), code)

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
