"""The performance page (UX-2 section 5): what it asks for, what it says and what stays put. Offscreen, no engine."""

import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from threading import Event
from time import monotonic
import unittest
from zoneinfo import ZoneInfo

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem
import shiboken6

from desktop_app.features.trading.performance_chart import ticks
from desktop_app.features.trading.performance_panel import CLOSE_DUE, DAY_CLOSE
from desktop_app.features.trading.window import TradingWindow
from desktop_app.shell.theme import CHART_COLORS, _apply_trading_page_theme, apply_theme
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import PerformanceView
from quantlab.trading.application.notice_center import SUMMARY_AT
from quantlab.trading.application.notice_contracts import ClosingPoint, NoticeBoard, NoticeQuery
from quantlab.trading.domain.automatic_calendar import TMF_CLOSE
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from tests import test_m2_manual_ui as support

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo('Asia/Taipei'))
PAGE = 4
OPEN = Decimal('13')  # an open position, so that the realized part is never the whole


def close(when, equity, *, source='BROKER_SIMULATION', strategy_id='A', version='1'):
    value = Decimal(equity)
    return ClosingPoint(date.fromisoformat('2026-' + when), source, strategy_id, version, value - OPEN, OPEN, Decimal('3'), value)


def result(strategy_id, version=1, **values):
    figures = dict(net_pnl=Decimal('-1234.5'), unrealized_pnl=Decimal('20'), costs=Decimal('71'), drawdown=Decimal('1300'), holding_days='5') | values
    return PerformanceView(strategy_id, version, Market.STOCK, 'SWING:3-5', Environment.BROKER_SIMULATION, **figures)


GAPPED = (close('12-21', '1000'), close('12-23', '-2500'), close('12-24', '-1500'))


class Facade(support.ManualFacade):
    def __init__(self, closes=()):
        super().__init__()
        self.board, self.error, self.asked, self.held = NoticeBoard('RECORDING', closes=tuple(closes)), None, [], None

    def notices(self, query):
        self.asked.append(query)
        board, error, held = self.board, self.error, self.held
        if held is not None:
            held.wait(5)
        if error is not None:
            raise error
        return board


class PerformancePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def open(self, closes=(), *, page=PAGE, **options):
        self.facade = Facade(closes)
        self.facade.state = replace(self.facade.state, performance=(result('A'), result('A', 2), result('B')))
        self.window = TradingWindow(self.facade, self.facade.state, trading_days=built_in_calendar().days, **options)
        self.window.poll.stop()
        self.window.setProperty('allow_close_for_tests', True)
        self.addCleanup(self.remove, self.window)
        self.panel = self.window.performance_panel
        self.panel.now = lambda: NOW
        self.window.show()
        self.window.navigation.setCurrentRow(page)
        self.settle()
        return self.panel

    def remove(self, window):
        if self.facade.held is not None:
            self.facade.held.set()
        if shiboken6.isValid(window):
            shiboken6.delete(window)

    def settle(self, done=None):
        done = done or (lambda: not self.panel._inflight)
        limit = monotonic() + 5
        while not done() and monotonic() < limit:
            self.app.processEvents()
            QTest.qWait(2)
        self.app.processEvents()
        self.assertTrue(done())

    def words(self):
        return [row.words.text() for row in self.panel.legend_rows if not row.isHidden()]

    # ---- When it asks.

    def test_only_opening_the_page_or_a_choice_asks_and_never_the_clock_of_the_window(self):
        panel = self.open(GAPPED, page=0)
        self.assertEqual(self.facade.asked, [])
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertEqual(self.facade.asked, [NoticeQuery('CLOSES')])
        for version in range(5, 9):
            self.window.apply_state(replace(self.window.state, version=version))
        self.assertEqual(len(self.facade.asked), 1)
        for number, act in enumerate((panel.period_buttons['7d'].click, panel.reload.click), 2):
            act()
            self.settle()
            self.assertEqual(len(self.facade.asked), number)
        self.window.navigation.setCurrentRow(0)
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertEqual(len(self.facade.asked), 4)
        self.assertEqual(self.facade.commands, [])

    def test_a_slow_answer_does_not_hold_the_window_and_choices_meanwhile_ask_once_more(self):
        panel = self.open(GAPPED, page=0)
        self.facade.held = Event()
        began = monotonic()
        self.window.navigation.setCurrentRow(PAGE)
        for period in ('7d', '30d', 'year', 'all'):
            panel.period_buttons[period].click()
        self.app.processEvents()
        self.assertLess(monotonic() - began, 2)
        self.assertEqual(panel.chart.message, ui_text('ux2.performance.loading'))
        self.settle(lambda: len(self.facade.asked) == 1)
        self.facade.held.set()
        self.settle(lambda: len(self.facade.asked) == 2 and not panel._inflight)

    def test_a_late_answer_of_an_older_query_is_dropped(self):
        for name, abandon in (
            ('after the time limit', lambda: self.panel._timed_out()),
            ('after another account was opened', lambda: self.window.apply_state(replace(self.window.state, context_epoch=1, context_id='other'))),
        ):
            with self.subTest(name):
                self.open(GAPPED, page=0)
                old = self.facade.held = Event()
                self.window.navigation.setCurrentRow(PAGE)
                self.settle(lambda: len(self.facade.asked) == 1)
                self.facade.held, self.facade.board = None, NoticeBoard('RECORDING', closes=(close('12-23', '7'), close('12-24', '8')))
                abandon()
                if not self.panel._inflight:
                    self.panel.reload.click()
                self.settle(lambda: self.panel.board is not None)
                newer = self.panel.board
                old.set()
                self.settle(lambda: not self.panel._requests)
                self.assertIs(self.panel.board, newer)
                self.assertIn('+8', self.words()[0])

    # ---- What it says.

    def test_too_few_closes_say_accumulating_with_their_number(self):
        for name, closes, period, message in (
            ('none', (), 'all', ui_text('ux2.performance.accumulating').format(0)),
            ('one', GAPPED[:1], 'all', ui_text('ux2.performance.accumulating').format(1)),
            ('two', GAPPED[:2], 'all', ''),
            ('one of the period', (close('11-02', '1'), close('12-24', '2')), '7d', ui_text('ux2.performance.period_short').format(1)),
            ('none of the period', (close('11-02', '1'), close('11-03', '2')), '7d', ui_text('ux2.performance.period_short').format(0)),
        ):
            with self.subTest(name):
                panel = self.open(closes)
                panel.period_buttons[period].click()
                self.settle()
                self.assertEqual(panel.chart.message, message)
                panel.chart.grab()

    def test_each_state_of_the_records_is_told_and_unknown_is_never_nothing(self):
        for state, status, message in (
            ('RECORDING', '', ui_text('ux2.performance.accumulating').format(0)),
            ('UNSAVED', ui_text('ux2.performance.state_unsaved'), ui_text('ux2.performance.accumulating').format(0)),
            ('STOPPED', ui_text('ux2.performance.state_stopped'), ui_text('ux2.performance.accumulating').format(0)),
            ('WAITING', ui_text('ux2.performance.state_waiting'), ui_text('ux2.performance.unknown')),
            ('OFFLINE', ui_text('ux2.performance.state_offline'), ui_text('ux2.performance.unknown')),
            ('ELSE', ui_text('ux2.performance.state_unknown'), ui_text('ux2.performance.unknown')),
        ):
            with self.subTest(state), self.assertNoLogs() if state != 'ELSE' else self.assertLogs('desktop_app.features.trading.performance_panel'):
                panel = self.open(page=0)
                self.facade.board = NoticeBoard(state)
                self.window.navigation.setCurrentRow(PAGE)
                self.settle()
                self.assertEqual((panel.status.text(), panel.status.isHidden()), (status, not status))
                self.assertEqual(panel.chart.message, message)

    def test_records_of_a_stopped_program_stay_visible_with_the_warning(self):
        panel = self.open(GAPPED, page=0)
        self.facade.board = replace(self.facade.board, state='STOPPED')
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertEqual((panel.chart.message, len(panel.curves.lines)), ('', 1))
        self.assertEqual(panel.status.text(), ui_text('ux2.performance.state_stopped'))

    def test_a_failed_query_says_so_and_keeps_what_was_read_with_its_time(self):
        for earlier in (False, True):
            for error in (DomainError('outcome_unknown', 'private words'), ConnectionError('private words')):
                with self.subTest(earlier=earlier, error=type(error).__name__):
                    panel = self.open(GAPPED, page=PAGE if earlier else 0)
                    self.facade.error = error
                    with self.assertLogs('desktop_app.features.trading.performance_panel') as logs:
                        panel.reload.click() if earlier else self.window.navigation.setCurrentRow(PAGE)
                        self.settle()
                    self.assertNotIn('private', ''.join(logs.output))
                    self.assertIn(ui_text('ux2.performance.failed'), panel.status.text())
                    self.assertEqual('12/25 10:00' in panel.status.text(), earlier)
                    self.assertEqual(panel.chart.message, '' if earlier else ui_text('ux2.performance.unknown'))
                    self.facade.error = None
                    panel.reload.click()
                    self.settle()
                    self.assertTrue(panel.status.isHidden())

    def test_no_answer_in_time_says_so_and_the_page_can_ask_again(self):
        panel = self.open(GAPPED, page=0)
        self.facade.held = Event()
        panel.limit.setInterval(30)
        self.window.navigation.setCurrentRow(PAGE)
        self.settle(lambda: panel._problem == 'timeout')
        self.assertEqual((panel.status.text(), panel.chart.message), (ui_text('ux2.performance.timeout'), ui_text('ux2.performance.unknown')))
        self.facade.held.set()
        self.facade.held = None
        panel.limit.setInterval(15_000)
        panel.reload.click()
        self.settle()
        self.assertEqual((panel.status.text(), panel.chart.message), ('', ''))

    def test_the_figures_are_also_words(self):
        panel = self.open(GAPPED)
        self.assertEqual(self.words(), ['A v1｜最新 2026/12/24：-1,500 元｜期間最大回撤 3,500 元｜3 個收盤點，缺 1 日'])
        self.assertIn('2026/12/21 – 2026/12/24', panel.range.text())
        self.assertIn(ui_text('ux2.performance.gap_note'), panel.range.text())
        self.assertNotIn(ui_text('ux2.performance.no_calendar'), panel.range.text())
        self.assertEqual(panel._day_text(date(2026, 12, 22)).splitlines()[1], ui_text('ux2.performance.day_missing').format('A v1'))
        self.assertIn('-2,500', panel._day_text(date(2026, 12, 23)))
        self.assertTrue(panel.chart.accessibleName())
        for key in ('ux2.performance.curve_short', 'ux2.performance.curve_help'):
            self.assertIn('有收盤紀錄以來', ui_text(key))
            self.assertNotIn('從版本啟用後', ui_text(key))

    def test_days_after_the_last_close_are_told_and_marked_and_never_called_no_gap(self):
        panel = self.open((close('12-09', '100'), close('12-10', '500')))
        (words,) = self.words()
        self.assertTrue(words.endswith('2 個收盤點｜最新收盤之後 10 個交易日沒有紀錄'), words)
        self.assertNotIn('缺 0', words)
        self.assertIn(ui_text('ux2.performance.gap_note'), panel.range.text())
        chart = panel.chart
        chart.setFocus()
        QTest.keyClick(chart, Qt.Key.Key_End)
        self.assertEqual(chart.accessibleDescription(), '2026/12/24\nA v1：最新收盤之後沒有紀錄')
        chart.setStyleSheet('qproperty-mutedColour:#00ff00;')
        chart.style().unpolish(chart)
        chart.style().polish(chart)
        image, area = chart.grab().toImage(), chart.areas()[0]
        for index in range(12):
            middle = int(chart.x_of(area, index))
            found = {image.pixelColor(x, y).name() for x in range(middle - 8, middle + 8) for y in range(int(area.top()), int(area.bottom()))}
            self.assertEqual('#00ff00' in found, index >= 2, index)
        panel.period_buttons['7d'].click()
        self.settle()
        self.assertIn('最新收盤之後 10 個交易日沒有紀錄', self.words()[0])

    def test_one_close_long_ago_is_still_told_as_late(self):
        self.open((close('12-10', '500'),))
        self.assertIn('最新收盤之後 10 個交易日沒有紀錄', self.words()[0])

    def test_the_day_of_today_is_late_only_after_the_close(self):
        self.assertEqual(DAY_CLOSE, TMF_CLOSE)
        self.assertEqual(CLOSE_DUE, time(*SUMMARY_AT))
        for hour, minute, pending, late, slots in (
            (9, 0, False, False, 2),
            (13, 44, False, False, 2),
            (13, 45, True, False, 2),
            (14, 29, True, False, 2),
            (14, 30, False, True, 3),
        ):
            with self.subTest(hour=hour, minute=minute):
                panel = self.open((close('12-22', '1'), close('12-23', '2')), page=0)
                panel.now = lambda: NOW.replace(day=24, hour=hour, minute=minute)
                self.window.navigation.setCurrentRow(PAGE)
                self.settle()
                self.assertEqual('今天的收盤還在整理' in self.words()[0], pending)
                self.assertEqual('最新收盤之後 1 個交易日沒有紀錄' in self.words()[0], late)
                self.assertEqual((len(panel.curves.slots), bool(panel.curves.lines[0].after)), (slots, late))
        # Another strategy already closed today: today is on the axis, not hatched, and cursor tells pending for B.
        panel = self.open((close('12-23', '1'), close('12-24', '2'), close('12-22', '1', strategy_id='B'), close('12-23', '2', strategy_id='B')), page=0)
        panel.now = lambda: NOW.replace(day=24, hour=14, minute=0)
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertNotIn('今天的收盤還在整理', self.words()[0])
        self.assertIn('今天的收盤還在整理', self.words()[1])
        self.assertNotIn(ui_text('ux2.performance.gap_note'), panel.range.text())
        self.assertIn('B v1：今天的收盤還在整理', panel._day_text(date(2026, 12, 24)))
        # A holiday at 14:00 is never pending.
        panel = self.open((close('12-22', '1'), close('12-23', '2')), page=0)
        panel.now = lambda: NOW.replace(day=25, hour=14, minute=0)
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertNotIn('今天的收盤還在整理', self.words()[0])
        self.assertIn('最新收盤之後 1 個交易日沒有紀錄', self.words()[0])
        # When recording has stopped, today is not being gathered.
        panel = self.open((close('12-22', '1'), close('12-23', '2')), page=0)
        self.facade.board = replace(self.facade.board, state='STOPPED')
        panel.now = lambda: NOW.replace(day=24, hour=14, minute=0)
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertEqual(panel.status.text(), ui_text('ux2.performance.state_stopped'))
        self.assertNotIn('今天的收盤還在整理', self.words()[0])

    def test_the_local_day_of_the_engine_tells_which_local_days_are_over(self):
        panel = self.open((close('12-08', '1', source='LOCAL'), close('12-09', '2', source='LOCAL')), page=0)
        self.window.apply_state(replace(self.window.state, version=9, environment=Environment.LOCAL, trading_day='2026-12-14'))
        self.window.navigation.setCurrentRow(PAGE)
        self.settle()
        self.assertEqual(panel.source.currentData(), 'LOCAL')
        self.assertIn('最新收盤之後 2 個交易日沒有紀錄', self.words()[0])

    def named(self, *rows):
        """(strategy, version, name): what the engine calls each version."""
        first = self.window.state.strategies[0]
        strategies = tuple(replace(first, strategy_id=key, version=version, name=name) for key, version, name in rows)
        self.window.apply_state(replace(self.window.state, version=self.window.state.version + 1, strategies=strategies))
        table, combo = self.window.performance, self.panel.strategy
        cells = [table.item(row, 0).text() for row in range(table.rowCount())]
        return self.words(), cells, [combo.itemText(index) for index in range(1, combo.count())]

    def test_each_version_has_its_own_name_and_the_same_name_gets_its_code_everywhere(self):
        days = ('12-21', '12-22')
        closes = [close(when, '1', strategy_id=key, version=version) for key, version in (('A', '1'), ('A', '2'), ('B', '1')) for when in days]
        for name, rows, titles, choices in (
            ('own names', (('A', 1, '舊名'), ('A', 2, '新名'), ('B', 1, '另一個')), ['舊名 v1', '新名 v2', '另一個 v1'], {'新名', '另一個'}),
            ('one shared', (('A', 1, '舊名'), ('A', 2, '新名'), ('B', 1, '新名')), ['舊名 v1', '新名（A） v2', '新名（B） v1'], {'新名（A）', '新名（B）'}),
            (
                'shared but for blanks',
                (('A', 1, '新 名'), ('A', 2, '新 名'), ('B', 1, '新  名 ')),
                ['新 名（A） v1', '新 名（A） v2', '新 名（B） v1'],
                {'新 名（A）', '新 名（B）'},
            ),
            ('a name that is a code', (('A', 1, 'B'), ('A', 2, 'x'), ('B', 1, '')), ['B（A） v1', 'x v2', 'B（B） v1'], {'x', 'B（B）'}),
            ('unknown version', (('A', 2, '新名'), ('B', 1, '乙')), ['A v1', '新名 v2', '乙 v1'], {'新名', '乙'}),
        ):
            with self.subTest(name):
                self.open(closes)
                words, cells, items = self.named(*rows)
                self.assertEqual([text.split('｜')[0] for text in words], titles)
                self.assertEqual(cells, titles)
                self.assertEqual(set(items), choices)
                self.assertEqual([self.window.performance.item(row, 0).toolTip().splitlines()[-1] for row in range(3)], ['A', 'A', 'B'])

    def test_a_strategy_named_like_a_shadow_one_and_long_codes_stay_apart(self):
        first, second = 'a1b2c3d4e5f60718293a4b5c6d7e8f90', 'a1b2c3d4ffff0718293a4b5c6d7e8f90'
        self.open()
        self.window.apply_state(replace(self.window.state, version=9, performance=(result(first), result(second), result('A'))))
        _words, cells, _items = self.named((first, 1, '同名'), (second, 1, '同名'), ('A', 1, 'DS18'))
        self.assertEqual(cells, ['同名（a1b2c3d4e） v1', '同名（a1b2c3d4f） v1', 'DS18（A） v1'])

    def test_ordinary_strategy_codes_stay_whole_and_long_ones_avoid_every_known_code(self):
        same = '現股跨日策略'
        for name, rows, expected_cells, expected_choices in (
            (
                'strategy-12 without strategy-1 stays whole',
                (('strategy-3', 1, same), ('strategy-12', 1, same)),
                [f'{same}（strategy-3） v1', f'{same}（strategy-12） v1'],
                {f'{same}（strategy-3）', f'{same}（strategy-12）'},
            ),
            (
                'strategy-1/3/12',
                (('strategy-1', 1, 'ES10'), ('strategy-3', 1, same), ('strategy-12', 1, same)),
                ['ES10（strategy-1） v1', f'{same}（strategy-3） v1', f'{same}（strategy-12） v1'],
                {'ES10（strategy-1）', f'{same}（strategy-3）', f'{same}（strategy-12）'},
            ),
            (
                'strategy-2/10',
                (('strategy-1', 1, '甲'), ('strategy-2', 1, same), ('strategy-10', 1, same)),
                ['甲 v1', f'{same}（strategy-2） v1', f'{same}（strategy-10） v1'],
                {'甲', f'{same}（strategy-2）', f'{same}（strategy-10）'},
            ),
            (
                'strategy-1/10/11',
                (('strategy-1', 1, same), ('strategy-10', 1, same), ('strategy-11', 1, same)),
                [f'{same}（strategy-1） v1', f'{same}（strategy-10） v1', f'{same}（strategy-11） v1'],
                {f'{same}（strategy-1）', f'{same}（strategy-10）', f'{same}（strategy-11）'},
            ),
            (
                'shadow collision keeps full strategy-2',
                (('strategy-1', 9, 'x'), ('strategy-1', 10, 'y'), ('strategy-2', 1, 'DS18')),
                ['x v9', 'y v10', 'DS18（strategy-2） v1'],
                {'y', 'DS18（strategy-2）'},
            ),
        ):
            with self.subTest(name):
                closes = [close(when, '1', strategy_id=sid, version=str(ver)) for sid, ver, _ in rows for when in ('12-21', '12-22')]
                self.open(closes)
                self.window.apply_state(replace(self.window.state, version=9, performance=tuple(result(sid, ver) for sid, ver, _ in rows)))
                words, cells, items = self.named(*rows)
                self.assertEqual(len(words), len(expected_cells))
                self.assertEqual({text.split('｜')[0] for text in words}, set(expected_cells))
                self.assertEqual(cells, expected_cells)
                self.assertEqual(set(items), expected_choices)
        # Long codes (>16 chars) may be shortened, but must not match the full or shortened code of ANY known strategy.
        first = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
        second = 'b9b8b7b6b5b4b3b2b1b0a9a8a7a6a5a4'
        other_exact = 'a1b2c3d4e5f60718'
        other_long = 'a1b2c3d4e5f607182999999999999999'
        self.open()
        self.window.apply_state(replace(self.window.state, version=9, performance=(result(first), result(second), result(other_exact), result(other_long))))
        _words, cells, _items = self.named((first, 1, '同名'), (second, 1, '同名'), (other_exact, 1, '他名'), (other_long, 1, '另名'))
        self.assertEqual(cells, ['同名（a1b2c3d4e5f60718293） v1', '同名（b9b8b7b6） v1', '他名 v1', '另名 v1'])

    def test_a_long_name_is_told_in_full(self):
        self.open(GAPPED)
        long = '超長策略名稱' * 20
        self.named(('A', 1, long), ('A', 2, long), ('B', 1, '乙'))
        combo = self.panel.strategy
        index = combo.findData('A')
        self.assertEqual(combo.itemData(index, Qt.ItemDataRole.ToolTipRole), long)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.settle()
        self.assertEqual(combo.toolTip(), long)

    def test_another_account_never_shows_the_records_of_the_former(self):
        panel = self.open((*GAPPED, close('12-23', '1', source='SHADOW'), close('12-24', '2', source='SHADOW')))
        panel.source.setCurrentIndex(panel.source.findData('SHADOW'))
        panel.source.activated.emit(panel.source.currentIndex())
        self.settle()
        self.facade.error = ConnectionError('private')
        with self.assertLogs('desktop_app.features.trading.performance_panel'):
            panel.reload.click()
            self.settle()
        self.facade.error = None
        panel.chart.setFocus()
        QTest.keyClick(panel.chart, Qt.Key.Key_End)
        self.assertTrue(panel.chart.accessibleDescription())
        self.facade.held, self.facade.board = Event(), NoticeBoard('RECORDING')
        self.window.apply_state(replace(self.window.state, version=9, context_id='other', context_epoch=3, environment=Environment.LOCAL))
        self.assertEqual((panel.board, self.words(), panel.curves.lines), (None, [], ()))
        self.assertEqual((panel.status.text(), panel.source.currentData(), panel.reading.text()), ('', 'LOCAL', ui_text('ux2.performance.reading')))
        self.assertEqual(panel.chart.message, ui_text('ux2.performance.loading'))
        self.assertEqual((panel.chart.cursor_day, panel.chart.accessibleDescription()), (None, ''))
        self.facade.held.set()
        self.settle()
        self.assertEqual(panel.chart.message, ui_text('ux2.performance.accumulating').format(0))

    def test_the_words_of_the_chosen_day_follow_a_corrected_or_withdrawn_close(self):
        panel = self.open((close('12-22', '7'), close('12-23', '100'), close('12-24', '500')))
        chart = panel.chart
        chart.setFocus()
        QTest.keyClick(chart, Qt.Key.Key_End)
        for name, closes, words in (
            ('corrected', (close('12-22', '7'), close('12-23', '100'), close('12-24', '-900')), 'A v1：累積 -900 元，回撤 1,000 元'),
            ('withdrawn', (close('12-22', '7'), close('12-23', '100')), 'A v1：最新收盤之後沒有紀錄'),
        ):
            with self.subTest(name):
                self.facade.board = NoticeBoard('RECORDING', closes=closes)
                panel.refresh()
                self.settle()
                self.assertEqual(chart.accessibleDescription(), '2026/12/24\n' + words)
        self.named(('A', 1, '改名'))
        self.assertEqual(chart.accessibleDescription(), '2026/12/24\n改名 v1：最新收盤之後沒有紀錄')
        panel.now = lambda: NOW.replace(day=24)  # the day itself leaves the axis
        panel.refresh()
        self.settle()
        self.assertEqual((chart.cursor_day, chart.accessibleDescription()), (None, ''))

    def test_the_wheel_over_a_choice_without_focus_only_scrolls_the_page(self):
        panel = self.open((*GAPPED, close('12-23', '1', source='SHADOW')))
        panel.reload.setFocus()
        for combo in (panel.source, panel.strategy):
            self.assertEqual(combo.focusPolicy(), Qt.FocusPolicy.StrongFocus)  # the wheel does not take the focus either
            before, asked = combo.currentIndex(), len(self.facade.asked)
            for delta in (120, -120):
                place = QPointF(5, 5)
                event = QWheelEvent(
                    place,
                    combo.mapToGlobal(place),
                    QPoint(),
                    QPoint(0, delta),
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                    Qt.ScrollPhase.NoScrollPhase,
                    False,
                )
                QApplication.sendEvent(combo, event)
                self.assertFalse(event.isAccepted())
            self.assertEqual((combo.currentIndex(), len(self.facade.asked)), (before, asked))

    def test_the_time_of_the_data_and_a_running_query_are_told_without_moving_the_page(self):
        panel = self.open(GAPPED)
        self.assertEqual(panel.reading.text(), '資料讀取時間 12/25 10:00')
        place = panel.chart.y()
        self.facade.held, self.facade.error = Event(), ConnectionError('private')
        panel.reload.click()
        self.assertEqual(panel.reading.text(), '讀取中…（目前資料 12/25 10:00）')
        self.app.processEvents()
        self.assertEqual((panel.chart.y(), panel.chart.message), (place, ''))
        self.facade.held.set()
        with self.assertLogs('desktop_app.features.trading.performance_panel'):
            self.settle()
        self.assertEqual(panel.reading.text(), '資料讀取時間 12/25 10:00')
        self.facade.error, self.facade.held = None, None
        panel.now = lambda: NOW.replace(hour=11)
        panel.reload.click()
        self.settle()
        self.assertEqual(panel.reading.text(), '資料讀取時間 12/25 11:00')

    def test_sources_are_shown_one_at_a_time_and_named(self):
        closes = (*GAPPED, close('12-23', '9', source='SHADOW', strategy_id='DS18'), close('12-24', '-9', source='SHADOW', strategy_id='DS18'))
        panel = self.open(closes)
        self.assertEqual(panel.source.currentData(), 'BROKER_SIMULATION')
        self.assertEqual(panel.source_note.text(), ui_text('ux2.performance.note_broker_simulation'))
        self.assertEqual([line.strategy_id for line in panel.curves.lines], ['A'])
        self.assertIn('尚無紀錄', panel.source.itemText(panel.source.findData('LOCAL')))
        panel.source.setFocus()
        QTest.keyClick(panel.source, Qt.Key.Key_Home)  # the keyboard alone reaches the other one
        self.settle()
        self.assertEqual(panel.source.currentData(), 'SHADOW')
        self.assertEqual([line.strategy_id for line in panel.curves.lines], ['DS18'])
        self.assertEqual(panel.source_note.text(), ui_text('ux2.performance.note_shadow'))
        self.window.apply_state(replace(self.window.state, version=9))
        self.assertEqual(panel.source.currentData(), 'SHADOW')

    def test_the_filter_reaches_the_curves_and_the_table(self):
        panel = self.open(
            (*GAPPED, close('12-23', '1', strategy_id='B'), close('12-24', '2', strategy_id='B'), close('12-24', '3', source='SHADOW', strategy_id='S'))
        )
        table = self.window.performance

        def pick(strategy_id):
            panel.strategy.setCurrentIndex(panel.strategy.findData(strategy_id))
            panel.strategy.activated.emit(panel.strategy.currentIndex())
            self.settle()

        table.selectRow(0)
        pick('B')
        self.assertEqual([line.strategy_id for line in panel.curves.lines], ['B'])
        self.assertEqual([table.isRowHidden(row) for row in range(3)], [True, True, False])
        self.assertEqual(table.selectedItems(), [])
        self.window.apply_state(replace(self.window.state, version=9))
        self.assertEqual([table.isRowHidden(row) for row in range(3)], [True, True, False])
        pick('S')
        self.assertEqual(panel.chart.message, ui_text('ux2.performance.strategy_absent'))
        self.assertEqual((self.window.performance_empty.isHidden(), self.window.performance_empty.text()), (False, ui_text('ux2.performance.table_filtered')))
        pick('')
        self.assertFalse(any(table.isRowHidden(row) for row in range(3)))
        self.assertTrue(self.window.performance_empty.isHidden())

    # ---- The chart.

    def test_the_chart_draws_every_shape_of_record_in_both_themes(self):
        for name, closes in (
            ('one version', GAPPED),
            ('only losses', (close('12-22', '-5'), close('12-23', '-9'))),
            ('always zero', (close('12-22', '0'), close('12-23', '0'))),
            ('two versions', (*GAPPED, close('12-23', '4', version='2'), close('12-24', '5', version='2'))),
        ):
            for theme in ('light', 'dark'):
                with self.subTest(name, theme=theme):
                    panel = self.open(closes)
                    self.window.setProperty('appearanceTheme', theme)
                    apply_theme(self.window)
                    image = panel.chart.grab().toImage()
                    area = panel.chart.areas()[0]
                    drawn = panel.chart.pen(panel.curves.lines[0]).color().name()
                    colours = {image.pixelColor(x, y).name() for x in range(int(area.left()), int(area.right())) for y in range(image.height())}
                    self.assertIn(drawn, colours)

    def test_a_missing_day_is_marked_and_nothing_is_drawn_across_it(self):
        panel = self.open((close('12-21', '1000'), close('12-23', '1000'), close('12-24', '1000')))
        chart = panel.chart
        chart.setStyleSheet('qproperty-mutedColour:#00ff00; qproperty-line1:#ff0000;')
        chart.style().unpolish(chart)
        chart.style().polish(chart)
        image, area = chart.grab().toImage(), chart.areas()[0]

        def colours(index):
            middle = chart.x_of(area, index)
            return {image.pixelColor(x, y).name() for x in range(int(middle - 5), int(middle + 5)) for y in range(int(area.top()), int(area.bottom()))}

        self.assertEqual(['#ff0000' in colours(index) for index in (0, 0.5, 1, 1.5, 2, 2.5, 3)], [True, False, False, False, True, True, True])
        self.assertEqual(['#00ff00' in colours(index) for index in range(4)], [False, True, False, False])

    def test_colours_come_from_the_theme_and_follow_it(self):
        panel = self.open(GAPPED)
        _apply_trading_page_theme(self.window)
        for theme in ('light', 'dark', 'light'):
            self.window.setProperty('appearanceTheme', theme)
            apply_theme(self.window)
            colours = CHART_COLORS[theme]
            self.assertEqual(panel.chart.property('textColour'), QColor(colours['text']))
            self.assertEqual([panel.chart.property(f'line{index + 1}') for index in range(5)], [QColor(value) for value in colours['overlay']])

    def test_ticks_are_round_and_cover_the_range(self):
        for low, high in ((0, 0), (0, 0.4), (-3, 0), (-1234, 56789), (0, 1_000_000), (-7, 7)):
            with self.subTest(low=low, high=high):
                values = ticks(low, high)
                self.assertTrue(values[0] <= low and values[-1] >= high and 2 <= len(values) <= 7, values)
                self.assertEqual(len({format(value, ',.0f') for value in values}), len(values))

    def test_keyboard_reads_the_days_and_an_update_keeps_the_place(self):
        panel = self.open(GAPPED)
        chart = panel.chart
        chart.setFocus()
        for key, expected in (
            (Qt.Key.Key_Left, '12-24'),
            (Qt.Key.Key_Left, '12-23'),
            (Qt.Key.Key_Left, '12-22'),
            (Qt.Key.Key_Home, '12-21'),
            (Qt.Key.Key_Left, '12-21'),
            (Qt.Key.Key_End, '12-24'),
            (Qt.Key.Key_Left, '12-23'),
        ):
            QTest.keyClick(chart, key)
            self.assertEqual(chart.cursor_day, date.fromisoformat('2026-' + expected))
            self.assertEqual(chart.accessibleDescription(), panel._day_text(chart.cursor_day))
        self.window.apply_state(replace(self.window.state, version=9))
        panel.reload.click()
        self.settle()
        self.assertEqual(chart.cursor_day, date(2026, 12, 23))

    def test_the_pointer_reads_the_day_below_it(self):
        chart = self.open(GAPPED).chart
        area = chart.areas()[0]
        for index in range(4):
            place = QPointF(chart.x_of(area, index), area.center().y())
            chart.mouseMoveEvent(
                QMouseEvent(
                    QEvent.Type.MouseMove, place, chart.mapToGlobal(place), Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
                )
            )
            self.assertEqual(chart.cursor_day, chart.curves.slots[index])

    # ---- The table and the page.

    def test_six_columns_by_default_the_others_by_choice(self):
        saved = []
        self.open(save_performance_columns=saved.append)
        table = self.window.performance
        shown = [table.horizontalHeaderItem(column).text() for column in range(table.columnCount()) if not table.isColumnHidden(column)]
        keys = ('v2.strategy_version', 'v2.net_pnl', 'v2.unrealized', 'v2.costs', 'm2t.recorded_drawdown', 'ux2.performance.trades')
        self.assertEqual(shown, [ui_text(key) for key in keys])
        self.window.performance_columns.actions[1].trigger()
        self.assertEqual(saved, [(0, 1, 4, 5, 6, 8, 12)])
        self.assertFalse(table.isColumnHidden(1))
        self.open(performance_columns=[0, 3])
        self.assertEqual([column for column in range(13) if not self.window.performance.isColumnHidden(column)], [0, 3])

    def test_figures_stay_those_of_the_engine_and_unknown_is_a_word(self):
        self.open()
        table = self.window.performance
        self.assertEqual([table.item(0, column).text() for column in (4, 5, 6, 8)], ['-1234.5', '20', '71', '1300'])
        option = QStyleOptionViewItem()
        table.itemDelegateForColumn(4).initStyleOption(option, table.model().index(0, 4))
        self.assertEqual(option.text, '-1,234.5')
        self.assertEqual([table.item(row, 12).text() for row in range(3)], [ui_text('ux2.performance.unknown')] * 3)
        self.window.apply_state(replace(self.window.state, version=9, performance=(result('A', net_pnl=None, unrealized_pnl=None, drawdown=None),)))
        for column in (4, 5, 8):
            self.assertEqual(table.item(0, column).text(), ui_text('ux2.performance.unknown'))
            self.assertTrue(table.item(0, column).toolTip())
        self.assertIn(ui_text('v2.broker_sim'), self.window.performance_title.text())
        self.assertIn(ui_text('ux2.performance.drawdown_hint'), table.horizontalHeaderItem(8).toolTip())

    def test_updates_keep_scroll_selection_and_focus(self):
        panel = self.open(GAPPED)
        self.window.resize(900, 480)
        self.app.processEvents()
        table, bar = self.window.performance, self.window.pages.widget(PAGE).verticalScrollBar()
        table.setFocus()
        table.selectRow(1)
        bar.setValue(bar.maximum())
        panel.legend_rows[0].words.setSelection(0, 3)
        place, cell = bar.value(), table.item(1, 4)
        self.assertGreater(place, 0)
        for version in range(10, 14):
            self.window.apply_state(
                replace(self.window.state, version=version, performance=(result('A'), result('A', 2, net_pnl=Decimal(version)), result('B')))
            )
            self.app.processEvents()
        panel.refresh()
        self.settle()
        self.assertEqual((bar.value(), table.currentRow(), table.item(1, 4), table.hasFocus()), (place, 1, cell, True))
        self.assertEqual(panel.legend_rows[0].words.selectedText(), 'A v')

    def test_every_control_has_a_name_and_tab_follows_the_screen(self):
        panel = self.open(GAPPED)
        expected = [*panel.period_buttons.values(), panel.source, panel.strategy, panel.reload, panel.chart]
        self.assertTrue(all(widget.accessibleName() for widget in expected))
        widget, seen = expected[0], []
        while len(seen) < 60:
            if widget in expected or widget in (self.window.performance_columns.button, self.window.performance, self.window.legacy_backtest_button):
                seen.append(widget)
            widget = widget.nextInFocusChain()
            if widget is expected[0]:
                break
        self.assertEqual(seen, [*expected, self.window.performance_columns.button, self.window.performance, self.window.legacy_backtest_button])

    def test_the_two_research_entries_stay_and_nothing_here_sends_a_command(self):
        panel, routes = self.open(GAPPED), []
        self.window.legacy_requested.connect(routes.append)
        self.window.legacy_backtest_button.click()
        self.window.legacy_compare_button.click()
        for control in (*panel.period_buttons.values(), panel.reload):
            control.click()
            self.settle()
        self.assertEqual(routes, ['backtest', 'compare'])
        self.assertEqual(self.facade.commands, [])

    def test_the_page_fits_the_smallest_window_without_a_sideways_scroll(self):
        self.open(GAPPED)
        for width, height in ((1366, 768), (911, 512), (600, 480)):
            self.window.resize(width, height)
            self.app.processEvents()
            page = self.window.pages.widget(PAGE)
            with self.subTest(width=width):
                self.assertEqual(page.horizontalScrollBar().maximum(), 0)
                chart = self.panel.chart
                self.assertLessEqual(chart.mapTo(page.widget(), QPoint(chart.width(), 0)).x(), page.viewport().width())


if __name__ == '__main__':
    unittest.main()
