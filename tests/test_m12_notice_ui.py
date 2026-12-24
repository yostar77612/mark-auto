"""M12-B on the desktop: words for every code, when Windows is told, a silent engine, the list and the daily summary.

No test sends a real Windows notification, connects a broker or starts an engine.
"""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product
import os
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QCheckBox, QSystemTrayIcon, QVBoxLayout, QWidget

from desktop_app.features.trading import TradingWindow, notice_ui
from desktop_app.features.trading.notice_feed import (
    ACTION_PAGES,
    ENGINE_SILENT,
    EngineWatch,
    Toast,
    ToastRules,
    action_text,
    entry_text,
    level_text,
    ordered,
    position_text,
    reason_of,
    subject_text,
    what_text,
    words,
)
from desktop_app.features.trading.notice_summary import differences_text, faults_text, money_text, strategy_name, tomorrow_text
from desktop_app.features.trading.notice_ui import NoticeDesk
from desktop_app.features.trading.notification_settings import add_notification_settings
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.notice_contracts import DailySummaryView, NoticeBoard, NoticeView, SummaryFault, SummaryStrategy
from quantlab.trading.domain.notices import KINDS
from quantlab.trading.runtime.notices import STAGES
from tests import test_trading_ui as support

LEVELS = ('URGENT', 'WARNING', 'INFO')
POSITIONS = ('YES', 'NO', 'UNKNOWN')
STATES = ('WAITING', 'RECORDING', 'UNSAVED', 'STOPPED', 'OFFLINE')
REASONS = ('journal_failed', 'notice_store_damaged', 'notice_thread_stopped')
CODES = (*KINDS, ENGINE_SILENT)
START = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)  # 09:00 in Taipei
MINUTE = timedelta(minutes=1)
DAY = date(2026, 12, 24)


def notice(code='MARKET_INTERRUPTED', *, identity='', level='', at=START, notified=None, ended=None, position='UNKNOWN', **values) -> NoticeView:
    kind = KINDS.get(code)
    values.setdefault('action_code', kind.action if kind else 'RESTART_AND_RECONCILE')
    return NoticeView(
        identity or f'{code}:{at.isoformat()}',
        level or (kind.level if kind else 'URGENT'),
        code,
        at,
        notified or at,
        ended,
        position,
        **values,
    )


class WordTests(unittest.TestCase):
    def assert_known(self, text, code):
        self.assertNotIn(text, (ui_text('noticeui.unknown_code'), ui_text('watch.unknown'), ''), code)
        self.assertNotIn(code, text)

    def test_every_code_level_position_action_state_reason_and_task_has_words(self):
        for code in CODES:
            with self.subTest(code=code):
                self.assert_known(what_text(notice(code)), code)
        for code in {kind.action for kind in KINDS.values()} | {'RESTART_AND_RECONCILE'}:
            with self.subTest(action=code):
                self.assert_known(action_text(code), code)
                self.assertEqual(code in ACTION_PAGES, code != 'NOTHING', 'every action but "nothing" opens a page')
        for level in LEVELS:
            self.assert_known(level_text(level), level)
        for position in POSITIONS:
            self.assertEqual(position_text(notice(position=position)), ui_text('notice.position.' + position))
        for state, reason in product(STATES, REASONS):
            self.assert_known(words('notice.state.', state), state)
            self.assert_known(words('notice.reason.', reason), reason)
        for stage in sorted(set(STAGES.values()) - {'BACKUP'}):  # a failed backup has its own notice
            with self.subTest(stage=stage):
                self.assert_known(subject_text('BACKGROUND_FAULT', stage), stage)

    def test_entries_of_every_level_position_and_code_say_the_three_things_and_the_times(self):
        for code, level, position, ended in product(CODES, LEVELS, POSITIONS, (None, START + MINUTE)):
            row = notice(code, level=level, position=position, ended=ended)
            text = entry_text(row)
            with self.subTest(code=code, level=level, position=position, ended=ended):
                for part in (what_text(row), position_text(row), action_text(row.action_code), level_text(level), '12/24 09:00'):
                    self.assertIn(part, text)
                self.assertNotIn('None', text)

    def test_unknown_values_read_as_unknown_never_as_normal(self):
        row = notice('NEW_TROUBLE', level='SEVERE', position='MAYBE', action_code='NEW_ACTION', detail_code='new_code')
        self.assertEqual(what_text(row), ui_text('noticeui.unknown_code'))
        self.assertEqual(position_text(row), ui_text('notice.position.UNKNOWN'))
        self.assertEqual(action_text('NEW_ACTION'), ui_text('noticeui.unknown_code'))
        self.assertEqual(level_text('SEVERE'), ui_text('watch.unknown'))
        self.assertEqual(reason_of(row), ui_text('shadow.unknown_reason'))
        for hidden in ('NEW_TROUBLE', 'NEW_ACTION', 'new_code', 'SEVERE', 'MAYBE'):
            self.assertNotIn(hidden, entry_text(row))

    def test_reasons_and_subjects_are_shown_without_codes(self):
        self.assertEqual(reason_of(notice()), '')
        self.assertEqual(reason_of(notice(detail_code='journal_failed', detail='說明')), '說明')
        self.assertEqual(reason_of(notice('SHADOW_STOPPED', detail_code='shadow_failed')), ui_text('shadow.reason_shadow_failed'))
        self.assertEqual(subject_text('EXIT_UNSENT', 'TAIFEX:TMF:202612'), 'TMF 202612')
        self.assertEqual(subject_text('SIMULATED_ENTRY', '策略甲 TWSE:2330'), '策略甲 2330')
        self.assertEqual(subject_text('SUMMARY_READY', '2026-12-24'), '2026/12/24')
        self.assertEqual(subject_text('EXIT_UNSENT', ''), '')

    def test_lasting_ones_come_first_the_urgent_before_the_others_and_a_later_group_wins(self):
        warning = notice('MARKET_INTERRUPTED', at=START + 2 * MINUTE)
        urgent = notice('ORDER_UNKNOWN', at=START)
        info = notice('SHADOW_ENTRY', at=START + 3 * MINUTE, ended=START + 3 * MINUTE)
        over = notice('LEDGER_FAILED', at=START + 4 * MINUTE, ended=START + 5 * MINUTE)
        self.assertEqual(ordered((over, info, warning), (urgent,)), (urgent, warning, over, info))
        newer = replace(urgent, ended_at=START + MINUTE)
        self.assertEqual(ordered((urgent,), (newer,)), (newer,))


class ToastRuleTests(unittest.TestCase):
    def test_each_code_and_level_is_told_once_again_on_each_repeat_and_once_when_over(self):
        for code, level in product(CODES, LEVELS):
            with self.subTest(code=code, level=level):
                rules = ToastRules(START)
                first = notice(code, level=level)
                told = 0 if level == 'INFO' else 1
                self.assertEqual(len(rules.take((first,))), told)
                self.assertEqual(rules.take((first,)), ())  # the same answer again
                repeated = replace(first, notified_at=START + 10 * MINUTE)
                self.assertEqual(len(rules.take((repeated,))), told)
                over = replace(repeated, ended_at=START + 11 * MINUTE)
                recovered = rules.take((over,))
                expected = 0 if level == 'INFO' or code == 'STRATEGY_DISABLED' else 1
                self.assertEqual(len(recovered), expected)
                if recovered:
                    self.assertIn(ui_text('notice.recovered').format(what_text(first)), recovered[0].body)
                self.assertEqual(rules.take((over,)), ())

    def test_the_three_sentences_and_nothing_private(self):
        row = notice('EXIT_UNKNOWN', position='UNKNOWN', subject='sim-account-1234', detail_code='x', detail='token abc')
        (toast,) = ToastRules(START).take((row,))
        self.assertEqual(toast.body.split('\n'), [what_text(row), position_text(row), action_text(row.action_code)])
        self.assertIn(ui_text('notice.level.URGENT'), toast.title)
        self.assertTrue(toast.urgent)
        for private in ('sim-account-1234', 'token abc'):
            self.assertNotIn(private, toast.title + toast.body)

    def test_superseded_and_disabled_strategies_never_recover(self):
        rules = ToastRules(START)
        replaced = notice('EXIT_UNSENT', ended=START + MINUTE, superseded=True)
        self.assertEqual(rules.take((replaced,)), ())
        disabled = notice('STRATEGY_DISABLED', ended=START)  # an event: it is over from its first moment
        (toast,) = rules.take((disabled,))
        self.assertIn(ui_text('notice.what.STRATEGY_DISABLED'), toast.body)
        self.assertNotIn(ui_text('notice.recovered').format(''), toast.body)

    def test_what_was_told_before_the_desktop_started_is_not_told_again(self):
        hour = timedelta(hours=1)
        rules = ToastRules(START)
        old = notice('ORDER_UNKNOWN', at=START - hour)
        finished = notice('LEDGER_FAILED', at=START - hour, ended=START - hour + MINUTE)
        self.assertEqual(rules.take((old, finished)), ())
        self.assertEqual(rules.take((old, finished)), ())
        self.assertEqual(len(rules.take((replace(old, notified_at=START + MINUTE),))), 1)  # the next repeat
        recovering = notice('MARKET_INTERRUPTED', at=START - hour)
        rules.take((recovering,))
        self.assertEqual(len(rules.take((replace(recovering, ended_at=START + MINUTE),))), 1)  # it recovered just now
        just_before = notice('BACKUP_FAILED', at=START - timedelta(seconds=5))  # told while the window was being built
        self.assertEqual(len(rules.take((just_before,))), 1)

    def test_urgent_ones_go_first(self):
        rows = (notice('MARKET_INTERRUPTED'), notice('ORDER_UNKNOWN', at=START + MINUTE))
        self.assertEqual([toast.urgent for toast in ToastRules(START).take(rows)], [True, False])


class EngineWatchTests(unittest.TestCase):
    """Steps of (second, what): ask, fail, answer, pause, closed, check."""

    CASES = (
        ('two quick failures, then fifteen seconds', ((0, 'ask'), (0, 'fail'), (3, 'ask'), (3, 'fail'), (14, 'check')), False),
        ('failures for fifteen seconds', ((0, 'ask'), (0, 'fail'), (3, 'ask'), (3, 'fail'), (15, 'check')), True),
        ('one request without an answer', ((0, 'ask'), (14, 'check')), False),
        ('one request without an answer for long', ((0, 'ask'), (15, 'check')), True),
        ('a timeout and the next one on its way', ((0, 'ask'), (10, 'fail'), (13, 'ask'), (16, 'check')), True),
        ('one failure and nothing asked since', ((0, 'ask'), (0, 'fail'), (60, 'check')), False),
        ('answered in between', ((0, 'ask'), (0, 'fail'), (9, 'ask'), (9, 'answer'), (12, 'ask'), (20, 'check')), False),
        ('a change the owner asked for', ((0, 'ask'), (5, 'pause'), (30, 'check')), False),
        ('the engine closed by the owner', ((0, 'ask'), (5, 'closed'), (30, 'check')), False),
    )

    @staticmethod
    def run_steps(watch, steps):
        for second, step in steps:
            wall = START + timedelta(seconds=second)
            if step == 'ask':
                watch.asked(float(second))
            elif step == 'fail':
                watch.failed()
            elif step == 'answer':
                watch.answered(wall)
            elif step == 'pause':
                watch.pause()
            elif step == 'closed':
                watch.closed(wall)
            else:
                watch.check(float(second), wall)

    def test_table(self):
        for name, steps, silent in self.CASES:
            with self.subTest(name):
                watch = EngineWatch()
                self.run_steps(watch, steps)
                self.assertEqual(watch.notice is not None, silent)

    def test_silent_then_repeated_then_recovered(self):
        watch, rules = EngineWatch(), ToastRules(START)
        self.run_steps(watch, ((0, 'ask'), (15, 'check')))
        (row,) = watch.notices()
        self.assertEqual((row.level, row.code, row.position, row.action_code), ('URGENT', ENGINE_SILENT, 'UNKNOWN', 'RESTART_AND_RECONCILE'))
        self.assertEqual(row.started_at, START)
        self.assertEqual(len(rules.take(watch.notices())), 1)
        self.run_steps(watch, ((300, 'check'),))
        self.assertEqual(rules.take(watch.notices()), ())
        self.run_steps(watch, ((615, 'check'),))
        self.assertEqual(len(rules.take(watch.notices())), 1)  # still silent ten minutes later
        self.run_steps(watch, ((700, 'answer'),))
        (recovered,) = rules.take(watch.notices())
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.ENGINE_SILENT')), recovered.body)
        self.assertIn(ui_text('noticeui.silent_over'), recovered.body)

    def test_closing_the_engine_ends_the_notice_without_a_recovery(self):
        watch, rules = EngineWatch(), ToastRules(START)
        self.run_steps(watch, ((0, 'ask'), (15, 'check')))
        rules.take(watch.notices())
        self.run_steps(watch, ((20, 'closed'),))
        self.assertIsNone(watch.notice)
        self.assertEqual(rules.take(watch.notices()), ())


def summary(day=DAY, *, complete=True, strategies=None, differences=(), faults=(), unobserved=(), tomorrow=(), created=None):
    if strategies is None:
        strategies = (SummaryStrategy('DS18', Decimal('1200'), Decimal('-350.4'), Decimal('0')), SummaryStrategy('ES10'))
    created = created or datetime(day.year, day.month, day.day, 6, 0, tzinfo=timezone.utc)
    return DailySummaryView(day, complete, created, strategies, differences, faults, unobserved, tomorrow)


class SummaryTextTests(unittest.TestCase):
    def test_unknown_money_is_unknown_and_zero_is_zero(self):
        for value, expected in ((None, ui_text('watch.unknown')), (Decimal('0'), '0'), (Decimal('-0.4'), '0'), (Decimal('1200'), '+1,200')):
            with self.subTest(value=value):
                text = money_text(value)
                self.assertEqual(text, expected if value is None else ui_text('shadow.money_value').format(expected))

    def test_strategy_names(self):
        self.assertEqual(strategy_name('DS18', {}), 'DS18')
        self.assertEqual(strategy_name('s-1', {'s-1': '我的策略'}), '我的策略')
        self.assertEqual(strategy_name('s-2', {}), ui_text('noticeui.strategy_other'))

    def test_tomorrow_nothing_is_not_said_for_a_summary_made_up_later(self):
        self.assertIn(ui_text('notice.action.PREPARE_AND_RESUME'), tomorrow_text(summary(tomorrow=('PREPARE_AND_RESUME', 'NOTHING'))))
        self.assertEqual(tomorrow_text(summary()), ui_text('noticeui.tomorrow_none'))
        late = summary(created=datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc))
        self.assertEqual(tomorrow_text(late), ui_text('noticeui.tomorrow_unknown'))

    def test_differences_and_faults_of_incomplete_data_are_not_reported_as_none(self):
        self.assertEqual(differences_text(summary(), {}), ui_text('noticeui.no_differences'))
        self.assertEqual(differences_text(summary(complete=False), {}), ui_text('noticeui.differences_unknown'))
        counted = differences_text(summary(differences=(('DS18', 'MISSED'), ('DS18', 'MISSED'), ('ES10', 'NEW'))), {})
        self.assertIn(ui_text('shadow.result_missed') + ' ×2', counted)
        self.assertIn(ui_text('watch.unknown'), counted)
        self.assertEqual(faults_text(summary(), False), ui_text('noticeui.no_faults'))
        self.assertEqual(faults_text(summary(), True), ui_text('noticeui.faults_unsure'))
        faults = (SummaryFault('MARKET_INTERRUPTED', START, 300), SummaryFault('BACKGROUND_FAULT', START, None, 'MARKET'), SummaryFault('X', START, 5))
        text = faults_text(summary(faults=faults), False)
        for part in (ui_text('noticeui.minutes').format(5), ui_text('noticeui.not_ended'), ui_text('noticeui.under_minute'), ui_text('notice.task.MARKET')):
            self.assertIn(part, text)


class Facade(support.RecordingFacade):
    def __init__(self):
        super().__init__()
        self.queries = []
        self.broken = False
        self.board_state = 'RECORDING'
        self.board_code = ''
        self.current: tuple[NoticeView, ...] = ()
        self.older: tuple[NoticeView, ...] = ()
        self.summaries: dict[date, DailySummaryView] = {}
        self.unobserved = ()

    def notices(self, query):
        self.queries.append(query)
        if self.broken:
            raise ConnectionError('private detail')
        board = NoticeBoard(self.board_state, self.board_code, checked_at=START, unobserved=self.unobserved)
        if query.kind == 'CURRENT':
            return replace(board, notices=self.current)
        if query.kind == 'HISTORY':
            return replace(board, notices=(*self.current, *self.older))
        dates = tuple(sorted(self.summaries, reverse=True))
        day = query.trade_date or (dates[0] if dates else None)
        return replace(board, summary=self.summaries.get(day), summary_dates=dates)


class Toaster:
    def __init__(self):
        self.sent, self.works, self.closed = [], True, False

    def send(self, toast):
        if isinstance(self.works, Exception):
            raise self.works
        if self.works:
            self.sent.append(toast)
        return self.works

    def close(self):
        self.closed = True


class DeskCase(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    drain = support.TradingUiTests.drain
    facade_type = Facade

    def setUp(self):
        with patch.object(support, 'RecordingFacade', self.facade_type):
            support.TradingUiTests.setUp(self)
        self.seconds = 0.0
        self.desk: NoticeDesk = self.window.notice_desk
        self.desk.timer.stop()
        self.desk.clock = lambda: self.seconds
        self.desk.now = lambda: START + timedelta(seconds=self.seconds)
        self.desk.rules = ToastRules(START)
        self.toaster = self.desk.toaster = Toaster()

    tearDown = support.TradingUiTests.tearDown

    def pump(self):
        deadline = monotonic() + 3
        while self.desk._busy and monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(5)
        self.assertFalse(self.desk._busy, 'the notice query was not answered')
        self.app.processEvents()

    def step(self, seconds=30.0):
        """That much later: one tick of the timer and its answers."""
        self.seconds += seconds
        self.desk.tick()
        self.pump()

    def click(self, control):
        self.assertTrue(control.isVisible(), control.objectName())
        self.assertTrue(control.isEnabled(), control.objectName())
        at = QPoint(12, control.height() // 2) if isinstance(control, QCheckBox) else QPoint()  # a check box answers on its box and words
        QTest.mouseClick(control, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
        self.app.processEvents()

    def texts(self):
        listed = self.desk.dialog.list
        return [listed.item(row).text() for row in range(listed.count())]


class DeskTests(DeskCase):
    def test_both_entries_open_the_list_with_a_real_click_and_so_does_the_windows_notification(self):
        self.assertFalse(self.desk.badge.isVisible())
        self.click(self.window.notice_entry)
        self.assertTrue(self.desk.dialog.isVisible())
        self.desk.dialog.close()
        self.facade.current = (notice('ORDER_UNKNOWN', position='UNKNOWN'), notice('MARKET_INTERRUPTED'))
        self.step()
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))
        self.assertEqual(self.desk.badge.accessibleName(), ui_text('noticeui.badge_name').format(1, 1))
        self.assertEqual(self.window.notice_entry.text(), ui_text('noticeui.entry_count').format(2))
        for page in range(6):  # the badge is reachable from every page
            self.window.navigation.setCurrentRow(page)
            self.app.processEvents()
            self.click(self.desk.badge)
            self.assertTrue(self.desk.dialog.isVisible())
            self.desk.dialog.close()
        self.desk.open()  # what a click on the Windows notification calls
        self.app.processEvents()
        self.assertEqual(len(self.texts()), 2)
        self.assertIn(ui_text('notice.what.ORDER_UNKNOWN'), self.texts()[0])

    def test_only_urgent_and_warning_go_to_windows_one_at_a_time_and_also_when_minimized(self):
        self.window.showMinimized()
        self.facade.current = (notice('MARKET_INTERRUPTED'), notice('ORDER_UNKNOWN'), notice('SHADOW_ENTRY', ended=START))
        self.step(1)
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [True])
        self.step(1)
        self.assertEqual(len(self.toaster.sent), 1)  # Windows shows one at a time
        self.step(5)
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [True, False])
        self.step(60)
        self.assertEqual(len(self.toaster.sent), 2)

    def test_a_windows_notification_that_fails_is_shown_in_the_program_and_nothing_else_changes(self):
        for works in (False, RuntimeError('no tray')):
            with self.subTest(works=works):
                self.toaster.works = works
                self.desk.send_failed = False
                self.facade.current = (notice('ORDER_UNKNOWN', identity=str(works)),)
                self.step()
                self.assertTrue(self.desk.send_failed)
                self.assertEqual(self.window.feedback_bar.message.text(), ui_text('noticeui.send_failed'))
                self.desk.open()
                self.assertIn(ui_text('noticeui.send_failed'), self.desk.dialog.problems.text())
                self.assertEqual(len(self.texts()), 1)
                self.desk.dialog.close()
        self.toaster.works = True
        self.facade.current = (notice('LEDGER_FAILED'),)
        self.step()
        self.assertFalse(self.desk.send_failed)

    def test_an_empty_list_says_nothing_is_there_only_while_notices_are_recorded(self):
        self.desk.open()
        self.assertEqual(self.desk.dialog.empty.text(), ui_text('noticeui.unknown_yet'))  # before the first answer
        for state, code in (('WAITING', ''), ('RECORDING', ''), ('UNSAVED', 'journal_failed'), ('STOPPED', 'notice_thread_stopped'), ('OFFLINE', '')):
            with self.subTest(state=state):
                self.facade.board_state, self.facade.board_code = state, code
                self.step()
                shown = self.desk.dialog.state.text()
                self.assertIn(ui_text('notice.state.' + state), shown)
                if code:
                    self.assertIn(ui_text('notice.reason.' + code), shown)
                self.assertEqual(self.desk.dialog.empty.text(), ui_text('noticeui.empty' if state == 'RECORDING' else 'noticeui.unknown_yet'))
                badge = {'STOPPED': 'noticeui.badge_off', 'OFFLINE': 'noticeui.badge_off', 'UNSAVED': 'noticeui.badge_problem'}.get(state)
                self.assertEqual(self.desk.badge.isVisible(), badge is not None)
                if badge:
                    self.assertEqual(self.desk.badge.text(), ui_text(badge))

    def test_unobserved_sessions_are_listed(self):
        self.facade.unobserved = ((START, START + 30 * MINUTE),)
        self.step()
        self.desk.open()
        self.assertIn('12/24 09:00', self.desk.dialog.problems.text())

    def test_history_is_read_only_while_asked_for_and_shown_below_what_lasts(self):
        self.facade.current = (notice('MARKET_INTERRUPTED'),)
        self.facade.older = (notice('ORDER_UNKNOWN', at=START - timedelta(days=80), ended=START - timedelta(days=80) + MINUTE),)
        self.step()
        self.desk.open()
        self.assertNotIn('HISTORY', [query.kind for query in self.facade.queries])
        self.click(self.desk.dialog.history)
        self.step()
        self.assertEqual(len(self.texts()), 2)
        self.assertIn(ui_text('notice.what.MARKET_INTERRUPTED'), self.texts()[0])

    def test_selection_scroll_position_and_focus_stay_while_the_list_is_read_again(self):
        self.facade.current = tuple(notice('ORDER_UNKNOWN', identity=f'n{index}', at=START - index * MINUTE) for index in range(20))
        self.step()
        self.desk.open()
        self.app.processEvents()
        listed = self.desk.dialog.list
        listed.setCurrentRow(8)
        listed.scrollToItem(listed.item(8), listed.ScrollHint.PositionAtTop)
        listed.setFocus()
        self.app.processEvents()
        position = listed.verticalScrollBar().value()
        top = listed.visualItemRect(listed.item(8)).top()
        self.assertGreater(position, 0)
        for _ in range(3):
            self.step(3)
        self.assertEqual((listed.chosen(), listed.verticalScrollBar().value()), ('n8', position))
        self.facade.current = (notice('LEDGER_FAILED', identity='new', at=START + MINUTE), *self.facade.current)
        self.step(3)
        self.assertEqual(listed.chosen(), 'n8')
        row = next(index for index in range(listed.count()) if listed.item(index).data(Qt.ItemDataRole.UserRole) == 'n8')
        self.assertLessEqual(abs(listed.visualItemRect(listed.item(row)).top() - top), 2)
        self.assertIs(self.app.focusWidget(), listed)

    def test_the_only_action_is_opening_the_page_and_nothing_is_sent_to_the_engine(self):
        for code, kind in KINDS.items():
            with self.subTest(code=code):
                self.facade.current = (notice(code, identity=code),)
                self.step()
                self.window.navigation.setCurrentRow(2)
                self.desk.open()
                self.app.processEvents()
                page = ACTION_PAGES.get(kind.action)
                if page is None:
                    self.assertFalse(self.desk.dialog.open_page.isEnabled())
                    self.assertEqual(self.desk.dialog.open_page.toolTip(), ui_text('noticeui.open_page_none'))
                    self.desk.dialog.close()
                    continue
                self.click(self.desk.dialog.open_page)
                self.assertEqual(self.window.navigation.currentRow(), page)
                self.assertEqual(self.window.pages.currentIndex(), page)
                self.assertFalse(self.desk.dialog.isVisible())
        self.assertEqual(self.facade.commands, [])

    def test_the_list_works_from_the_keyboard(self):
        self.facade.current = (notice('RECONCILE_INTERRUPTED'),)
        self.step()
        self.window.notice_entry.setFocus()
        QTest.keyClick(self.window.notice_entry, Qt.Key.Key_Space)
        self.app.processEvents()
        listed = self.desk.dialog.list
        self.assertTrue(self.desk.dialog.isVisible())
        QTest.keyClick(listed, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(self.window.navigation.currentRow(), ACTION_PAGES['CHECK_BROKER_POSITION'])
        for control in (self.desk.dialog.history, listed, self.desk.dialog.open_page, self.desk.dialog.close_button, self.desk.badge):
            self.assertTrue(control.accessibleName() or control is self.desk.badge, control.objectName())

    def test_an_engine_that_does_not_answer_is_told_after_fifteen_seconds_and_again_when_it_is_back(self):
        self.step(1)
        self.facade.broken = True
        for _ in range(4):
            self.step(3)
        self.assertEqual(self.toaster.sent, [])
        self.step(3)
        self.step(3)
        (toast,) = self.toaster.sent
        self.assertIn(ui_text('notice.what.ENGINE_SILENT'), toast.body)
        self.assertNotIn('private detail', toast.body)
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))
        self.desk.open()
        self.assertIn(ui_text('noticeui.stale').format('12/24 09:00'), self.desk.dialog.state.text())
        self.assertIn(ui_text('notice.position.UNKNOWN'), self.texts()[0])
        self.facade.broken = False
        self.step(6)
        self.assertEqual(len(self.toaster.sent), 2)
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.ENGINE_SILENT')), self.toaster.sent[1].body)
        self.assertIn(ui_text('noticeui.ended'), self.texts()[0])
        self.assertFalse(self.desk.badge.isVisible())

    def test_closing_the_program_or_the_engine_on_purpose_is_no_alarm(self):
        self.step(1)
        self.facade.broken = True
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, '', '', ''))
        for _ in range(12):
            self.step(3)
        self.assertEqual(self.toaster.sent, [])
        self.desk.open()
        self.assertEqual(self.desk.dialog.state.text(), ui_text('noticeui.closed'))
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_off'))
        self.desk.command_answered(UiAction.SWITCH_CONTEXT, UiReceipt(True, '', '', ''))
        for _ in range(7):
            self.step(3)
        self.assertEqual(len(self.toaster.sent), 1)  # a refused or a later silence is one again
        self.window.close()
        self.assertTrue(self.toaster.closed)
        self.assertFalse(self.desk.timer.isActive())
        for _ in range(12):
            self.seconds += 3
            self.desk.tick()
        self.assertEqual(len(self.toaster.sent), 1)

    def test_a_refused_shutdown_does_not_silence_the_watch(self):
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(False, 'state_conflict', '', ''))
        self.facade.broken = True
        for _ in range(7):
            self.step(3)
        self.assertEqual(len(self.toaster.sent), 1)

    def test_a_closed_engine_state_is_no_alarm(self):
        state = replace(self.window.state, engine_state='CLOSED', version=self.window.state.version + 1)
        self.facade.state = state
        self.window.apply_state(state)
        self.facade.broken = True
        for _ in range(12):
            self.step(3)
        self.assertEqual(self.toaster.sent, [])
        self.assertEqual(self.facade.queries, [])

    def test_another_book_starts_from_nothing_known(self):
        self.facade.current = (notice('ORDER_UNKNOWN'),)
        self.facade.summaries = {DAY: summary()}
        self.step()
        self.assertIsNotNone(self.desk.board)
        self.window.state = replace(self.window.state, context_epoch=self.window.state.context_epoch + 1)
        self.facade.broken = True
        self.step(1)
        self.assertIsNone(self.desk.board)
        self.assertIsNone(self.desk.summary)

    def test_the_setting_stops_windows_only_and_is_saved(self):
        saved = []
        self.desk._save = saved.append
        host = QWidget()
        section = add_notification_settings(self.window, QVBoxLayout(host))
        self.addCleanup(host.deleteLater)
        host.show()
        self.assertTrue(section.windows.isChecked())
        self.click(section.windows)
        self.assertEqual(saved, [['off']])
        self.facade.current = (notice('ORDER_UNKNOWN'),)
        self.step()
        self.assertEqual(self.toaster.sent, [])
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))  # the program still shows it
        self.click(section.windows)
        self.assertEqual(saved[-1], [])
        self.step()
        self.assertEqual(self.toaster.sent, [])  # nothing from the time it was off is sent afterwards

        def refuse(values):
            raise OSError('disk')

        self.desk._save = refuse
        self.click(section.windows)
        self.assertEqual(section.status.text(), ui_text('noticeui.setting_failed'))
        self.desk._save = None
        self.click(section.windows)
        self.assertEqual(section.status.text(), ui_text('noticeui.setting_session'))

    def test_a_saved_off_is_read_by_a_new_window(self):
        for saved, enabled in ((None, True), ([], True), (['off'], False)):
            with self.subTest(saved=saved):
                window = TradingWindow(self.facade, self.facade.state, windows_notices=saved)
                window.poll.stop()
                window.notice_desk.timer.stop()
                window.setProperty('allow_close_for_tests', True)
                host = QWidget()
                self.assertEqual(add_notification_settings(window, QVBoxLayout(host)).windows.isChecked(), enabled)
                host.deleteLater()
                window.close()
                window.deleteLater()


class SummaryPanelTests(DeskCase):
    def panel(self):
        return self.window.daily_summary

    def test_hidden_until_asked_then_says_there_is_none(self):
        self.assertFalse(self.panel().isVisible())
        self.step()
        self.assertTrue(self.panel().isVisible())
        self.assertEqual(self.panel().note.text(), ui_text('noticeui.summary_none'))
        self.assertFalse(self.panel().body.isVisible())

    def test_a_failed_read_is_not_no_summary(self):
        self.facade.broken = True
        self.step()
        self.assertEqual(self.panel().note.text(), ui_text('noticeui.summary_failed'))
        self.facade.broken = False
        self.facade.summaries = {DAY: summary()}
        self.step()
        self.facade.broken = True
        self.step()
        self.assertEqual(self.panel().note.text(), ui_text('noticeui.summary_stale'))
        self.assertTrue(self.panel().body.isVisible())

    def test_tomorrow_comes_first_unknown_is_not_zero_and_incomplete_is_marked(self):
        self.facade.summaries = {DAY: summary(complete=False, tomorrow=('PREPARE_AND_RESUME',), unobserved=((START, START + MINUTE),))}
        self.step()
        panel = self.panel()
        self.assertEqual(panel.note.text(), ui_text('noticeui.summary_incomplete'))
        self.assertTrue(panel.tomorrow.text().startswith(ui_text('noticeui.tomorrow') + '\n'))
        cells = [[panel.table.item(row, column).text() for column in range(4)] for row in range(panel.table.rowCount())]
        unknown = ui_text('watch.unknown')
        self.assertEqual(cells[0], ['DS18', money_text(Decimal('1200')), money_text(Decimal('-350.4')), money_text(Decimal('0'))])
        self.assertEqual(cells[1], ['ES10', unknown, unknown, unknown])
        self.assertIn('12/24 09:00', panel.unobserved.text())
        order = [widget.mapTo(panel, widget.rect().topLeft()).y() for widget in (panel.tomorrow, panel.table, panel.differences, panel.faults)]
        self.assertEqual(order, sorted(order))
        self.assertLessEqual(panel.table.verticalScrollBar().maximum(), 0)

    def test_no_strategies_is_said(self):
        self.facade.summaries = {DAY: summary(strategies=())}
        self.step()
        self.assertFalse(self.panel().table.isVisible())
        self.assertTrue(self.panel().no_strategies.isVisible())

    def test_dates_are_switched_from_the_keyboard_and_stay_picked(self):
        earlier = DAY - timedelta(days=1)
        self.facade.summaries = {DAY: summary(), earlier: summary(earlier, strategies=(SummaryStrategy('ES18'),))}
        self.step()
        combo = self.panel().dates
        self.assertEqual([combo.itemText(index) for index in range(combo.count())], ['2026/12/24', '2026/12/23'])
        combo.setFocus()
        QTest.keyClick(combo, Qt.Key.Key_Down)
        self.pump()
        self.step(1)
        self.assertEqual(self.panel().table.item(0, 0).text(), 'ES18')
        self.assertTrue(self.panel().tomorrow.text().startswith(ui_text('noticeui.tomorrow_then')))
        self.step()
        self.assertEqual(combo.currentIndex(), 1)
        self.assertIs(self.app.focusWidget(), combo)
        QTest.keyClick(combo, Qt.Key.Key_Up)
        self.step(1)
        self.assertIsNone(self.desk.summary_day)  # following the newest again
        self.assertEqual(self.panel().table.item(0, 0).text(), 'DS18')

    def test_reading_the_summary_from_its_notice_opens_that_day(self):
        earlier = DAY - timedelta(days=1)
        self.facade.summaries = {DAY: summary(), earlier: summary(earlier)}
        self.facade.current = (notice('SUMMARY_READY', subject=earlier.isoformat(), ended=START),)
        self.step()
        self.window.navigation.setCurrentRow(3)
        self.desk.open()
        self.desk.dialog.list.setCurrentRow(0)
        self.click(self.desk.dialog.open_page)
        self.step(1)
        self.assertEqual(self.window.pages.currentIndex(), 0)
        self.assertEqual(self.panel().dates.currentIndex(), 1)


class HungFacade(Facade):
    """An engine that takes a request and never answers until the test lets go."""

    def __init__(self):
        super().__init__()
        self.hang = Event()
        self.hang.set()

    def notices(self, query):
        self.hang.wait(10)
        return super().notices(query)


class HungEngineTests(DeskCase):
    facade_type = HungFacade

    def wait_on(self, seconds):
        self.seconds += seconds
        self.desk.tick()
        self.app.processEvents()

    def test_a_request_without_an_answer_is_told_and_its_late_answer_ends_it(self):
        self.step(1)
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        for _ in range(5):
            self.wait_on(3)
        self.assertEqual(self.toaster.sent, [])
        for _ in range(2):
            self.wait_on(3)
        (toast,) = self.toaster.sent
        self.assertIn(ui_text('notice.what.ENGINE_SILENT'), toast.body)
        self.facade.hang.set()
        self.pump()
        self.wait_on(6)
        self.pump()
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.ENGINE_SILENT')), self.toaster.sent[-1].body)

    def test_waiting_for_a_change_of_account_the_owner_asked_for_is_no_alarm(self):
        self.step(1)
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        for action in (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT, UiAction.SHUTDOWN_ENGINE):
            with self.subTest(action=action):
                self.window._operation = SimpleNamespace(command=SimpleNamespace(action=action))
                for _ in range(10):
                    self.wait_on(3)
                self.window._operation = None
                self.assertEqual(self.toaster.sent, [])
        for _ in range(7):  # still no answer once the change is over
            self.wait_on(3)
        self.assertEqual(len(self.toaster.sent), 1)
        self.facade.hang.set()
        self.pump()


class WindowsToasterTests(unittest.TestCase):
    """The real sender on a stand-in for the system tray: nothing reaches Windows."""

    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)

    def test_it_shows_one_tray_message_or_says_that_it_could_not(self):
        shown, clicked = [], []

        class Signal(list):
            def connect(self, callback):
                self.append(callback)

        class Tray:
            MessageIcon = QSystemTrayIcon.MessageIcon
            available, supported, visible = True, True, True
            made = []

            def __init__(self, icon, parent):
                self.messageClicked, self.activated = Signal(), Signal()
                Tray.made.append(self)

            isSystemTrayAvailable = staticmethod(lambda: Tray.available)
            supportsMessages = staticmethod(lambda: Tray.supported)

            def setToolTip(self, text):
                pass

            def show(self):
                pass

            def hide(self):
                self.visible = False

            def isVisible(self):
                return self.visible

            def showMessage(self, title, body, icon, milliseconds):
                shown.append((title, body, icon))

        window = QWidget()
        self.addCleanup(window.deleteLater)
        with patch.object(notice_ui, 'QSystemTrayIcon', Tray):
            toaster = notice_ui.WindowsToaster(window, lambda: clicked.append(True))
            self.assertTrue(toaster.send(Toast('title', 'body', True)))
            self.assertTrue(toaster.send(Toast('title', 'more', False)))
            self.assertEqual(shown, [('title', 'body', Tray.MessageIcon.Critical), ('title', 'more', Tray.MessageIcon.Warning)])
            self.assertEqual(len(Tray.made), 1)
            Tray.made[0].messageClicked[0]()
            self.assertEqual(clicked, [True])
            toaster.close()
            self.assertFalse(toaster.send(Toast('title', 'hidden', True)))
            for name in ('available', 'supported'):
                setattr(Tray, name, False)
                self.assertFalse(notice_ui.WindowsToaster(window, lambda: None).send(Toast('title', 'body', True)), name)
                setattr(Tray, name, True)
        self.assertEqual(len(shown), 2)


class WithoutNoticesTests(DeskCase):
    facade_type = support.RecordingFacade

    def test_a_facade_without_notices_shows_no_alarm_and_says_they_do_not_run(self):
        for _ in range(8):
            self.step(3)
        self.assertEqual(self.toaster.sent, [])
        self.assertFalse(self.desk.badge.isVisible())
        self.assertFalse(self.window.daily_summary.isVisible())
        self.click(self.window.notice_entry)
        self.assertEqual(self.desk.dialog.state.text(), ui_text('notice.state.OFFLINE'))
        self.assertEqual(self.desk.dialog.empty.text(), ui_text('noticeui.unknown_yet'))


if __name__ == '__main__':
    unittest.main()
