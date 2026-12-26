"""M12-B on the desktop: words for every code, when Windows is told, a silent engine, the list and the daily summary.

No test sends a real Windows notification, connects a broker or starts an engine.
"""

from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product
import os
from pathlib import Path
import tempfile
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
    READS_REFUSED,
    EngineWatch,
    HaltWatch,
    Toast,
    ToastQueue,
    ToastRules,
    action_text,
    entry_text,
    level_text,
    ordered,
    position_of,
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
from quantlab.trading.application.contextnavigation import CompositeFacade
from quantlab.trading.application.contracts import ContextOption, UiAction, UiCommand, UiReceipt
from quantlab.trading.application.notice_contracts import DailySummaryView, NoticeBoard, NoticeQuery, NoticeView, SummaryFault, SummaryStrategy
from quantlab.trading.application.sinopac_contracts import SinopacAccountView, SinopacConnectionSettings
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.notices import KINDS
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import ipc
from quantlab.trading.runtime.notices import STAGES
from quantlab.trading.runtime.protocol import Response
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
            self.assertEqual(position_text(notice(position=position)), ui_text('notice.position.' + position.lower()))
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
        self.assertEqual(position_text(row), ui_text('notice.position.unknown'))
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

    def test_quote_interrupted_and_unresolved_notices_read_plainly(self):
        quote = notice('QUOTE_INTERRUPTED', position='YES', subject='TAIFEX:TMF:202612')
        self.assertEqual(quote.level, 'URGENT')
        self.assertEqual(ACTION_PAGES[quote.action_code], 3)
        self.assertIn('TMF 202612', entry_text(quote))
        closed = replace(quote, ended_at=START + 10 * MINUTE, superseded=True, unresolved=True)
        text = entry_text(closed)
        self.assertIn(ui_text('noticeui.unresolved'), text)
        self.assertNotIn(ui_text('noticeui.ended'), text)
        self.assertNotIn(ui_text('noticeui.replaced'), text)
        # Nothing in it may read as over: no advice of the past, no time of an end.
        for key in ('noticeui.line_action_then', 'noticeui.line_action'):
            self.assertNotIn(ui_text(key).format(action_text(quote.action_code)), text.split('\n'))
        self.assertIn(ui_text('noticeui.line_action_unresolved').format(action_text(quote.action_code)), text)
        self.assertIn(ui_text('noticeui.line_time_unresolved').format('12/24 09:00', '12/24 09:10'), text)
        self.assertNotIn('結束時間', text)
        recovered = entry_text(replace(quote, ended_at=START + 10 * MINUTE))
        self.assertIn(ui_text('noticeui.line_action_then').format(action_text(quote.action_code)), recovered)
        self.assertIn(ui_text('noticeui.line_time').format('12/24 09:00', '12/24 09:10'), recovered)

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
                expected = 0 if level == 'INFO' else 1
                self.assertEqual(len(recovered), expected)
                if recovered:
                    self.assertIn(ui_text('notice.recovered').format(what_text(first)), recovered[0].body)
                self.assertEqual(rules.take((over,)), ())

    def test_the_three_sentences_and_nothing_private(self):
        row = notice('EXIT_UNKNOWN', position='UNKNOWN', subject='sim-account-1234', detail_code='x', detail='token abc')
        (toast,) = ToastRules(START).take((row,))
        self.assertEqual(toast.body.split('\n'), [what_text(row), position_text(row), action_text(row.action_code)])
        self.assertIn(ui_text('notice.level.urgent'), toast.title)
        self.assertTrue(toast.urgent)
        for private in ('sim-account-1234', 'token abc'):
            self.assertNotIn(private, toast.title + toast.body)

    def test_superseded_and_disabled_strategies_never_recover(self):
        rules = ToastRules(START)
        replaced = notice('EXIT_UNSENT', ended=START + MINUTE, superseded=True)
        self.assertEqual(rules.take((replaced,)), ())
        for superseded in (True, False):
            unresolved = notice('MARKET_INTERRUPTED', identity=f'u-{superseded}', ended=START + MINUTE, superseded=superseded, unresolved=True)
            self.assertEqual(rules.take((unresolved,)), ())
        disabled = notice('STRATEGY_DISABLED', ended=START)  # INFO now: no Windows notification, one-shot in the list
        self.assertEqual(disabled.level, 'INFO')
        self.assertEqual(rules.take((disabled,)), ())
        self.assertIn(ui_text('noticeui.once'), entry_text(disabled))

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
    """Steps of (second, what): ask, fail, answer, alive, refuse, pause, closed, check."""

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
        ('something else answered, the notices never', ((0, 'ask'), (0, 'fail'), (7, 'alive'), (8, 'ask'), (8, 'fail'), (15, 'check')), True),
        ('something else refused, the notices never', ((0, 'ask'), (0, 'fail'), (7, 'refuse other'), (8, 'ask'), (8, 'fail'), (15, 'check')), True),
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
            elif step == 'alive':
                watch.alive(wall)
            elif step == 'refuse':
                watch.refused(float(second), wall)
            elif step == 'refuse other':
                watch.refused(float(second), wall, notices=False)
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

    def test_refusals_without_end_are_told_in_their_own_words(self):
        cases = (
            ('fifteen seconds', ((0, 'refuse'), (8, 'refuse'), (15, 'refuse'), (16, 'check')), False),
            ('longer', ((0, 'refuse'), (8, 'refuse'), (16, 'refuse')), True),
            ('answered in between', ((0, 'refuse'), (8, 'refuse'), (9, 'answer'), (10, 'refuse'), (20, 'refuse')), False),
            ('something else answered in between', ((0, 'refuse'), (8, 'refuse'), (9, 'alive'), (16, 'refuse')), True),
            ('a change the owner asked for', ((0, 'refuse'), (8, 'refuse'), (9, 'pause'), (16, 'refuse')), False),
            ('slept between two', ((0, 'refuse'), (7200, 'refuse')), False),
        )
        for name, steps, told in cases:
            with self.subTest(name):
                watch = EngineWatch()
                self.run_steps(watch, steps)
                self.assertEqual(watch.notice is not None, told)
                if told:
                    self.assertEqual((watch.notice.code, watch.notice.level, watch.notice.started_at), (READS_REFUSED, 'URGENT', START))
                    self.assertEqual(what_text(watch.notice), ui_text('noticeui.reads_refused'))
                    self.run_steps(watch, ((17, 'alive'),))
                    self.assertIsNotNone(watch.notice, 'the notices are still unread')
                    self.run_steps(watch, ((18, 'answer'),))
                    self.assertIsNone(watch.notice)

    def test_another_answer_ends_a_silence_only_while_no_request_has_failed_since_the_notices_were_read(self):
        for before, ends in (((), True), (((0, 'ask'), (0, 'fail')), False), (((0, 'ask'), (0, 'fail'), (1, 'answer')), True)):
            with self.subTest(before=before):
                watch = EngineWatch()
                self.run_steps(watch, (*before, (2, 'ask'), (30, 'check')))
                self.assertIsNotNone(watch.notice)
                self.run_steps(watch, ((31, 'alive'),))
                self.assertEqual(watch.notice is None, ends)
                watch.release()  # what failed at one engine says nothing of the next
                self.run_steps(watch, ((40, 'ask'), (60, 'check'), (61, 'alive')))
                self.assertIsNone(watch.notice)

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
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.engine_silent')), recovered.body)
        self.assertIn(ui_text('noticeui.silent_over'), recovered.body)

    def test_closing_the_engine_ends_the_notice_without_a_recovery(self):
        watch, rules = EngineWatch(), ToastRules(START)
        self.run_steps(watch, ((0, 'ask'), (15, 'check')))
        rules.take(watch.notices())
        self.run_steps(watch, ((20, 'closed'),))
        self.assertIsNone(watch.notice)
        self.assertEqual(rules.take(watch.notices()), ())


class HaltWatchTests(unittest.TestCase):
    def test_reliable_yes_replaces_unknown_in_an_existing_urgent_halt_without_a_duplicate_toast(self):
        watch, rules = HaltWatch(), ToastRules(START)
        watch.check('STOPPED', '', 'UNKNOWN', START)
        initial = watch.notice
        self.assertEqual((initial.level, initial.position, initial.action_code), ('URGENT', 'UNKNOWN', 'RESTART_AND_RECONCILE'))
        self.assertEqual(len(rules.take(watch.notices())), 1)
        later = START + MINUTE
        watch.check('STOPPED', '', 'NO', later)
        self.assertEqual(watch.notice, initial)
        self.assertEqual(rules.take(watch.notices()), ())
        watch.check('STOPPED', '', 'YES', later)
        self.assertEqual(watch.notice.position, 'YES')
        self.assertEqual(
            (watch.notice.notice_id, watch.notice.level, watch.notice.started_at, watch.notice.notified_at, watch.notice.action_code),
            (initial.notice_id, 'URGENT', initial.started_at, initial.notified_at, initial.action_code),
        )
        self.assertEqual(rules.take(watch.notices()), ())
        upgraded = watch.notice
        for position in ('UNKNOWN', 'NO'):
            watch.check('STOPPED', '', position, later + MINUTE)
            self.assertEqual(watch.notice, upgraded)
            self.assertEqual(rules.take(watch.notices()), ())
        watch.repeat(START + 10 * MINUTE)
        (repeat_toast,) = rules.take(watch.notices())
        self.assertTrue(repeat_toast.urgent)
        self.assertIn(ui_text('notice.position.yes'), repeat_toast.body)

    def test_warning_to_urgent_escalation_notifies_and_can_later_upgrade_unknown_to_yes(self):
        for position in ('YES', 'UNKNOWN'):
            with self.subTest(position=position):
                watch, rules = HaltWatch(), ToastRules(START)
                watch.check('STOPPED', '', 'NO', START)
                initial = watch.notice
                self.assertEqual((initial.level, initial.position, initial.action_code), ('WARNING', 'NO', 'RESTART_WHEN_FLAT'))
                self.assertEqual([toast.urgent for toast in rules.take(watch.notices())], [False])
                escalated_at = START + MINUTE
                watch.check('STOPPED', '', position, escalated_at)
                self.assertEqual(
                    (watch.notice.notice_id, watch.notice.level, watch.notice.position, watch.notice.action_code, watch.notice.notified_at),
                    (initial.notice_id, 'URGENT', position, 'RESTART_AND_RECONCILE', escalated_at),
                )
                self.assertEqual([toast.urgent for toast in rules.take(watch.notices())], [True])
                if position == 'UNKNOWN':
                    watch.check('STOPPED', '', 'YES', escalated_at + MINUTE)
                    self.assertEqual(
                        (watch.notice.notice_id, watch.notice.level, watch.notice.position, watch.notice.notified_at),
                        (initial.notice_id, 'URGENT', 'YES', escalated_at),
                    )
                    self.assertEqual(rules.take(watch.notices()), ())


class PositionOfTests(unittest.TestCase):
    @staticmethod
    def _state(*, environment=Environment.LOCAL, quantity=0, other_account=False, verified=True, reconciliation_verified=True):
        base = support.state_fixture()
        account = 'account-sim' if environment is not Environment.LOCAL else base.account_ref
        other = account + '-other'
        refs = (account, other) if other_account else (account,)
        accounts = tuple(replace(base.accounts[0], account_ref=ref, environment=environment) for ref in refs)
        contexts = (ContextOption(base.context_id, base.context_id, environment, refs),)
        positions = (replace(base.positions[0], quantity=quantity),) if quantity else ()
        conn_accounts = (
            tuple(SinopacAccountView(ref, f'Stock *{1234 + index}', Market.STOCK, True, index == 0) for index, ref in enumerate(refs))
            if environment is not Environment.LOCAL
            else ()
        )
        return replace(
            base,
            environment=environment,
            account_ref=account,
            accounts=accounts,
            contexts=contexts,
            positions=positions,
            orders=(),
            financial_facts_verified=verified,
            reconciliation=(),
            reconciliation_verified=reconciliation_verified,
            sinopac_connection=replace(base.sinopac_connection, accounts=conn_accounts),
        )

    def test_requires_same_engine_for_both_yes_and_no(self):
        for environment in (Environment.LOCAL, Environment.BROKER_SIMULATION):
            with self.subTest(environment=environment):
                holding = self._state(environment=environment, quantity=1000)
                flat = self._state(environment=environment, quantity=0)
                self.assertEqual(position_of(holding, True), 'UNKNOWN')
                self.assertEqual(position_of(holding, True, same_engine=False), 'UNKNOWN')
                self.assertEqual(position_of(flat, True, same_engine=False), 'UNKNOWN')
                self.assertEqual(position_of(holding, False, same_engine=True), 'UNKNOWN')
                self.assertEqual(position_of(holding, True, same_engine=True), 'YES')
                self.assertEqual(position_of(flat, True, same_engine=True), 'NO')

    def test_same_engine_yes_allows_other_accounts_while_no_requires_sole_verified_account(self):
        for environment in (Environment.LOCAL, Environment.BROKER_SIMULATION):
            with self.subTest(environment=environment):
                multi_holding = self._state(environment=environment, quantity=1000, other_account=True, verified=False)
                multi_flat = self._state(environment=environment, quantity=0, other_account=True)
                unverified_flat = self._state(environment=environment, quantity=0, verified=False)
                self.assertEqual(position_of(multi_holding, True, same_engine=True), 'YES')
                self.assertEqual(position_of(multi_flat, True, same_engine=True), 'UNKNOWN')
                self.assertEqual(position_of(unverified_flat, True, same_engine=True), 'UNKNOWN')
        unreconciled_broker = self._state(environment=Environment.BROKER_SIMULATION, quantity=0, reconciliation_verified=False)
        self.assertEqual(position_of(unreconciled_broker, True, same_engine=True), 'UNKNOWN')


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
        self.assertIn(ui_text('notice.action.prepare_and_resume'), tomorrow_text(summary(tomorrow=('PREPARE_AND_RESUME', 'NOTHING'))))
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
        for part in (ui_text('noticeui.minutes').format(5), ui_text('noticeui.not_ended'), ui_text('noticeui.under_minute'), ui_text('notice.task.market')):
            self.assertIn(part, text)
        unresolved = (
            SummaryFault('QUOTE_INTERRUPTED', START, 120, 'TAIFEX:TMF:202612', unresolved=True),
            SummaryFault('MARKET_INTERRUPTED', START, None, unresolved=True),
        )
        unresolved_text = faults_text(summary(faults=unresolved), False)
        self.assertIn('TMF 202612', unresolved_text)
        self.assertIn(ui_text('noticeui.minutes').format(2), unresolved_text)
        self.assertEqual(unresolved_text.count(ui_text('noticeui.unresolved')), 2)
        self.assertNotIn(ui_text('noticeui.not_ended'), unresolved_text)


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
        self.broken_kinds: set[str] = set()
        self.kind_states: dict[str, tuple[str, str]] = {}  # (state, code) of one kind of query alone
        self.engine, self.run = f'private-engine-{id(self)}', 'private-run-1'  # as the facade tells them

    def notice_source(self):
        return self.engine

    def book_source(self, context_id, context_epoch):
        return self.engine

    def notices(self, query):
        self.queries.append(query)
        if self.broken or query.kind in self.broken_kinds:
            raise ConnectionError('private detail')
        state, code = self.kind_states.get(query.kind, (self.board_state, self.board_code))
        board = NoticeBoard(state, code, checked_at=START, unobserved=self.unobserved, engine=self.engine, run=self.run)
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

    def identities(self):
        listed = self.desk.dialog.list
        return [listed.item(row).data(Qt.ItemDataRole.UserRole) for row in range(listed.count())]


def change_book(case, context='other'):
    """The owner looks at another account: what is read from now on is another engine's."""
    state = case.window.state
    case.window.state = replace(state, context_epoch=state.context_epoch + 1, context_id=context)
    case.facade.engine = context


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
        self.assertIn(ui_text('notice.what.order_unknown'), self.texts()[0])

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
                self.assertEqual(self.identities(), [str(works)])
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
                self.assertIn(ui_text('notice.state.' + state.lower()), shown)
                if code:
                    self.assertIn(ui_text('notice.reason.' + code), shown)
                empty = self.desk.dialog.empty.text()
                if state in ('RECORDING', 'WAITING'):
                    self.assertEqual(empty, ui_text('noticeui.empty' if state == 'RECORDING' else 'noticeui.unknown_yet'))
                elif state == 'UNSAVED':
                    self.assertIn(ui_text('noticeui.unreadable'), empty)
                else:  # nobody keeps them: that is a notice of its own
                    self.assertIn(ui_text('notice.state.stopped'), self.texts()[0])
                badge = {'STOPPED': 'noticeui.badge_off', 'OFFLINE': 'noticeui.badge_off', 'UNSAVED': 'noticeui.badge_problem'}.get(state)
                self.assertEqual(self.desk.badge.isVisible(), badge is not None)
                if badge:
                    self.assertIn(ui_text(badge), self.desk.badge.text())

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
        self.assertIn(ui_text('notice.what.market_interrupted'), self.texts()[0])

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
                self.desk.dialog.list.setCurrentRow(self.identities().index(code))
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
        self.assertIn(ui_text('notice.what.engine_silent'), toast.body)
        self.assertNotIn('private detail', toast.body)
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.head').format(ui_text('noticeui.badge_off'), ui_text('noticeui.badge_urgent').format(1)))
        self.desk.open()
        self.assertIn(ui_text('noticeui.stale').format('12/24 09:00'), self.desk.dialog.state.text())
        self.assertIn(ui_text('notice.position.unknown'), self.texts()[0])
        self.facade.broken = False
        self.step(6)
        self.assertEqual(len(self.toaster.sent), 2)
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.engine_silent')), self.toaster.sent[1].body)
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
        change_book(self)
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
        self.assertIn(ui_text('noticeui.summary_failed'), self.panel().note.text())
        self.assertIn(ui_text('noticeui.reason_read_failed'), self.panel().note.text())
        self.facade.broken = False
        self.facade.summaries = {DAY: summary()}
        self.step()
        self.facade.broken = True
        self.step()
        self.assertIn(ui_text('noticeui.summary_stale'), self.panel().note.text())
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
        answer = super().notices(query)
        self.hang.wait(10)
        return answer


class HungEngineTests(DeskCase):
    facade_type = HungFacade
    change_book = lambda self, context='other': change_book(self, context)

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
        self.assertIn(ui_text('notice.what.engine_silent'), toast.body)
        self.facade.hang.set()
        self.pump()
        self.wait_on(6)
        self.pump()
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.engine_silent')), self.toaster.sent[-1].body)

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

    def test_a_request_already_on_its_way_when_a_change_was_refused_is_still_waited_for(self):
        self.step(1)
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        self.wait_on(3)  # asked, and nothing comes back
        self.window._operation = SimpleNamespace(command=SimpleNamespace(action=UiAction.SWITCH_CONTEXT))
        self.wait_on(3)
        self.window._operation = None
        for _ in range(7):
            self.wait_on(3)
        self.assertEqual(len(self.toaster.sent), 1)
        self.facade.hang.set()
        self.pump()

    def test_the_answer_of_the_book_that_was_left_is_dropped_before_and_after_the_change_is_seen(self):
        for ticked in (True, False):
            with self.subTest(ticked=ticked):
                self.facade.hang.set()
                self.facade.current = ()
                self.step()
                self.facade.current = (notice('ORDER_UNKNOWN', identity=f'old-{ticked}'),)
                self.facade.hang.clear()
                self.wait_on(3)  # the old book is asked
                self.facade.current = ()
                self.change_book(f'other-{ticked}')
                if ticked:
                    self.wait_on(1)
                self.facade.hang.set()
                QTest.qWait(50)
                self.app.processEvents()
                self.assertNotIn(f'old-{ticked}', [row.notice_id for row in self.desk.notices()])
                self.wait_on(1)  # the timer sees the change
                self.pump()

    def test_a_hung_engine_is_not_taken_for_a_day_without_a_summary(self):
        self.step(1)
        self.assertIn(ui_text('noticeui.summary_none'), self.window.daily_summary.note.text())
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        for _ in range(7):
            self.wait_on(3)
        note = self.window.daily_summary.note.text()
        self.assertNotIn(ui_text('noticeui.summary_none'), note)
        self.assertIn(ui_text('noticeui.summary_failed'), note)
        self.desk.open()
        self.assertNotEqual(self.desk.dialog.state.text().split('\n')[0], ui_text('notice.state.recording'))
        self.facade.hang.set()
        self.pump()

    def test_a_pending_date_change_hides_the_old_table_until_the_new_day_arrives(self):
        earlier = DAY - timedelta(days=1)
        self.facade.summaries = {DAY: summary(), earlier: summary(earlier, strategies=(SummaryStrategy('ES18'),))}
        self.step()
        panel = self.window.daily_summary
        self.assertEqual(panel.table.item(0, 0).text(), 'DS18')
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        panel.dates.setCurrentIndex(1)
        self.wait_on(1)
        self.assertFalse(panel.body.isVisible())
        self.assertIn(ui_text('noticeui.summary_loading'), panel.note.text())
        self.facade.hang.set()
        self.pump()
        self.assertTrue(panel.body.isVisible())
        self.assertEqual(panel.table.item(0, 0).text(), 'ES18')

    def test_a_hung_summary_still_raises_silent_engine_and_recovers(self):
        self.step(1)
        self.facade.summaries = {DAY: summary()}
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        self.desk._next['CURRENT'] = 1000.0
        self.desk._next['SUMMARY'] = 0.0
        for _ in range(7):
            self.wait_on(3)
        self.assertEqual(len(self.toaster.sent), 1)
        self.facade.hang.set()
        self.pump()
        self.wait_on(6)
        self.pump()
        self.assertEqual(len(self.toaster.sent), 2)
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.engine_silent')), self.toaster.sent[-1].body)

    def test_a_hung_summary_that_fails_once_does_not_stay_marked_in_flight(self):
        self.step(1)
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        original = self.facade.notices

        def slow_fail(query):
            if query.kind == 'SUMMARY':
                self.facade.hang.wait(10)
                raise ConnectionError('slow fail')
            return original(query)

        self.facade.notices = slow_fail
        self.desk._next['CURRENT'] = 1000.0
        self.desk._next['SUMMARY'] = 0.0
        self.wait_on(3)  # SUMMARY starts
        self.wait_on(1)  # tick marks watch.waiting while SUMMARY is busy
        self.facade.hang.set()
        self.pump()
        self.facade.notices = original
        self.desk._next['CURRENT'] = 0.0
        self.step(120)  # slept after the single failure: not silent
        self.assertEqual(self.toaster.sent, [])

    def test_ticks_while_a_request_is_in_flight_never_start_a_second_request(self):
        self.step(1)
        self.desk.open()
        self.desk.dialog.history.setChecked(True)
        self.facade.queries.clear()
        self.facade.hang.clear()
        self.addCleanup(self.facade.hang.set)
        for _ in range(4):
            self.wait_on(10)  # CURRENT, SUMMARY and HISTORY are all due, yet only one may run
        self.assertEqual(len(self.facade.queries), 1)
        self.facade.hang.set()
        self.pump()
        self.assertEqual({query.kind for query in self.facade.queries}, {'CURRENT', 'SUMMARY', 'HISTORY'})


class SlowFacade(Facade):
    """An engine whose every answer waits until the test lets that one go."""

    def __init__(self):
        super().__init__()
        self.waiting = []

    def notices(self, query):
        go = Event()
        self.waiting.append(go)
        go.wait(10)
        return super().notices(query)


class SlowEngineTests(DeskCase):
    facade_type = SlowFacade

    def second(self):
        self.seconds += 1
        self.desk.tick()
        self.settle()

    def settle(self):
        QTest.qWait(60)
        self.app.processEvents()

    def let_go(self, index=0):
        self.facade.waiting.pop(index).set()
        self.settle()

    def finish(self):
        while self.facade.waiting:
            self.desk._stopped = True
            self.let_go()

    def test_every_question_gets_its_turn_and_the_urgent_one_every_other(self):
        self.addCleanup(self.finish)
        self.desk.open()
        self.desk.dialog.history.setChecked(True)
        for second in range(1, 81):
            self.second()
            if second % 4 == 0:
                self.let_go()
        kinds = [query.kind for query in self.facade.queries]
        self.assertEqual(kinds[0], 'CURRENT')
        for kind in ('SUMMARY', 'HISTORY'):
            self.assertGreaterEqual(kinds.count(kind), 2, kinds)
        for first, second in zip(kinds, kinds[1:]):
            self.assertIn('CURRENT', (first, second), kinds)  # never two others in a row
        self.assertGreater(kinds.count('CURRENT'), len(kinds) / 2)

    def test_the_engine_of_the_book_shown_now_does_not_wait_for_the_one_that_was_left(self):
        self.addCleanup(self.finish)
        self.second()
        self.assertEqual(len(self.facade.waiting), 1)  # the first engine takes the question and is stuck
        change_book(self, 'other')
        self.facade.current = (notice('EXIT_UNSENT', identity='here'),)
        self.second()
        self.assertEqual(len(self.facade.waiting), 2)
        self.let_go(1)
        self.assertEqual(len(self.toaster.sent), 1)
        while len(self.facade.waiting) > 1:
            self.let_go(1)
        home = self.desk._left and next(iter(self.desk._left))
        change_book(self, home)
        self.second()
        self.second()
        self.assertEqual(len(self.facade.waiting), 1, 'its first question is still on the way')
        self.facade.current = (notice('LEDGER_FAILED', identity='late'),)
        self.let_go()  # asked before the book was left: not taken
        self.assertIsNone(self.desk.board)
        self.second()
        self.let_go()
        self.assertIsNotNone(self.desk.board)


class UnreadableTests(DeskCase):
    """What cannot be read is said to be unreadable, with the reason; only a running record may say there is nothing."""

    CASES = (('UNSAVED', 'notice_store_damaged'), ('UNSAVED', 'journal_failed'), ('STOPPED', 'notice_thread_stopped'), ('OFFLINE', ''))

    def panel_note(self):
        return self.window.daily_summary.note.text()

    def open_history(self):
        self.desk.open()
        if not self.desk.dialog.history.isChecked():
            self.click(self.desk.dialog.history)
        self.step()

    @staticmethod
    def reason(state, code):
        return ui_text('notice.reason.' + code) if code else ui_text('notice.state.' + state.lower())

    def test_summary_and_history_of_every_doubtful_state(self):
        for state, code in self.CASES:
            with self.subTest(state=state, code=code):
                self.facade.board_state, self.facade.board_code = state, code
                self.step()
                self.assertIn(ui_text('noticeui.summary_failed'), self.panel_note())
                self.assertIn(self.reason(state, code), self.panel_note())
                self.assertNotIn(ui_text('noticeui.summary_none'), self.panel_note())
                self.open_history()
                empty = self.desk.dialog.empty.text()
                if not self.texts():
                    self.assertIn(ui_text('noticeui.unreadable'), empty)
                    self.assertIn(self.reason(state, code), empty)
                self.assertIn(ui_text('noticeui.history_failed'), self.desk.dialog.problems.text())
                self.assertNotIn(ui_text('noticeui.empty'), empty)
                self.desk.dialog.close()

    def test_the_history_alone_cannot_be_read(self):
        for how in ('UNSAVED', 'raises'):
            with self.subTest(how=how):
                self.facade.kind_states = {'HISTORY': ('UNSAVED', 'notice_store_damaged')} if how == 'UNSAVED' else {}
                self.facade.broken_kinds = {'HISTORY'} if how == 'raises' else set()
                self.step()
                self.open_history()
                problems = self.desk.dialog.problems.text()
                self.assertIn(ui_text('noticeui.history_failed'), problems)
                reason = self.reason('UNSAVED', 'notice_store_damaged') if how == 'UNSAVED' else ui_text('noticeui.reason_read_failed')
                self.assertIn(reason, problems)
                self.assertIn(ui_text('noticeui.unreadable'), self.desk.dialog.empty.text())
                self.desk.dialog.close()

    def test_while_the_notices_are_being_prepared(self):
        self.facade.board_state = 'WAITING'
        self.step()
        self.assertEqual(self.panel_note(), ui_text('noticeui.summary_preparing'))
        self.open_history()
        self.assertIn(ui_text('noticeui.history_loading'), self.desk.dialog.problems.text())
        self.assertEqual(self.desk.dialog.empty.text(), ui_text('noticeui.unknown_yet'))

    def test_a_list_read_before_and_failing_now_is_not_empty(self):
        self.step()
        self.desk.open()
        self.assertEqual(self.desk.dialog.empty.text(), ui_text('noticeui.empty'))
        self.facade.broken = True
        self.step(3)
        self.assertIn(ui_text('noticeui.unreadable'), self.desk.dialog.empty.text())
        self.assertIn(ui_text('noticeui.reason_read_failed'), self.desk.dialog.empty.text())

    def test_a_closed_engine_is_not_a_day_without_a_summary(self):
        self.step()
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, '', '', ''))
        self.step()
        self.assertNotIn(ui_text('noticeui.summary_none'), self.panel_note())
        self.assertIn(ui_text('noticeui.closed'), self.panel_note())

    def test_the_summary_alone_cannot_be_read(self):
        for state, code in self.CASES:
            with self.subTest(state=state, code=code):
                self.facade.kind_states = {'SUMMARY': (state, code)}  # the notices themselves are fine
                self.step()
                self.assertEqual(self.desk.board.state, 'RECORDING')
                self.assertIn(ui_text('noticeui.summary_failed'), self.panel_note())
                self.assertIn(self.reason(state, code), self.panel_note())
                self.assertNotIn(ui_text('noticeui.summary_none'), self.panel_note())

    def test_a_summary_of_a_doubtful_store_is_shown_as_doubtful(self):
        self.facade.board_state, self.facade.board_code = 'UNSAVED', 'journal_failed'
        self.facade.summaries = {DAY: summary()}
        self.step()
        self.assertTrue(self.window.daily_summary.body.isVisible())
        self.assertIn(ui_text('noticeui.summary_doubt'), self.panel_note())
        self.assertIn(self.reason('UNSAVED', 'journal_failed'), self.panel_note())
        self.assertIn(ui_text('noticeui.faults_unsure'), self.window.daily_summary.faults.text())

    def test_a_picked_day_never_shows_the_numbers_of_another(self):
        earlier = DAY - timedelta(days=1)
        self.facade.summaries = {DAY: summary(), earlier: summary(earlier, strategies=(SummaryStrategy('ES18'),))}
        self.step()
        panel = self.window.daily_summary
        panel.dates.setCurrentIndex(1)
        self.pump()
        self.step(1)
        self.assertEqual(panel.table.item(0, 0).text(), 'ES18')
        self.facade.broken = True
        panel.dates.setCurrentIndex(0)  # back to the newest, and it cannot be read
        self.step(1)
        self.assertEqual(panel.dates.currentText(), '2026/12/24')
        self.assertFalse(panel.body.isVisible())
        self.assertIn(ui_text('noticeui.summary_failed'), panel.note.text())
        self.facade.broken = False
        self.step()
        self.assertTrue(panel.body.isVisible())
        self.assertEqual(panel.table.item(0, 0).text(), 'DS18')

    def test_unknown_board_state_and_preclosed_engine_are_never_shown_as_empty(self):
        self.facade.board_state = 'FUTURE_STATE'
        self.step()
        self.assertIn(ui_text('noticeui.summary_failed'), self.panel_note())
        self.assertNotIn(ui_text('noticeui.summary_none'), self.panel_note())
        self.desk.open()
        self.assertIn(ui_text('noticeui.unreadable'), self.desk.dialog.empty.text())
        self.desk.dialog.close()
        self.desk._forget()
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, '', '', ''))
        self.desk.open()
        self.assertIn(ui_text('noticeui.unreadable'), self.desk.dialog.empty.text())
        self.assertIn(ui_text('noticeui.closed'), self.desk.dialog.empty.text())


class HaltedWatchTests(DeskCase):
    """The engine says nobody keeps the notices: said on the bar whatever else is there, and told to Windows once."""

    def holding(self, quantity=0, verified=True):
        state = self.window.state
        lot = replace(state.positions[0], quantity=quantity)
        sole = tuple(row for row in state.accounts if row.account_ref == state.account_ref)
        self.window.state = replace(state, positions=(lot,), accounts=sole, financial_facts_verified=verified)

    def test_told_once_at_the_level_of_what_is_held_and_again_when_it_is_back(self):
        cases = (('STOPPED', 1000, True, True), ('STOPPED', 0, True, False), ('STOPPED', 0, False, True), ('OFFLINE', 0, True, False))
        for state, quantity, verified, urgent in cases:
            with self.subTest(state=state, quantity=quantity, verified=verified):
                self.holding(quantity, verified)
                self.facade.board_state = 'RECORDING'
                self.step()
                self.toaster.sent.clear()
                self.facade.board_state = state
                self.step()
                for _ in range(19):
                    self.step()
                (toast,) = self.toaster.sent
                self.step()  # ten minutes: only an urgent one is told again
                self.assertEqual(self.toaster.sent, [toast] * (2 if urgent else 1))
                del self.toaster.sent[1:]
                self.assertEqual(toast.urgent, urgent)
                self.assertIn(ui_text('notice.state.stopped'), toast.body)
                self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_off'))
                self.assertEqual(self.desk.badge.property('tone'), 'danger' if urgent else 'warning')
                self.facade.board_state = 'WAITING'  # starting again decides nothing
                self.step()
                self.assertEqual(len(self.toaster.sent), 1)
                self.assertIn(ui_text('noticeui.badge_off'), self.desk.badge.text())
                self.facade.board_state = 'RECORDING'
                self.step()
                self.assertEqual(len(self.toaster.sent), 2)
                self.assertIn(ui_text('notice.recovered').format(ui_text('notice.state.stopped')), self.toaster.sent[1].body)
                self.assertFalse(self.desk.badge.isVisible())

    def test_counts_never_hide_that_nothing_is_watched(self):
        for code, counted in (('BACKGROUND_FAULT', 'noticeui.badge_warning'), ('ORDER_UNKNOWN', 'noticeui.badge_urgent')):
            with self.subTest(code=code):
                self.facade.board_state = 'STOPPED'
                self.facade.current = (notice(code),)
                self.step()
                for text in (ui_text('noticeui.badge_off'), ui_text(counted).format(1)):
                    self.assertIn(text, self.desk.badge.text())
                self.assertIn(ui_text('noticeui.badge_off'), self.desk.badge.accessibleName())

    def test_a_position_that_appears_while_halted_is_told_again_as_urgent(self):
        self.holding(0)
        self.facade.board_state = 'STOPPED'
        self.step()
        self.holding(1000)
        self.step()
        self.step()
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [False, True])

    def test_an_urgent_halt_is_told_every_ten_minutes_also_while_the_engine_starts_again(self):
        self.holding(1000)
        self.facade.board_state = 'STOPPED'
        for _ in range(81):  # forty minutes
            self.step()
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [True] * 5)
        self.facade.board_state = 'WAITING'
        for _ in range(20):
            self.step()
        self.assertEqual(len(self.toaster.sent), 6)

    def test_closing_the_engine_is_neither_a_halt_nor_a_recovery(self):
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, '', '', ''))
        self.facade.board_state = 'STOPPED'
        self.step()
        self.assertEqual(self.toaster.sent, [])
        self.desk.command_answered(UiAction.SWITCH_CONTEXT, UiReceipt(True, '', '', ''))
        self.step()
        self.assertEqual(len(self.toaster.sent), 1)
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, '', '', ''))
        self.step()
        self.assertEqual(len(self.toaster.sent), 1)
        self.desk.open()
        self.assertIn(ui_text('noticeui.untracked'), self.texts()[-1])
        self.assertNotIn(ui_text('noticeui.replaced'), '\n'.join(self.texts()))

    def test_a_silent_engine_closed_by_the_owner_says_it_is_no_longer_followed(self):
        self.step(1)
        self.facade.broken = True
        for _ in range(7):
            self.step(3)
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, '', '', ''))
        self.step()
        self.desk.open()
        (entry,) = self.texts()
        self.assertIn(ui_text('noticeui.untracked'), entry)
        self.assertNotIn(ui_text('noticeui.replaced'), entry)


class BookChangeTests(DeskCase):
    """The badge counts what the engine on watch says is going on. What was urgent elsewhere is apart, until it is seen."""

    def left(self):
        listed = self.desk.dialog.left.list
        return [listed.item(row).text() for row in range(listed.count())] if self.desk.dialog.left.isVisibleTo(self.desk.dialog) else []

    def assert_only_left(self, what, state='noticeui.left_state'):
        """Not counted, said once on the bar, and in the part of its own."""
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_left').format(1))
        self.assertIn(ui_text('noticeui.badge_left_name').format(1), self.desk.badge.accessibleName())
        self.assertEqual(self.window.notice_entry.text(), ui_text('notice.title'))
        self.desk.open()
        (entry,) = self.left()
        self.assertIn(ui_text(what), entry)
        self.assertIn(ui_text(state), entry.split('\n')[0])
        self.assertNotIn(ui_text(what), '\n'.join(self.texts()))
        self.desk.dialog.close()

    def assert_nothing_left(self):
        self.assertFalse(self.desk.badge.isVisible(), self.desk.badge.text())
        self.desk.open()
        self.assertEqual(self.left(), [])
        self.desk.dialog.close()

    def leave_urgent(self):
        self.facade.current = (notice('EXIT_UNSENT', position='YES'), notice('MARKET_INTERRUPTED'))
        change_book(self, 'first')
        self.step()
        self.step()
        self.assertEqual(len(self.toaster.sent), 2)
        self.toaster.sent.clear()
        self.facade.current = ()
        change_book(self, 'other')
        self.step()

    def test_what_was_urgent_is_apart_until_its_engine_is_watched_again(self):
        urgent = notice('EXIT_UNSENT', position='YES')
        for ended in (None, START + 5 * MINUTE):
            with self.subTest(ended=ended):
                first = replace(urgent, notice_id=f'exit-{ended}')
                self.facade.current = (first,)
                change_book(self, 'first')
                self.step()
                self.toaster.sent.clear()
                self.facade.current = ()
                change_book(self, 'other')
                self.step()
                self.step()
                self.assertEqual(self.toaster.sent, [])
                self.assert_only_left('notice.what.exit_unsent')
                self.facade.current = (replace(first, ended_at=ended),)
                change_book(self, 'first')
                self.step()
                self.step()
                recovered = [toast for toast in self.toaster.sent if ui_text('notice.what.exit_unsent') in toast.body]
                self.assertEqual(len(recovered), 0 if ended is None else 1)
                self.assertEqual(self.desk.badge.isVisible(), ended is None)
                self.desk.open()
                self.assertEqual(self.left(), [])
                self.assertIn(ui_text('noticeui.active' if ended is None else 'noticeui.ended'), self.texts()[0])
                self.desk.dialog.close()
                self.facade.current = (replace(first, ended_at=START + 6 * MINUTE),)
                self.step()

    def test_going_back_clears_what_that_engine_no_longer_lists(self):
        self.leave_urgent()
        self.assert_only_left('notice.what.exit_unsent')  # the warning is not kept
        change_book(self, 'first')
        self.facade.broken = True  # until it answers, what was known of it counts, as not watched
        self.step(1)
        self.assertIn(ui_text('noticeui.badge_urgent').format(1), self.desk.badge.text())
        self.desk.open()
        self.assertIn(ui_text('noticeui.unwatched'), self.texts()[0])
        self.desk.dialog.close()
        self.facade.broken = False
        self.facade.board_state = 'WAITING'  # it knows nothing yet
        self.step(3)
        self.assertIn(ui_text('noticeui.badge_urgent').format(1), self.desk.badge.text())
        self.facade.board_state = 'RECORDING'
        self.step(3)
        self.assert_nothing_left()
        self.assertEqual(self.toaster.sent, [])  # nobody saw it recover

    def test_the_owner_acknowledges_it_once_and_it_does_not_come_back(self):
        self.leave_urgent()
        self.desk.open()
        self.app.processEvents()
        self.click(self.desk.dialog.left.button)
        self.assertEqual(self.left(), [])
        self.assertIs(self.app.focusWidget(), self.desk.dialog.close_button)
        self.desk.dialog.close()
        for _ in range(5):
            self.step()
            self.assert_nothing_left()
        self.facade.current = (notice('EXIT_UNSENT', position='YES'),)
        change_book(self, 'first')
        self.step()
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))  # it is still going on there
        self.facade.current = ()
        change_book(self, 'other')
        self.step()
        self.assert_only_left('notice.what.exit_unsent')  # going on again after he had seen it: news
        self.assertEqual(self.facade.commands, [])

    def test_the_count_and_what_is_apart_are_never_added(self):
        self.leave_urgent()
        self.facade.current = (notice('ORDER_UNKNOWN'),)
        self.step()
        expected = ui_text('noticeui.head').format(ui_text('noticeui.badge_urgent').format(1), ui_text('noticeui.badge_left').format(1))
        self.assertEqual(self.desk.badge.text(), expected)
        self.assertEqual(self.window.notice_entry.text(), ui_text('noticeui.entry_count').format(1))

    def test_what_is_apart_keeps_its_place_and_focus_while_it_is_read_again(self):
        self.facade.current = tuple(notice('ORDER_UNKNOWN', identity=f'n{index}', at=START - index * MINUTE) for index in range(12))
        change_book(self, 'first')
        self.step()
        self.facade.current = ()
        change_book(self, 'other')
        self.step()
        self.desk.open()
        self.app.processEvents()
        listed = self.desk.dialog.left.list
        listed.setFocus()
        listed.verticalScrollBar().setValue(200)
        self.app.processEvents()
        self.assertEqual(listed.verticalScrollBar().value(), 200)
        for _ in range(3):
            self.step(3)
        self.assertEqual(listed.verticalScrollBar().value(), 200)
        self.assertIs(self.app.focusWidget(), listed)

    def test_accounts_of_one_broker_connection_share_their_engine(self):
        state = self.window.state
        self.facade.current = (notice('EXIT_UNSENT', position='YES'),)
        self.facade.board_state = 'STOPPED'
        self.step()
        self.step()
        told = len(self.toaster.sent)
        self.window.state = replace(state, context_epoch=state.context_epoch + 1, context_id='other')
        self.step(1)
        self.assertEqual(len(self.toaster.sent), told)  # neither again nor as recovered
        self.assertEqual(self.desk.left_notices(), ((), ()))
        self.assertIn(ui_text('noticeui.badge_urgent').format(1), self.desk.badge.text())
        self.facade.board_state, self.facade.current = 'RECORDING', (notice('EXIT_UNSENT', position='YES', ended=START + MINUTE),)
        self.step()
        self.assert_nothing_left()

    def test_a_silent_engine_does_not_recover_because_another_one_answers(self):
        change_book(self, 'first')
        self.step(1)
        self.facade.broken = True
        for _ in range(7):
            self.step(3)
        self.assertEqual(len(self.toaster.sent), 1)
        self.facade.broken = False
        change_book(self, 'other')
        self.step()
        self.step()
        self.assertEqual(len(self.toaster.sent), 1)
        self.assert_only_left('notice.what.engine_silent')
        change_book(self, 'first')
        self.step()
        self.step()
        self.assertEqual(len(self.toaster.sent), 2)
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.what.engine_silent')), self.toaster.sent[1].body)
        self.assert_nothing_left()

    def test_a_notice_that_vanishes_from_the_engine_without_ending_is_not_lost(self):
        self.facade.current = (notice('LEDGER_FAILED'), notice('MARKET_INTERRUPTED'))
        self.step()
        self.facade.current = ()
        self.facade.board_state = 'WAITING'  # started again: it knows nothing yet
        self.step()
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))
        self.facade.board_state = 'RECORDING'
        self.step()
        self.assert_only_left('notice.what.ledger_failed', 'noticeui.gone_state')
        self.assertFalse(any(ui_text('notice.recovered').format('') in toast.body for toast in self.toaster.sent))
        self.facade.current = (notice('LEDGER_FAILED'),)
        self.step()
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))
        self.facade.current = ()
        self.step()
        self.desk.open()
        self.click(self.desk.dialog.left.button)
        self.desk.dialog.close()
        self.assert_nothing_left()

    def test_switching_account_or_environment_without_epoch_bump_still_changes_book(self):
        self.step(1)
        self.facade.broken = True
        for _ in range(7):
            self.step(3)
        self.assertEqual(len(self.toaster.sent), 1)
        self.facade.broken = False
        self.window.state = replace(self.window.state, environment=Environment.BROKER_SIMULATION, account_ref='other-acct')
        self.facade.engine = 'other'
        self.step()
        self.assertEqual(len(self.toaster.sent), 1)
        self.assert_only_left('notice.what.engine_silent')

    def test_a_halt_goes_with_the_engine_that_was_left(self):
        state = self.window.state
        lot = replace(state.positions[0], quantity=1000)
        self.window.state = replace(state, positions=(lot,), financial_facts_verified=True)
        self.facade.board_state = 'STOPPED'
        change_book(self, 'first')
        self.step()
        self.facade.board_state = 'RECORDING'
        change_book(self, 'other')
        self.step()
        self.assert_only_left('notice.state.stopped')
        change_book(self, 'first')
        self.step()
        self.step()
        self.assertIn(ui_text('notice.recovered').format(ui_text('notice.state.stopped')), self.toaster.sent[-1].body)
        self.assert_nothing_left()

    def test_an_answer_while_the_engine_closes_down_is_not_taken(self):
        self.step(1)
        taken = self.desk.board
        self.facade.current = (notice('ORDER_UNKNOWN'),)
        self.window._operation = SimpleNamespace(command=SimpleNamespace(action=UiAction.SHUTDOWN_ENGINE))
        self.addCleanup(setattr, self.window, '_operation', None)
        self.desk._fetch(NoticeQuery('CURRENT'), self.desk._current_read)  # left just before the change began
        self.pump()
        self.assertIs(self.desk.board, taken)
        self.assertEqual(self.toaster.sent, [])
        self.window._operation = None
        self.step(1)  # refused after all: asked again at once
        self.assertEqual(len(self.toaster.sent), 1)

    def test_refusals_without_end_say_that_nothing_is_watched(self):
        self.step(1)
        original = self.facade.notices

        def notices(query):
            raise DomainError('state_conflict', 'context changed during read')

        self.facade.notices = notices
        for _ in range(19):  # refused from the third second on
            self.step(1)
        self.assertEqual(self.toaster.sent, [])
        self.step(1)
        (toast,) = self.toaster.sent
        self.assertIn(ui_text('noticeui.reads_refused'), toast.body)
        self.assertNotIn(ui_text('notice.what.engine_silent'), toast.body)
        self.assertIn(ui_text('noticeui.badge_off'), self.desk.badge.text())
        self.desk.open()
        self.assertIn(ui_text('noticeui.reads_refused'), self.desk.dialog.state.text())
        self.assertNotIn(ui_text('notice.state.recording'), self.desk.dialog.state.text())
        self.assertIn(ui_text('noticeui.reads_refused'), self.window.daily_summary.note.text())
        self.desk.dialog.close()
        self.facade.notices = original
        self.step(1)
        self.step(6)
        self.assertEqual(len(self.toaster.sent), 2)
        self.assertFalse(self.desk.badge.isVisible())

    def test_state_conflict_is_not_silence_and_asks_again_without_waiting(self):
        self.step(1)
        conflicts = {'CURRENT': 6, 'SUMMARY': 1, 'HISTORY': 1}
        asked = []
        original = self.facade.notices

        def notices(query):
            asked.append(query.kind)
            if conflicts.get(query.kind, 0) > 0:
                conflicts[query.kind] -= 1
                raise DomainError('state_conflict', 'context changed during read')
            return original(query)

        self.facade.notices = notices
        for _ in range(6):
            self.step(3)
        self.assertEqual(self.toaster.sent, [])
        self.assertFalse(self.desk.failed)
        self.step(1)  # asks again immediately without waiting CURRENT_SECONDS
        self.assertEqual(self.toaster.sent, [])
        self.assertEqual(asked.count('CURRENT'), 7)
        self.desk.open()
        self.click(self.desk.dialog.history)
        self.step(1)
        self.assertFalse(self.desk.history_failed)
        self.step(1)
        self.assertIsNotNone(self.desk.history)

    def test_a_question_that_is_always_refused_does_not_keep_the_others_waiting(self):
        original = self.facade.notices

        def notices(query):
            if query.kind == 'SUMMARY':
                raise DomainError('state_conflict', 'context changed during read')
            return original(query)

        self.facade.notices = notices
        self.desk.open()
        self.desk.dialog.history.setChecked(True)
        for _ in range(12):
            self.step(3)
        self.assertIsNotNone(self.desk.history)
        self.assertEqual(self.toaster.sent, [])  # the notices themselves are read

    def test_never_more_than_one_notices_request_at_a_time(self):
        from threading import Lock
        from time import sleep

        lock, active, peak = Lock(), [0], [0]
        original = self.facade.notices

        def notices(query):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            sleep(0.03)
            try:
                return original(query)
            finally:
                with lock:
                    active[0] -= 1

        self.facade.notices = notices
        self.desk.open()
        self.desk.dialog.history.setChecked(True)
        self.step()
        self.assertEqual(peak[0], 1)
        self.assertEqual(set(query.kind for query in self.facade.queries), {'CURRENT', 'SUMMARY', 'HISTORY'})


class Host(Facade):
    """One engine with a book, notices and a broker connection of its own, behind the real CompositeFacade."""

    def __init__(self, name, environment=Environment.LOCAL):
        super().__init__()
        self.state = replace(support.state_fixture(), environment=environment, account_ref='account-' + name)
        self.refuses = False

    def execute(self, command):
        self.commands.append(command)
        view = self.state.sinopac_connection
        if command.action is UiAction.DISCONNECT_SINOPAC:
            self.state = replace(self.state, sinopac_connection=replace(view, phase='DISCONNECTED', revision=view.revision + 1))
            return UiReceipt(True, 'completed', '')
        if command.action is not UiAction.SAVE_AND_CONNECT_SINOPAC or self.refuses:
            return UiReceipt(False, 'validation_failed', '')
        target = command.sinopac_settings.environment
        view = replace(view, generation=f'login-{id(self)}', revision=view.revision + 1, environment=target, phase='CONNECTED')
        self.state = replace(self.state, sinopac_connection=view)
        return UiReceipt(True, 'connection_pending', '')

    def hold(self):
        lot = replace(self.state.positions[0], quantity=1000)
        self.state = replace(self.state, positions=(lot,), financial_facts_verified=True)

    def flat(self, *, accounts=None, connection_accounts=()):
        names = (self.state.account_ref,) if accounts is None else accounts
        views = tuple(replace(self.state.accounts[0], account_ref=name, environment=self.state.environment) for name in names)
        connection = replace(self.state.sinopac_connection, accounts=connection_accounts)
        self.state = replace(
            self.state,
            positions=(),
            orders=(),
            accounts=views,
            financial_facts_verified=True,
            reconciliation=(),
            reconciliation_verified=True,
            sinopac_connection=connection,
        )


class Ports:
    def __init__(self):
        self.books = {'a': Host('a'), 'b': Host('b')}
        self.hosts = {environment: Host(environment.value, environment) for environment in (Environment.BROKER_SIMULATION, Environment.LIVE)}
        self.extra_accounts: dict[str, tuple[str, ...]] = {}
        self.restored = None

    def list_contexts(self):
        return tuple(
            ContextOption(key, key, book.state.environment, self.extra_accounts.get(key, (book.state.account_ref,))) for key, book in self.books.items()
        )

    def open_context(self, context_id, account_ref):
        return self.books[context_id]

    def persist_selection(self, context_id, account_ref):
        pass

    def open_sinopac(self, environment):
        return self.hosts[environment]

    def current_sinopac(self):
        return self.restored


class AnsweringEngineTests(DeskCase):
    """Whose answer it is comes from the facade that asked: with the real CompositeFacade between the window and the engines."""

    left = BookChangeTests.left
    ports = None

    def world(self, *, restored=False):
        if self.ports is not None:  # a window of its own for every case
            self.tearDown()
            self.setUp()
        self.ports = Ports()
        self.a, self.b = self.ports.books['a'], self.ports.books['b']
        self.simulation, self.live = self.ports.hosts.values()
        self.ports.restored = self.simulation if restored else None
        self.selection = self.window.facade = CompositeFacade(self.ports, 'a', self.a)
        self.show_state()
        self.step(1)
        self.desk._left.clear()  # the engine of the window this case began with

    def show_state(self):
        self.window.apply_state(self.selection.snapshot())

    def connect(self, environment=Environment.BROKER_SIMULATION):
        state = self.selection.snapshot()
        view = state.sinopac_connection
        command = UiCommand(
            UiAction.SAVE_AND_CONNECT_SINOPAC,
            state.version,
            sinopac_settings=SinopacConnectionSettings(environment=environment),
            connection_revision=view.revision,
            connection_generation=view.generation,
            context_id=state.context_id,
            context_epoch=state.context_epoch,
        )
        receipt = self.selection.execute(command)
        self.show_state()
        return receipt

    def switch(self, context_id):
        state, target = self.selection.snapshot(), self.ports.books[context_id].state
        command = UiCommand(
            UiAction.SWITCH_CONTEXT,
            state.version,
            context_id=context_id,
            environment=target.environment,
            account_ref=target.account_ref,
            context_epoch=state.context_epoch,
        )
        self.assertTrue(self.selection.execute(command).accepted)
        self.show_state()

    def steps(self, count=4):
        for _ in range(count):
            self.step(3)

    def assert_apart(self, what, state):
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_left').format(1))
        self.desk.open()
        (entry,) = self.left()
        self.assertIn(ui_text(what), entry)
        self.assertIn(ui_text(state), entry.split('\n')[0])
        self.assertNotIn(ui_text(what), '\n'.join(self.texts()))
        self.desk.dialog.close()

    def recoveries(self):
        return [toast for toast in self.toaster.sent if toast.recovered]

    def test_an_urgent_one_outlives_a_first_connection_that_is_refused_while_another_account_is_shown(self):
        for refuses, seen in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(refuses=refuses, seen=seen):  # seen: the timer ran between the two changes
                self.world()
                self.a.current = (notice('EXIT_UNSENT', position='YES'),)
                self.steps()
                self.switch('b')
                self.steps()
                self.assert_apart('notice.what.exit_unsent', 'noticeui.left_state')
                self.simulation.refuses = refuses
                self.assertEqual(self.connect().accepted, not refuses)
                if seen:
                    self.steps()
                    self.assert_apart('notice.what.exit_unsent', 'noticeui.left_state')
                self.switch('a')
                self.steps()  # the host answers now, and has never heard of it
                self.assert_apart('notice.what.exit_unsent', 'noticeui.gone_state')
                self.assertEqual(self.recoveries(), [])

    def test_another_engine_that_is_well_is_no_recovery_of_the_one_before(self):
        def silent(engine):
            engine.broken = True

        def halted(engine):
            engine.hold()
            engine.board_state = 'STOPPED'

        for name, trouble, what in (('silent', silent, 'notice.what.engine_silent'), ('halted', halted, 'notice.state.stopped')):
            for connected in (False, True):
                with self.subTest(name, connected=connected):
                    self.world()
                    if connected:
                        self.connect()
                    self.toaster.sent.clear()
                    trouble(self.simulation if connected else self.a)
                    self.show_state()
                    self.steps(8)
                    self.assertEqual([toast.urgent for toast in self.toaster.sent], [True])
                    self.assertTrue(self.connect(Environment.LIVE if connected else Environment.BROKER_SIMULATION).accepted)
                    self.steps(8)
                    self.assertEqual(self.recoveries(), [])
                    self.assert_apart(what, 'noticeui.gone_state')
                    if connected:  # back to the one it is about: now it can be told
                        self.simulation.broken, self.simulation.board_state = False, 'RECORDING'
                        self.connect()
                        self.steps()
                        self.assertEqual(len(self.recoveries()), 1)
                        self.assertFalse(self.desk.badge.isVisible())

    def test_accounts_behind_one_host_share_its_notices_before_any_login(self):
        self.world(restored=True)
        self.assertEqual(self.window.state.sinopac_connection.generation, '')
        self.simulation.hold()
        self.simulation.current, self.simulation.board_state = (notice('EXIT_UNSENT', position='YES'),), 'STOPPED'
        self.steps()
        told = len(self.toaster.sent)
        self.assertEqual(told, 2)
        self.switch('b')
        self.steps()
        self.assertEqual(len(self.toaster.sent), told)
        self.assertEqual(self.desk.left_notices(), ((), ()))
        self.simulation.board_state, self.simulation.current = 'RECORDING', (notice('EXIT_UNSENT', position='YES', ended=START + MINUTE),)
        self.steps(6)
        self.assertEqual(len(self.recoveries()), 2)
        self.assertFalse(self.desk.badge.isVisible())

    def test_a_restarted_engine_that_knows_nothing_of_an_urgent_one_does_not_end_it(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.world()
                self.a.current = (notice('EXIT_UNSENT', position='YES'),)
                self.steps()
                self.switch('b')
                self.steps()
                self.a.current = ()
                self.a.run = 'private-run-2' if restarted else self.a.run
                self.a.board_state = 'WAITING'
                self.switch('a')
                self.steps()
                self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))
                self.a.board_state = 'RECORDING'
                self.steps()
                if restarted:
                    self.assert_apart('notice.what.exit_unsent', 'noticeui.gone_state')
                    self.switch('b')  # and it is not forgotten on the way there and back
                    self.steps()
                    self.switch('a')
                    self.steps()
                    self.assert_apart('notice.what.exit_unsent', 'noticeui.gone_state')
                else:  # the same start of it says that it is over
                    self.assertFalse(self.desk.badge.isVisible())

    def test_an_engine_left_again_before_it_answered_loses_nothing(self):
        self.world()
        self.a.current = (notice('EXIT_UNSENT', position='YES'),)
        self.steps()
        self.switch('b')
        self.steps()
        self.a.broken = True
        self.switch('a')
        self.step(1)
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(1))
        self.switch('b')
        self.steps()
        self.assert_apart('notice.what.exit_unsent', 'noticeui.left_state')

    def test_what_was_seen_and_goes_on_again_is_told_when_it_vanishes(self):
        self.world()
        self.a.current = (notice('EXIT_UNSENT', position='YES'),)
        self.steps()
        self.switch('b')
        self.steps()
        self.desk.open()
        self.click(self.desk.dialog.left.button)
        self.desk.dialog.close()
        self.assertFalse(self.desk.badge.isVisible())
        self.switch('a')
        self.steps()
        self.a.current = ()
        self.steps()
        self.assert_apart('notice.what.exit_unsent', 'noticeui.gone_state')

    def test_an_answer_of_the_engine_between_two_selections_is_not_taken(self):
        self.world()
        self.selection.notices = lambda query: self.b.notices(query)  # asked again there, and the selection is back meanwhile
        self.b.current = (notice('ORDER_UNKNOWN'),)
        self.steps()
        self.assertEqual(self.toaster.sent, [])
        del self.selection.notices
        self.a.current = (notice('LEDGER_FAILED'),)
        self.step(1)
        self.assertEqual(len(self.toaster.sent), 1)

    def test_a_change_of_account_that_never_ends_hides_neither_what_is_urgent_nor_the_silence(self):
        self.world()
        self.window._operation = SimpleNamespace(command=SimpleNamespace(action=UiAction.SWITCH_CONTEXT))
        self.a.current = (notice('EXIT_UNSENT', position='YES'),)
        self.steps(2)
        self.assertEqual(len(self.toaster.sent), 1)  # the engine still selected answers as before
        self.a.broken = True
        self.steps(97)
        self.assertEqual(len(self.toaster.sent), 1)  # 297 s: another engine may still be starting
        self.steps(8)
        self.assertIn(ui_text('notice.what.engine_silent'), self.toaster.sent[-1].body)
        self.window._operation = SimpleNamespace(command=SimpleNamespace(action=UiAction.SHUTDOWN_ENGINE))  # another one, with a time of its own
        self.assertIs(self.desk._changing(), UiAction.SHUTDOWN_ENGINE)
        self.window._operation = None

    def test_who_answers_is_never_shown_or_told(self):
        self.world()
        self.a.current = (notice('EXIT_UNSENT', position='YES'),)
        self.steps()
        self.connect()
        self.steps()
        self.desk.open()
        shown = [*self.texts(), *self.left(), self.desk.badge.text(), self.desk.badge.toolTip(), self.desk.badge.accessibleName()]
        shown += [self.desk.dialog.state.text(), self.desk.dialog.problems.text(), *(toast.title + toast.body for toast in self.toaster.sent)]
        self.assertNotIn('private-', ''.join(shown))
        self.assertEqual([command.action for host in (self.a, self.b) for command in host.commands], [])

    def _run_twenty_two_minutes(self):
        for _ in range(44):
            self.step(30)

    def _assert_urgent_unknown_halt(self):
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [True, True, True])
        for toast in self.toaster.sent:
            lines = toast.body.splitlines()
            self.assertIn(ui_text('notice.position.unknown'), lines)
            self.assertNotIn(ui_text('notice.position.no'), lines)
        self.assertEqual(self.desk.badge.property('tone'), 'danger')
        self.desk.open()
        (entry,) = self.texts()
        lines = entry.splitlines()
        self.assertIn(ui_text('notice.level.urgent'), entry)
        self.assertIn(ui_text('noticeui.line_position').format(ui_text('notice.position.unknown')), lines)
        self.assertNotIn(ui_text('noticeui.line_position').format(ui_text('notice.position.no')), lines)
        self.desk.dialog.close()

    def test_a_flat_screen_account_of_another_engine_never_downgrades_a_halt(self):
        self.world()
        self.a.flat()
        self.simulation.hold()
        self.connect()
        self.steps()
        self.simulation.board_state = 'STOPPED'
        self._run_twenty_two_minutes()
        self._assert_urgent_unknown_halt()

    def test_a_flat_account_on_the_answering_host_is_unknown_when_that_host_has_another_account(self):
        other = 'account-BROKER_SIMULATION-futures'
        sim_accounts = (
            SinopacAccountView('account-BROKER_SIMULATION', 'Stock *1234', Market.STOCK, True, True),
            SinopacAccountView(other, 'Futures *5678', Market.INDEX_FUTURE, True, False),
        )
        for how in ('accounts', 'context', 'connection'):
            with self.subTest(how=how):
                self.world()
                self.ports.books['sim'] = self.simulation
                if how == 'accounts':
                    self.simulation.flat(accounts=('account-BROKER_SIMULATION', other))
                elif how == 'context':
                    self.simulation.flat()
                    self.ports.extra_accounts['sim'] = ('account-BROKER_SIMULATION', other)
                else:
                    self.simulation.flat(connection_accounts=sim_accounts)
                self.connect()
                self.switch('sim')
                self.steps()
                self.simulation.board_state = 'STOPPED'
                self._run_twenty_two_minutes()
                self._assert_urgent_unknown_halt()

    def test_an_old_flat_screen_cannot_clear_a_halt_while_the_book_changes(self):
        for action in (UiAction.SWITCH_CONTEXT, UiAction.SAVE_AND_CONNECT_SINOPAC, UiAction.SELECT_SINOPAC_ACCOUNTS):
            with self.subTest(action=action):
                self.world()
                lot = replace(self.a.state.positions[0], quantity=1000)
                self.a.flat()
                self.show_state()
                self.steps()
                self.window._operation = SimpleNamespace(command=SimpleNamespace(action=action))
                self.a.board_state = 'STOPPED'
                try:
                    self.steps()
                    self.assertEqual(self.desk.halt.notice.position, 'UNKNOWN')
                finally:
                    self.window._operation = None
                self.steps()
                self.assertEqual(self.desk.halt.notice.position, 'UNKNOWN')
                initial = self.desk.halt.notice
                sent = len(self.toaster.sent)
                self.assertEqual(sent, 1)
                self.a.state = replace(self.a.state, positions=(lot,))
                self.show_state()
                self.steps()
                self.assertEqual(self.desk.halt.notice.position, 'YES')
                self.assertEqual(self.desk.halt.notice.level, 'URGENT')
                self.assertEqual(self.desk.halt.notice.notice_id, initial.notice_id)
                self.assertEqual(self.desk.halt.notice.notified_at, initial.notified_at)
                self.assertEqual(len(self.toaster.sent), sent)

    def test_no_broker_account_list_is_not_proof_of_a_flat_book(self):
        self.world()
        self.ports.books['sim'] = self.simulation
        self.simulation.flat()
        self.connect()
        self.switch('sim')
        self.steps()
        self.simulation.board_state = 'STOPPED'
        self._run_twenty_two_minutes()
        self._assert_urgent_unknown_halt()

    def test_a_halt_is_a_single_warning_only_when_the_answering_engine_is_certainly_flat(self):
        for broker in (False, True):
            with self.subTest(broker=broker):
                self.world()
                if broker:
                    self.ports.books['sim'] = self.simulation
                    sole = SinopacAccountView(self.simulation.state.account_ref, 'Stock *1234', Market.STOCK, True, True)
                    self.simulation.flat(connection_accounts=(sole,))
                    self.connect()
                    self.switch('sim')
                    host = self.simulation
                else:
                    self.a.flat()
                    self.show_state()
                    host = self.a
                self.steps()
                host.board_state = 'STOPPED'
                self._run_twenty_two_minutes()
                self.assertEqual([toast.urgent for toast in self.toaster.sent], [False])
                self.assertIn(ui_text('notice.position.no'), self.toaster.sent[0].body)
                self.assertEqual(self.desk.badge.property('tone'), 'warning')
                self.desk.open()
                (entry,) = self.texts()
                self.assertIn(ui_text('notice.level.warning'), entry)
                self.assertIn(ui_text('notice.position.no'), entry)
                self.desk.dialog.close()

    def test_a_halt_with_a_visible_position_stays_urgent_with_yes(self):
        for another_account in (False, True):
            with self.subTest(another_account=another_account):
                self.world()
                self.a.hold()
                if another_account:
                    self.ports.extra_accounts['a'] = ('account-a', 'account-a-other')
                self.show_state()
                self.steps()
                self.a.board_state = 'STOPPED'
                self._run_twenty_two_minutes()
                self.assertEqual([toast.urgent for toast in self.toaster.sent], [True, True, True])
                for toast in self.toaster.sent:
                    self.assertIn(ui_text('notice.position.yes'), toast.body)
                self.desk.open()
                (entry,) = self.texts()
                self.assertIn(ui_text('notice.level.urgent'), entry)
                self.assertIn(ui_text('notice.position.yes'), entry)
                self.desk.dialog.close()

    def test_a_local_position_appearing_while_watching_halted_broker_simulation_stays_unknown(self):
        self.world()
        lot = replace(self.a.state.positions[0], quantity=1000)
        sole = SinopacAccountView(self.simulation.state.account_ref, 'Stock *1234', Market.STOCK, True, True)
        self.a.flat()
        self.simulation.flat(connection_accounts=(sole,))
        self.show_state()
        self.connect()
        self.steps()
        self.simulation.board_state = 'STOPPED'
        self.steps()
        self.assertEqual((self.desk.halt.notice.level, self.desk.halt.notice.position), ('URGENT', 'UNKNOWN'))
        self.assertEqual(len(self.toaster.sent), 1)
        # Local screen gains a position without changing the selected broker simulation engine.
        self.a.state = replace(self.a.state, positions=(lot,))
        self.show_state()
        self.steps()
        for _ in range(20):
            self.step(30)
        self.assertEqual((self.desk.halt.notice.level, self.desk.halt.notice.position), ('URGENT', 'UNKNOWN'))
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [True, True])
        for toast in self.toaster.sent:
            lines = toast.body.splitlines()
            self.assertIn(ui_text('notice.position.unknown'), lines)
            self.assertNotIn(ui_text('notice.position.yes'), lines)
            self.assertNotIn(ui_text('notice.position.no'), lines)
        self.desk.open()
        (entry,) = self.texts()
        lines = entry.splitlines()
        self.assertIn(ui_text('notice.level.urgent'), entry)
        self.assertIn(ui_text('noticeui.line_position').format(ui_text('notice.position.unknown')), lines)
        self.assertNotIn(ui_text('noticeui.line_position').format(ui_text('notice.position.yes')), lines)
        self.assertNotIn(ui_text('noticeui.line_position').format(ui_text('notice.position.no')), lines)
        self.desk.dialog.close()

    def test_a_visible_position_on_the_same_multi_account_engine_upgrades_an_unknown_halt_to_yes(self):
        self.world()
        self.ports.books['sim'] = self.simulation
        lot = replace(self.simulation.state.positions[0], quantity=1000)
        other = 'account-BROKER_SIMULATION-futures'
        sim_accounts = (
            SinopacAccountView(self.simulation.state.account_ref, 'Stock *1234', Market.STOCK, True, True),
            SinopacAccountView(other, 'Futures *5678', Market.INDEX_FUTURE, True, False),
        )
        self.simulation.flat(accounts=(self.simulation.state.account_ref, other), connection_accounts=sim_accounts)
        self.ports.extra_accounts['sim'] = (self.simulation.state.account_ref, other)
        self.connect()
        self.switch('sim')
        self.steps()
        self.simulation.board_state = 'STOPPED'
        self.steps()
        initial = self.desk.halt.notice
        self.assertEqual((initial.level, initial.position), ('URGENT', 'UNKNOWN'))
        self.assertEqual(len(self.toaster.sent), 1)
        self.simulation.state = replace(self.simulation.state, positions=(lot,))
        self.show_state()
        self.steps()
        self.assertEqual(self.desk.halt.notice.position, 'YES')
        self.assertEqual(self.desk.halt.notice.level, 'URGENT')
        self.assertEqual(self.desk.halt.notice.notice_id, initial.notice_id)
        self.assertEqual(self.desk.halt.notice.notified_at, initial.notified_at)
        self.assertEqual(len(self.toaster.sent), 1)
        for _ in range(20):
            self.step(30)
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [True, True])
        self.assertIn(ui_text('notice.position.yes'), self.toaster.sent[-1].body.splitlines())
        self.desk.open()
        (entry,) = self.texts()
        self.assertIn(ui_text('noticeui.line_position').format(ui_text('notice.position.yes')), entry.splitlines())
        self.desk.dialog.close()

    def test_an_acknowledged_desktop_notice_seen_going_on_again_returns_when_left_again(self):
        for kind, what in (
            ('halted', 'notice.state.stopped'),
            ('silent', 'notice.what.engine_silent'),
            ('refused', 'noticeui.reads_refused'),
        ):
            with self.subTest(kind=kind):
                self.world()
                if kind == 'halted':
                    self.a.hold()
                    self.show_state()
                    self.a.board_state = 'STOPPED'
                    self.steps()
                elif kind == 'silent':
                    self.a.broken = True
                    self.steps(8)
                else:

                    def refuse(_query):
                        raise DomainError('state_conflict', 'context changed during read')

                    self.a.notices = refuse
                    for _ in range(20):
                        self.step(1)
                self.switch('b')
                self.steps()
                self.assert_apart(what, 'noticeui.left_state')
                self.desk.open()
                self.click(self.desk.dialog.left.button)
                self.desk.dialog.close()
                self.assertFalse(self.desk.badge.isVisible())
                self.switch('a')
                if kind == 'refused':
                    self.step(1)
                else:
                    self.steps()
                self.switch('b')
                self.steps()
                self.assert_apart(what, 'noticeui.left_state')


class IpcIdentityTests(unittest.TestCase):
    """What the client of a real engine tells about it via authenticated local IPC."""

    @contextmanager
    def _start_endpoint(self, folder: Path):
        from multiprocessing.connection import Client, Listener
        from threading import Thread
        from uuid import uuid4

        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.unix_socket import unix_endpoint

        family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
        endpoint_context = nullcontext() if os.name == 'nt' else unix_endpoint(folder)
        with endpoint_context as endpoint:
            address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else endpoint.address
            key = os.urandom(32)
            listener = Listener(address, family=family, backlog=16)
            try:
                if endpoint is not None:
                    endpoint.secure()
                handlers = server._Handlers(SimpleNamespace(), key)
                closed = Event()

                def accept():
                    while not closed.is_set():
                        try:
                            connection = listener.accept()
                        except (OSError, EOFError):
                            continue
                        if closed.is_set():
                            connection.close()
                            return
                        handlers.start(connection)

                acceptor = Thread(target=accept, daemon=True)
                started = False
                try:
                    acceptor.start()
                    started = True
                    yield ipc.Session(address, family, key, os.getpid())
                finally:
                    closed.set()
                    try:
                        if started or acceptor.is_alive():
                            try:
                                with Client(address, family=family):
                                    pass
                            except (OSError, EOFError):
                                pass
                            acceptor.join(5)
                    finally:
                        handlers.join()
            finally:
                listener.close()

    def test_the_engine_is_the_same_for_every_facade_of_it_and_the_run_changes_with_every_start(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade

        def dispatch(_bundle, request, _executed=None):
            return Response(request.request_id, notices=NoticeBoard('RECORDING'))

        with tempfile.TemporaryDirectory() as folder, patch.object(server, '_dispatch', dispatch), ExitStack() as endpoints:
            root = Path(folder)
            (root / 'other').mkdir()
            first, second = ipc.IpcFacade(root), ipc.IpcFacade(root / 'other' / '..', account_ref='local-futures')
            other = ipc.IpcFacade(root / 'other')
            ctx = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
            started = endpoints.enter_context(self._start_endpoint(root))
            again = endpoints.enter_context(self._start_endpoint(root))
            same_address = replace(started, process_id=started.process_id + 1)

            with patch.object(ipc, 'read_session', return_value=started):
                board = first.notices(NoticeQuery())
                self.assertEqual(board, second.notices(NoticeQuery()))
                self.assertEqual(board, ctx.notices(NoticeQuery()))
            self.assertEqual((board.engine, first.notice_source()), (first.notice_source(), second.notice_source()))
            self.assertNotEqual(first.notice_source(), other.notice_source())

            runs = set()
            for session in (started, again, same_address):
                with patch.object(ipc, 'read_session', return_value=session):
                    runs.add(first.notices(NoticeQuery()).run)
            self.assertEqual(len(runs), 3)
            for private in (folder, root.name, started.address, str(started.process_id)):
                self.assertNotIn(private, board.engine)
                self.assertNotIn(private, board.run)

            # Delayed replacement between authenticated request and post-check fails closed.
            with patch.object(ipc, 'read_session', side_effect=[started, again]), self.assertRaises(DomainError) as refused:
                first.notices(NoticeQuery())
            self.assertEqual(refused.exception.code, 'state_conflict')

            # Metadata-only mocked request without authentic session capture fails closed.
            with (
                patch.object(ipc, 'read_session', return_value=started),
                patch.object(ipc.IpcFacade, 'request', return_value=Response('r', notices=NoticeBoard('RECORDING'))),
                self.assertRaises(DomainError) as unauth,
            ):
                first.notices(NoticeQuery())
            self.assertEqual(unauth.exception.code, 'state_conflict')


class ToastQueueTests(unittest.TestCase):
    def fill(self, *rows):
        queue, rules = ToastQueue(), ToastRules(START)
        queue.update(rows, rules.take(rows))
        return queue, rules

    def test_what_recovered_while_it_waited_is_only_told_as_recovered(self):
        row, other = notice('EXIT_UNSENT', position='YES'), notice('ORDER_UNKNOWN', at=START + MINUTE)
        queue, rules = self.fill(row, other)
        over = replace(row, ended_at=START + 2 * MINUTE)
        queue.update((over, other), rules.take((over, other)))
        first, second = queue.take(), queue.take()
        self.assertEqual((first.notice_id, first.urgent), (other.notice_id, True))
        self.assertEqual((second.notice_id, second.recovered), (row.notice_id, True))
        self.assertEqual(len(queue), 0)

    def test_what_got_another_name_is_not_told_and_what_the_close_left_open_is(self):
        for unresolved in (False, True):
            row = notice('EXIT_UNSENT', position='YES')
            queue, rules = self.fill(row)
            over = replace(row, ended_at=START + MINUTE, superseded=True, unresolved=unresolved)
            queue.update((over,), rules.take((over,)))
            self.assertEqual(len(queue), int(unresolved))

    def test_a_repeat_takes_the_place_of_the_one_still_waiting(self):
        row = notice('EXIT_UNSENT', position='YES')
        queue, rules = self.fill(row)
        again = replace(row, notified_at=START + 10 * MINUTE)
        queue.update((again,), rules.take((again,)))
        self.assertEqual(len(queue), 1)

    def test_more_than_three_become_one_that_names_the_newest_urgent_one_and_counts_the_others(self):
        rows = [notice('EXIT_UNSENT', identity=f'n{index}', at=START + index * timedelta(seconds=1), position='YES') for index in range(300)]
        newest = notice('LEDGER_FAILED', at=START + 10 * MINUTE)
        warning = notice('MARKET_INTERRUPTED', at=START + 11 * MINUTE)
        over = notice('ORDER_UNKNOWN', ended=START + 12 * MINUTE)
        silent = notice(ENGINE_SILENT, identity='desktop:x', ended=START + 12 * MINUTE)
        queue, _ = self.fill(*rows, newest, warning, over, silent)
        toast = queue.take()
        self.assertEqual(len(queue), 0)
        self.assertTrue(toast.urgent)
        for part in (what_text(newest), action_text(newest.action_code), ui_text('noticeui.toast_more').format(300, 1, 2), ui_text('noticeui.silent_over')):
            self.assertIn(part, toast.body)
        only_over = [replace(row, ended_at=START + MINUTE) for row in rows[:4]]
        queue, _ = self.fill(*only_over)
        self.assertIn(ui_text('noticeui.toast_more').format(0, 0, 3), queue.take().body)
        queue, _ = self.fill(*rows[:3])
        self.assertNotIn(ui_text('noticeui.toast_more')[:4], queue.take().body)
        self.assertEqual(len(queue), 2)


class ManyUrgentTests(DeskCase):
    def test_a_new_urgent_one_is_told_soon_among_hundreds_and_the_list_keeps_them_all(self):
        rows = tuple(notice('EXIT_UNSENT', identity=f'n{index}', at=START + timedelta(milliseconds=index), position='YES') for index in range(300))
        self.facade.current = rows
        self.step(1)
        self.facade.current = (*rows, notice('LEDGER_FAILED', at=START + timedelta(seconds=2)))
        self.step(5)
        self.assertEqual(len(self.toaster.sent), 2)
        self.assertIn(ui_text('notice.what.ledger_failed'), self.toaster.sent[-1].body)
        self.assertEqual(self.desk.badge.text(), ui_text('noticeui.badge_urgent').format(301))
        self.desk.open()
        self.assertEqual(len(self.texts()), 301)

    def test_a_summary_that_is_refused_does_not_put_off_the_silence_of_the_notices(self):
        self.step(1)

        def notices(query):
            if query.kind == 'CURRENT':
                raise ConnectionError('private detail')
            raise DomainError('state_conflict', 'context changed during read')

        self.facade.notices = notices
        self.desk.open()
        self.desk.dialog.history.setChecked(True)
        for _ in range(60):
            self.step(1)
        (toast,) = self.toaster.sent
        self.assertIn(ui_text('notice.what.engine_silent'), toast.body)

    def test_a_summary_that_answers_does_not_end_the_silence_of_the_notices(self):
        self.step(1)
        self.facade.broken_kinds = {'CURRENT'}
        self.desk.open()
        self.desk.dialog.history.setChecked(True)
        for _ in range(60):
            self.step(3)
        (toast,) = self.toaster.sent
        self.assertIn(ui_text('notice.what.engine_silent'), toast.body)
        self.assertIn(ui_text('noticeui.badge_off'), self.desk.badge.text())
        self.facade.broken_kinds = set()
        self.step(3)
        self.step(6)
        self.assertEqual([row.recovered for row in self.toaster.sent], [False, True])


class SmallerFindingTests(DeskCase):
    def test_one_failure_long_ago_is_not_silence(self):
        self.step(1)
        self.facade.broken = True
        self.step(3)
        self.facade.broken = False
        self.step(120)  # the computer slept between the failure and the next look
        self.assertEqual(self.toaster.sent, [])

    def test_an_urgent_one_passes_the_warnings_that_wait(self):
        first = (notice('MARKET_INTERRUPTED'), notice('BACKUP_FAILED', at=START + MINUTE))
        self.facade.current = first
        self.step(1)
        self.facade.current = (*first, notice('ORDER_UNKNOWN'))
        self.step(3)
        self.step(3)
        self.assertEqual([toast.urgent for toast in self.toaster.sent], [False, True])

    def test_a_notification_brings_a_maximized_window_back_maximized(self):
        self.window.setWindowState(Qt.WindowState.WindowMaximized)
        self.window.setWindowState(Qt.WindowState.WindowMaximized | Qt.WindowState.WindowMinimized)
        self.desk.open()
        self.app.processEvents()
        self.assertFalse(self.window.isMinimized())
        self.assertTrue(self.window.isMaximized())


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
        self.assertEqual(self.desk.dialog.state.text(), ui_text('notice.state.offline'))
        self.assertEqual(self.desk.dialog.empty.text(), ui_text('noticeui.unknown_yet'))


class CanonicalVocabularyAndShutdownProvenanceTests(DeskCase):
    """Canonical mixed-case m12_notices mapping, shutdown source attribution, and overview readiness gating."""

    def test_every_canonical_m12_notice_code_resolves_authoritative_text_and_unknown_stays_unknown(self):
        from desktop_app.features.trading.notice_feed import (
            _ACTION_KEYS,
            _LEVEL_KEYS,
            _POSITION_KEYS,
            _REASON_KEYS,
            _STATE_KEYS,
            _TASK_KEYS,
            _WHAT_KEYS,
            level_text,
            position_text,
            subject_text,
            words,
        )

        unknown_word = ui_text('noticeui.unknown_code')
        for code, key in _WHAT_KEYS.items():
            got = what_text(notice(code))
            self.assertEqual(got, ui_text(key), code)
            self.assertNotEqual(got, unknown_word, code)
        for code, key in _ACTION_KEYS.items():
            got = action_text(code)
            self.assertEqual(got, ui_text(key), code)
            self.assertNotEqual(got, unknown_word, code)
        for code, key in _LEVEL_KEYS.items():
            self.assertEqual(level_text(code), ui_text(key), code)
        for code, key in _POSITION_KEYS.items():
            self.assertEqual(position_text(notice('EXIT_UNSENT', position=code)), ui_text(key), code)
        for code, key in _STATE_KEYS.items():
            self.assertEqual(words('notice.state.', code), ui_text(key), code)
        for code, key in _REASON_KEYS.items():
            self.assertEqual(words('notice.reason.', code), ui_text(key), code)
        for code, key in _TASK_KEYS.items():
            self.assertEqual(subject_text('BACKGROUND_FAULT', code), ui_text(key), code)

        # Authoritative broker-close warning keeps newer safety sequence and position_unrecognized wording.
        close_words = action_text('CLOSE_AT_BROKER')
        self.assertIn('先不要在券商端取消或平倉', close_words)
        self.assertIn('券商模擬', close_words)
        self.assertIn('引擎：已關閉', close_words)
        self.assertIn('程式不認得的合約部位', what_text(notice('POSITION_UNRECOGNIZED')))
        self.assertEqual(words('notice.what.', 'NO_SUCH_FUTURE_CODE'), unknown_word)
        self.assertEqual(action_text('NO_SUCH_ACTION'), unknown_word)

    def test_delayed_or_local_shutdown_never_marks_another_or_broker_engine_closed(self):
        self.step(1)
        broker_engine = self.facade.engine
        self.assertFalse(self.desk.engine_closed())

        # Delayed SHUTDOWN_ENGINE receipt belonging to another engine (e.g. local) cannot mark broker CLOSED.
        local_closed = replace(self.window.state, engine_state='CLOSED', version=self.window.state.version + 1)
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, 'completed', ''), source='other-local-engine', state=local_closed)
        self.assertFalse(self.desk.engine_closed())

        # Local screen showing engine_state=='CLOSED' while notice_desk watches broker engine cannot mark broker CLOSED.
        self.facade.book_source = lambda _ctx, _epoch: 'other-local-engine'
        self.facade.state = local_closed
        self.window.apply_state(local_closed)
        self.assertFalse(self.desk.engine_closed())

        # Accepted SHUTDOWN_ENGINE with non-CLOSED snapshot does not mark engine closed either.
        running = replace(self.window.state, engine_state='RUNNING', version=self.window.state.version + 1)
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, 'completed', ''), source=broker_engine, state=running)
        self.assertFalse(self.desk.engine_closed())

        # Genuine same-engine SHUTDOWN_ENGINE with authoritative CLOSED state marks only that (engine, run) closed.
        self.desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, 'completed', ''), source=broker_engine, state=local_closed)
        self.assertTrue(self.desk.engine_closed())

    def test_overview_conclusion_stops_showing_ready_when_notice_monitor_is_halted_or_silent(self):
        self.facade.board_state = 'STOPPED'
        self.step(1)
        self.assertNotEqual(self.window.overview_conclusion.property('conclusionKind'), 'ready')
        self.assertNotIn(ui_text('ux2.conclusion.ready'), self.window.overview_conclusion.sentence.text())


class StaleShutdownGenerationTests(unittest.TestCase):
    """Real local AF_PIPE/AF_UNIX A->B same-root same-epoch stale shutdown interleaving tests."""

    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)

    @contextmanager
    def _start_engine_pipe(self, root: Path, dispatch):
        import json
        from multiprocessing.connection import Client, Listener
        from threading import Thread
        from uuid import uuid4

        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.control_secret import protect
        from quantlab.trading.runtime.unix_socket import unix_endpoint

        family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
        endpoint_context = nullcontext() if os.name == 'nt' else unix_endpoint(root)
        with endpoint_context as endpoint:
            address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else endpoint.address
            key = os.urandom(32)
            listener = Listener(address, family=family, backlog=16)
            try:
                if endpoint is not None:
                    endpoint.secure()
                handlers = server._Handlers(SimpleNamespace(dispatch=dispatch), key)
                closed = Event()

                def accept():
                    while not closed.is_set():
                        try:
                            connection = listener.accept()
                        except (OSError, EOFError):
                            continue
                        if closed.is_set():
                            connection.close()
                            return
                        handlers.start(connection)

                acceptor = Thread(target=accept, daemon=True)
                started = False
                try:
                    acceptor.start()
                    started = True
                    body = {'schema_version': 2, 'address': address, 'family': family, 'protected_key': protect(key).hex(), 'process_id': os.getpid()}
                    tmp = root / f'session-{uuid4().hex}.tmp'
                    try:
                        tmp.write_text(json.dumps(body, sort_keys=True), encoding='utf-8')
                        tmp.replace(root / 'engine-session-v2.json')
                    except BaseException:
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    yield address
                finally:
                    closed.set()
                    try:
                        if started or acceptor.is_alive():
                            try:
                                with Client(address, family=family):
                                    pass
                            except (OSError, EOFError):
                                pass
                            acceptor.join(5)
                    finally:
                        handlers.join()
            finally:
                listener.close()

    @staticmethod
    def _pump_desk(app, desk: NoticeDesk) -> None:
        deadline = monotonic() + 5
        while desk._busy and monotonic() < deadline:
            app.processEvents()
            QTest.qWait(5)

    def _make_window(self, facade, initial_state, *, cleanup_stack=None):
        window = TradingWindow(facade, initial_state)
        window.setProperty('allow_close_for_tests', True)
        window.poll.stop()
        window.notice_desk.timer.stop()
        window.notice_desk.toaster = Toaster()
        window.notice_desk.clock = lambda: 1.0
        window.notice_desk.now = lambda: START
        window.notice_desk.rules = ToastRules(START)

        def cleanup():
            window.poll.stop()
            window.notice_desk.timer.stop()

            def busy() -> bool:
                return (
                    window._operation is not None
                    or window._priority_operation is not None
                    or bool(window.notice_desk._busy)
                    or getattr(getattr(window, 'auto_strategies', None), 'worker', None) is not None
                )

            deadline = monotonic() + 5
            while busy():
                self.app.processEvents()
                if not busy():
                    break
                remaining_ms = int((deadline - monotonic()) * 1000)
                if remaining_ms <= 0:
                    break
                QTest.qWait(min(5, remaining_ms))
            self.app.processEvents()
            if busy():
                raise AssertionError('window cleanup timed out before background workers drained')
            if not window.close():
                raise AssertionError('window refused close during cleanup')
            window.deleteLater()
            self.app.processEvents()

        if cleanup_stack is not None:
            cleanup_stack.callback(cleanup)
        else:
            self.addCleanup(cleanup)
        return window

    def test_delayed_stale_shutdown_same_root_same_epoch_never_marks_b_closed_or_replaces_b_state(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        for b_version, poll_a_first in ((21, True), (1, True), (21, False), (1, False)):
            with self.subTest(b_version=b_version, poll_a_first=poll_a_first), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                base_state = replace(support.RecordingFacade().snapshot(), version=17)
                a_state = {'current': base_state, 'shutdowns': 0}
                urgent_b = notice('EXIT_UNSENT', identity='urgent-b', position='YES')
                b_state = {'current': replace(base_state, version=b_version, engine_state='RUNNING'), 'shutdowns': 0}

                def dispatch_a(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=a_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        a_state['shutdowns'] += 1
                        a_state['current'] = replace(a_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=a_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START))
                    raise AssertionError(f'unexpected A operation {request.operation}')

                def dispatch_b(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=b_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        b_state['shutdowns'] += 1
                        b_state['current'] = replace(b_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=b_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START, notices=(urgent_b,)))
                    raise AssertionError(f'unexpected B operation {request.operation}')

                def router(bundle, request, _executed=None):
                    return bundle.dispatch(request)

                with patch.object(server, '_dispatch', router), ExitStack() as endpoints, ExitStack() as windows:
                    addr_a = endpoints.enter_context(self._start_engine_pipe(root, dispatch_a))
                    facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
                    window = self._make_window(facade, facade.snapshot(), cleanup_stack=windows)
                    desk = window.notice_desk

                    if poll_a_first:
                        desk.tick()
                        self._pump_desk(self.app, desk)
                        self.assertTrue(desk._run)
                        run_a = desk._run
                    else:
                        run_a = ''

                    # Capture A's real worker completion before TradingWindow._result runs on the UI thread.
                    delayed = []
                    confirm_calls = []
                    original_result = window._result

                    def hold_result(state, receipt, operation):
                        delayed.append((state, receipt, operation))

                    with (
                        patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True),
                        patch.object(window, '_result', side_effect=hold_result),
                    ):
                        window.shutdown_engine()
                        deadline = monotonic() + 5
                        while (not delayed or window._operation is not None) and monotonic() < deadline:
                            self.app.processEvents()
                            QTest.qWait(5)

                    self.assertEqual(len(confirm_calls), 1)
                    self.assertEqual(a_state['shutdowns'], 1)
                    self.assertEqual(len(delayed), 1)
                    state_a_closed, receipt_a, op_a = delayed[0]
                    self.assertEqual(state_a_closed.engine_state, 'CLOSED')
                    self.assertEqual(state_a_closed.version, 17)
                    self.assertTrue(receipt_a.accepted)

                    # Start engine B on the exact same root, same PID, same context/epoch, different AF_PIPE endpoint.
                    addr_b = endpoints.enter_context(self._start_engine_pipe(root, dispatch_b))
                    self.assertNotEqual(addr_a, addr_b)

                    # Desk learns B RECORDING with active urgent notice; window receives B's RUNNING state.
                    desk.clock = lambda: 10.0
                    desk.tick()
                    self._pump_desk(self.app, desk)
                    self.assertIsNotNone(desk.board)
                    self.assertNotEqual(desk.board.run, run_a)
                    self.assertFalse(desk.engine_closed())
                    self.assertTrue(any(row.notice_id == 'urgent-b' for row in desk.notices()))

                    state_b = facade.snapshot()
                    self.assertEqual((state_b.engine_state, state_b.version), ('RUNNING', b_version))
                    window.state = state_b
                    window._rendered_version = None
                    window.apply_state(state_b)
                    # Record a B failure on feedback_bar that A's stale delivery must not clear.
                    window._engine_lost(None, 'b_failure_code')
                    b_feedback_before = window.feedback_bar.message.text()
                    self.assertFalse(window._engine_reachable)

                    # Now deliver A's genuine delayed TradingWindow._result callback.
                    original_result(state_a_closed, receipt_a, op_a)
                    self.app.processEvents()

                    self.assertEqual(window.state.engine_state, 'RUNNING')
                    self.assertEqual(window.state.version, b_version)
                    self.assertFalse(desk.engine_closed())
                    self.assertIsNone(desk._closed_engine)
                    self.assertTrue(any(row.notice_id == 'urgent-b' for row in desk.notices()))
                    self.assertNotIn(ui_text('noticeui.badge_off'), desk.badge.text())
                    self.assertNotEqual(window.overview_conclusion.property('conclusionKind'), 'closed')
                    self.assertFalse(window._engine_reachable)
                    self.assertEqual(window.feedback_bar.message.text(), b_feedback_before)
                    self.assertEqual((a_state['shutdowns'], b_state['shutdowns']), (1, 0))
                    # Ensure no private path/address/token leaks to visible UI strings.
                    desk.open()
                    visible = '\n'.join((desk.badge.text(), desk.dialog.state.text(), window.feedback_bar.message.text(), window.notice.text()))
                    for secret in (folder, addr_a, addr_b, desk.board.run, facade.notice_source()):
                        if secret:
                            self.assertNotIn(secret, visible)

    def test_matching_current_run_b_shutdown_still_closes_window_and_desk_including_after_harmless_refresh(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        for harmless_quote_bump in (False, True):
            with self.subTest(harmless_quote_bump=harmless_quote_bump), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                b_state = {'current': replace(support.RecordingFacade().snapshot(), version=21), 'shutdowns': 0}
                urgent_b = notice('EXIT_UNSENT', identity='urgent-b', position='YES')

                def dispatch_b(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=b_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        b_state['shutdowns'] += 1
                        b_state['current'] = replace(b_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=b_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START, notices=(urgent_b,)))
                    raise AssertionError(f'unexpected B operation {request.operation}')

                with (
                    patch.object(server, '_dispatch', lambda bundle, request, _exec=None: bundle.dispatch(request)),
                    ExitStack() as endpoints,
                    ExitStack() as windows,
                ):
                    endpoints.enter_context(self._start_engine_pipe(root, dispatch_b))
                    facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
                    window = self._make_window(facade, facade.snapshot(), cleanup_stack=windows)
                    desk = window.notice_desk
                    desk.tick()
                    self._pump_desk(self.app, desk)
                    run_b = desk.board.run
                    self.assertTrue(run_b)

                    confirm_calls = []
                    if harmless_quote_bump:
                        delayed = []
                        original_result = window._result
                        with (
                            patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True),
                            patch.object(window, '_result', side_effect=lambda s, r, o: delayed.append((s, r, o))),
                        ):
                            window.shutdown_engine()
                            deadline = monotonic() + 5
                            while (not delayed or window._operation is not None) and monotonic() < deadline:
                                self.app.processEvents()
                                QTest.qWait(5)
                        # Harmless quote refresh on the same run before B's close callback arrives.
                        window.apply_state(replace(window.state, quote_revision=window.state.quote_revision + 3))
                        original_result(*delayed[0])
                        self.app.processEvents()
                    else:
                        with patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True):
                            window.shutdown_engine()
                            deadline = monotonic() + 5
                            while window._operation is not None and monotonic() < deadline:
                                self.app.processEvents()
                                QTest.qWait(5)
                        self.assertEqual(window.state.engine_state, 'CLOSED')

                    self.assertEqual(len(confirm_calls), 1)
                    self.assertEqual(b_state['shutdowns'], 1)
                    self.assertTrue(desk.engine_closed())
                    self.assertEqual(desk._closed_engine, (facade.notice_source(), run_b))
                    desk.clock = lambda: 10.0
                    desk.tick()
                    self.assertIn(ui_text('noticeui.badge_off'), desk.badge.text())

    def test_unconfirmed_ownership_and_invalidated_book_epoch_fail_closed_without_blocking_command(self):
        facade = Facade()
        window = self._make_window(facade, facade.snapshot())
        desk = window.notice_desk
        desk.tick()
        self._pump_desk(self.app, desk)
        self.assertFalse(desk.engine_closed())

        # Unconfirmed ownership at press time (book_source returns '') must NOT block sending the command,
        # nor add extra confirmation, yet must fail closed in display if a CLOSED result returns.
        facade.book_source = lambda _ctx, _epoch: ''
        confirm_calls = []
        delayed = []
        original_result = window._result
        with (
            patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True),
            patch.object(window, '_result', side_effect=lambda s, r, o: delayed.append((s, r, o))),
        ):
            window.shutdown_engine()
            deadline = monotonic() + 5
            while (not delayed or window._operation is not None) and monotonic() < deadline:
                self.app.processEvents()
                QTest.qWait(5)

        self.assertEqual(len(confirm_calls), 1)
        self.assertTrue(any(cmd.action is UiAction.SHUTDOWN_ENGINE for cmd in facade.commands))
        before_state = window.state.engine_state
        self.assertNotEqual(before_state, 'CLOSED')
        closed_state = replace(window.state, engine_state='CLOSED', version=window.state.version + 1)
        original_result(closed_state, UiReceipt(True, 'completed', ''), delayed[0][2])
        self.assertEqual(window.state.engine_state, before_state)
        self.assertFalse(desk.engine_closed())

        # Invalidated context_epoch between press and delivery also fails closed in display.
        facade.book_source = lambda _ctx, _epoch: facade.engine
        delayed.clear()
        with (
            patch.object(window, '_confirm', return_value=True),
            patch.object(window, '_result', side_effect=lambda s, r, o: delayed.append((s, r, o))),
        ):
            window.shutdown_engine()
            deadline = monotonic() + 5
            while (not delayed or window._operation is not None) and monotonic() < deadline:
                self.app.processEvents()
                QTest.qWait(5)
        next_epoch = replace(window.state, context_epoch=window.state.context_epoch + 1, version=1, engine_state='RUNNING')
        window.apply_state(next_epoch)
        stale_closed = replace(delayed[0][0], engine_state='CLOSED', version=17)
        original_result(stale_closed, UiReceipt(True, 'completed', ''), delayed[0][2])
        self.assertEqual((window.state.context_epoch, window.state.engine_state), (next_epoch.context_epoch, 'RUNNING'))
        self.assertFalse(desk.engine_closed())

        # Earlier CLOSED window.state from run A stops marking engine_closed() once B's authentic run_B board arrives.
        a_closed = replace(window.state, engine_state='CLOSED', version=window.state.version + 1)
        window.apply_state(a_closed)
        self.assertTrue(desk.engine_closed())
        facade.run = 'private-run-b'
        desk._current_read(NoticeBoard('RECORDING', checked_at=START, engine=facade.engine, run=facade.run), None)
        self.assertFalse(desk.engine_closed())

    def test_stale_generation_resolves_own_working_line_without_mutating_b_or_dropping_stop_failure(self):
        facade = Facade()
        facade.run = 'private-run-a'
        window = self._make_window(facade, replace(facade.snapshot(), version=17))
        desk = window.notice_desk
        desk.tick()
        self._pump_desk(self.app, desk)
        self.assertEqual(desk.observed_run(facade.engine), 'private-run-a')

        # Start A's SHUTDOWN_ENGINE so feedback_bar.owner is op_a.pressed ("working...").
        delayed = []
        original_result = window._result
        with (
            patch.object(window, '_confirm', return_value=True),
            patch.object(window, '_result', side_effect=lambda s, r, o: delayed.append((s, r, o))),
        ):
            window.shutdown_engine()
            deadline = monotonic() + 5
            while (not delayed or window._operation is not None) and monotonic() < deadline:
                self.app.processEvents()
                QTest.qWait(5)
        op_a = delayed[0][2]
        self.assertIs(window.feedback_bar.owner, op_a.pressed)

        # B starts on same root with reset version=1 and an unsaved settings edit on B.
        facade.run = 'private-run-b'
        desk.clock = lambda: 10.0
        desk.tick()
        self._pump_desk(self.app, desk)
        state_b = replace(facade.snapshot(), version=1, engine_state='RUNNING')
        window.state = state_b
        window._settings_dirty = True

        # Deliver A's delayed CLOSED result while own=True: A's working line resolves, B stays untouched.
        state_a_closed = replace(delayed[0][0], version=17, engine_state='CLOSED')
        original_result(state_a_closed, UiReceipt(True, 'completed', ''), op_a)
        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 1))
        self.assertFalse(desk.engine_closed())
        self.assertTrue(window._settings_dirty)
        self.assertEqual(window.feedback_bar.message.text(), ui_text('v2.completed'))

        # A refused stop from stale generation still preserves f930 stop_title failure record.
        stop_op = SimpleNamespace(
            command=UiCommand(UiAction.STOP_NEW, 17),
            pressed=UiCommand(UiAction.STOP_NEW, 17),
            quiet=False,
            stop_title=window.stop_title(UiAction.STOP_NEW),
            source=facade.engine,
            origin_run='private-run-a',
            origin_context=(window.state.context_id, window.state.context_epoch),
        )
        original_result(replace(state_b, version=17), UiReceipt(False, 'state_conflict', ''), stop_op)
        self.assertIn(stop_op.stop_title.key, window.feedback_bar.failures)
        self.assertEqual(window.state.version, 1)

    def test_delayed_stale_shutdown_before_first_notice_board_never_marks_b_closed_or_replaces_b_state(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        class _SingleContextPort:
            def __init__(self, facade):
                self._facade = facade
                self._options = (ContextOption('local', '本機', Environment.LOCAL, ('local-stock', 'local-futures'), 'CONFIGURED'),)

            def list_contexts(self):
                return self._options

            def open_context(self, context_id, account_ref):
                return self._facade

            def persist_selection(self, context_id, account_ref):
                pass

            def register_profile(self, profile_ref, environment):
                raise AssertionError('unused')

        for b_version, use_composite, initial_from_snapshot in (
            (21, False, True),
            (1, False, True),
            (21, True, True),
            (1, True, True),
            (21, False, False),
            (1, False, False),
        ):
            with (
                self.subTest(b_version=b_version, use_composite=use_composite, initial_from_snapshot=initial_from_snapshot),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                base_state = replace(support.RecordingFacade().snapshot(), version=17, engine_state='RUNNING')
                a_state = {'current': base_state, 'shutdowns': 0}
                urgent_b = notice('EXIT_UNSENT', identity='urgent-b-no-board', position='YES')
                b_state = {'current': replace(base_state, version=b_version, engine_state='RUNNING'), 'shutdowns': 0}

                def dispatch_a(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=a_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        a_state['shutdowns'] += 1
                        a_state['current'] = replace(a_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=a_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START))
                    raise AssertionError(f'unexpected A operation {request.operation}')

                def dispatch_b(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=b_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        b_state['shutdowns'] += 1
                        b_state['current'] = replace(b_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=b_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START, notices=(urgent_b,)))
                    raise AssertionError(f'unexpected B operation {request.operation}')

                with (
                    patch.object(server, '_dispatch', lambda bundle, request, _exec=None: bundle.dispatch(request)),
                    ExitStack() as endpoints,
                    ExitStack() as windows,
                ):
                    addr_a = endpoints.enter_context(self._start_engine_pipe(root, dispatch_a))
                    ctx_facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
                    facade = CompositeFacade(_SingleContextPort(ctx_facade), 'local', ctx_facade) if use_composite else ctx_facade
                    initial = facade.snapshot() if initial_from_snapshot else replace(base_state, context_id='local', context_epoch=0)
                    window = self._make_window(facade, initial, cleanup_stack=windows)
                    desk = window.notice_desk

                    # Crucial precondition: NO NoticeBoard has EVER been read yet!
                    self.assertIsNone(desk.board)
                    self.assertEqual(desk._run, '')

                    delayed = []
                    confirm_calls = []
                    original_result = window._result
                    with (
                        patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True),
                        patch.object(window, '_result', side_effect=lambda s, r, o: delayed.append((s, r, o))),
                    ):
                        window.shutdown_engine()
                        deadline = monotonic() + 5
                        while (not delayed or window._operation is not None) and monotonic() < deadline:
                            self.app.processEvents()
                            QTest.qWait(5)

                    self.assertEqual(len(confirm_calls), 1)
                    self.assertEqual(a_state['shutdowns'], 1)
                    state_a_closed, receipt_a, op_a = delayed[0]
                    self.assertEqual((state_a_closed.engine_state, state_a_closed.version), ('CLOSED', 17))
                    self.assertTrue(receipt_a.accepted)

                    # Replace endpoint on exact same root, same PID, same context/epoch, REUSING exact same facade object!
                    addr_b = endpoints.enter_context(self._start_engine_pipe(root, dispatch_b))
                    self.assertNotEqual(addr_a, addr_b)

                    # Display B's authentic RUNNING snapshot BEFORE any NoticeBoard has ever been observed.
                    state_b = facade.snapshot()
                    self.assertEqual((state_b.engine_state, state_b.version), ('RUNNING', b_version))
                    window.state = state_b
                    window._rendered_version = None
                    window.apply_state(state_b)
                    self.assertIsNone(desk.board)
                    self.assertEqual(desk._run, '')

                    # Deliver A's genuine delayed TradingWindow._result callback while still before first NoticeBoard.
                    original_result(state_a_closed, receipt_a, op_a)
                    self.app.processEvents()

                    self.assertEqual(window.state.engine_state, 'RUNNING')
                    self.assertEqual(window.state.version, b_version)
                    self.assertFalse(desk.engine_closed())
                    self.assertIsNone(desk._closed_engine)
                    self.assertEqual((a_state['shutdowns'], b_state['shutdowns']), (1, 0))

                    # Now B's first NoticeBoard arrives with an active urgent notice: MUST NOT be suppressed!
                    desk.clock = lambda: 10.0
                    desk.tick()
                    self._pump_desk(self.app, desk)
                    self.assertFalse(desk.engine_closed())
                    self.assertTrue(any(row.notice_id == 'urgent-b-no-board' for row in desk.notices()))
                    self.assertNotIn(ui_text('noticeui.badge_off'), desk.badge.text())
                    self.assertIn(ui_text('noticeui.badge_urgent').format(1), desk.badge.text())

    def test_valid_same_run_shutdown_before_first_notice_board_is_truthful_and_later_b_clears_it(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        for initial_from_snapshot in (True, False):
            with self.subTest(initial_from_snapshot=initial_from_snapshot), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                base_state = replace(support.RecordingFacade().snapshot(), version=17, engine_state='RUNNING')
                a_state = {'current': base_state, 'shutdowns': 0, 'refuse': True}
                urgent_b = notice('EXIT_UNSENT', identity='urgent-b-after-a', position='YES')
                b_state = {'current': replace(base_state, version=1, engine_state='RUNNING')}

                def dispatch_a(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=a_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        if a_state['refuse']:
                            return Response(request.request_id, receipt=UiReceipt(False, 'state_conflict', ''), state=a_state['current'])
                        a_state['shutdowns'] += 1
                        a_state['current'] = replace(a_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=a_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START))
                    raise AssertionError(f'unexpected A operation {request.operation}')

                def dispatch_b(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=b_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START, notices=(urgent_b,)))
                    raise AssertionError(f'unexpected B operation {request.operation}')

                with (
                    patch.object(server, '_dispatch', lambda bundle, request, _exec=None: bundle.dispatch(request)),
                    ExitStack() as endpoints,
                    ExitStack() as windows,
                ):
                    endpoints.enter_context(self._start_engine_pipe(root, dispatch_a))
                    facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
                    initial = facade.snapshot() if initial_from_snapshot else base_state
                    window = self._make_window(facade, initial, cleanup_stack=windows)
                    desk = window.notice_desk
                    self.assertIsNone(desk.board)

                    # Ordinary refusal before first board keeps engine_closed False.
                    with patch.object(window, '_confirm', return_value=True):
                        window.shutdown_engine()
                        deadline = monotonic() + 5
                        while window._operation is not None and monotonic() < deadline:
                            self.app.processEvents()
                            QTest.qWait(5)
                    self.assertEqual(window.state.engine_state, 'RUNNING')
                    self.assertFalse(desk.engine_closed())

                    # Valid same-run authenticated close BEFORE any NoticeBoard succeeds truthfully!
                    a_state['refuse'] = False
                    confirm_calls = []
                    with patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True):
                        window.shutdown_engine()
                        deadline = monotonic() + 5
                        while window._operation is not None and monotonic() < deadline:
                            self.app.processEvents()
                            QTest.qWait(5)
                    self.assertEqual(len(confirm_calls), 1)
                    self.assertEqual(a_state['shutdowns'], 1)
                    self.assertEqual(window.state.engine_state, 'CLOSED')
                    self.assertTrue(desk.engine_closed())
                    self.assertIsNotNone(desk._closed_engine)
                    self.assertTrue(desk._closed_engine[1])  # non-empty authenticated run_A, never ''

                    # When replacement B later starts and shows its authentic snapshot (still before any NoticeBoard),
                    # A's old closed marker must no longer mark B closed.
                    endpoints.enter_context(self._start_engine_pipe(root, dispatch_b))
                    state_b = facade.snapshot()
                    window.state = state_b
                    window._rendered_version = None
                    window.apply_state(state_b)
                    self.assertFalse(desk.engine_closed())
                    desk.clock = lambda: 10.0
                    desk.tick()
                    self._pump_desk(self.app, desk)
                    self.assertTrue(any(row.notice_id == 'urgent-b-after-a' for row in desk.notices()))

    def test_two_empty_unknowns_never_match_as_same_authenticated_shutdown_run(self):
        facade = Facade()
        window = self._make_window(facade, replace(facade.snapshot(), version=17, engine_state='RUNNING'))
        desk = window.notice_desk
        self.assertIsNone(desk.board)
        self.assertEqual(desk._run, '')

        # Direct command_answered with empty run='' must not treat two empty unknowns as matching authenticated run.
        closed = replace(window.state, engine_state='CLOSED', version=18)
        desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, 'completed', ''), source=facade.engine, run='', state=closed)
        self.assertFalse(desk.engine_closed())
        self.assertIsNone(desk._closed_engine)

        # Full window._result with zero authenticated proof on both sides still sends command once with one confirmation
        # but fails closed in display instead of treating two empty unknowns as same authenticated run.
        confirm_calls = []
        delayed = []
        original_result = window._result
        with (
            patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True),
            patch.object(window, '_result', side_effect=lambda s, r, o: delayed.append((s, r, o))),
        ):
            window.shutdown_engine()
            deadline = monotonic() + 5
            while (not delayed or window._operation is not None) and monotonic() < deadline:
                self.app.processEvents()
                QTest.qWait(5)
        self.assertEqual(len(confirm_calls), 1)
        self.assertTrue(any(cmd.action is UiAction.SHUTDOWN_ENGINE for cmd in facade.commands))
        original_result(closed, UiReceipt(True, 'completed', ''), delayed[0][2])
        self.assertEqual(window.state.engine_state, 'RUNNING')
        self.assertFalse(desk.engine_closed())


class SuccessorDeliveryAndCausalityTests(unittest.TestCase):
    """Real UI apply_state and _Operation refresh delivery across same-root replacement (no window.state bypass)."""

    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    _start_engine_pipe = StaleShutdownGenerationTests._start_engine_pipe
    _pump_desk = staticmethod(StaleShutdownGenerationTests._pump_desk)
    _make_window = StaleShutdownGenerationTests._make_window

    @staticmethod
    def _single_context_port(facade):
        class _Port:
            def __init__(self, target):
                self._facade = target
                self._options = (ContextOption('local', '本機', Environment.LOCAL, ('local-stock', 'local-futures'), 'CONFIGURED'),)

            def list_contexts(self):
                return self._options

            def open_context(self, context_id, account_ref):
                return self._facade

            def persist_selection(self, context_id, account_ref):
                pass

            def register_profile(self, profile_ref, environment):
                raise AssertionError('unused')

        return _Port(facade)

    def _run_real_refresh(self, window: TradingWindow) -> None:
        window.refresh()
        deadline = monotonic() + 5
        while window._operation is not None and monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(5)
        self.app.processEvents()

    def test_normal_ui_apply_state_and_refresh_accept_authentic_successor_b_reset_equal_and_higher_versions(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        for b_version, delivery, use_composite in (
            (1, 'apply_state', False),
            (1, 'refresh', False),
            (1, 'refresh', True),
            (17, 'apply_state', False),
            (17, 'refresh', True),
            (21, 'refresh', False),
        ):
            with (
                self.subTest(b_version=b_version, delivery=delivery, use_composite=use_composite),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                base_state = replace(support.RecordingFacade().snapshot(), version=17, engine_state='RUNNING', events=('a-live-event',))
                late_a_running_raw = replace(base_state, version=25, engine_state='RUNNING', events=('a-late-high-version',))
                a_state = {'current': base_state, 'shutdowns': 0}
                urgent_b = notice('EXIT_UNSENT', identity=f'urgent-b-rw3-{b_version}-{delivery}', position='YES')
                b_state = {'current': replace(base_state, version=b_version, engine_state='RUNNING', events=(f'b-live-{b_version}',)), 'shutdowns': 0}

                def dispatch_a(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=a_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        a_state['shutdowns'] += 1
                        a_state['current'] = replace(a_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=a_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START))
                    raise AssertionError(f'unexpected A operation {request.operation}')

                def dispatch_b(request):
                    if request.operation is Operation.SNAPSHOT:
                        return Response(request.request_id, state=b_state['current'])
                    if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                        b_state['shutdowns'] += 1
                        b_state['current'] = replace(b_state['current'], engine_state='CLOSED')
                        return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=b_state['current'])
                    if request.operation is Operation.NOTICES:
                        return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START, notices=(urgent_b,)))
                    raise AssertionError(f'unexpected B operation {request.operation}')

                with (
                    patch.object(server, '_dispatch', lambda bundle, request, _exec=None: bundle.dispatch(request)),
                    ExitStack() as endpoints,
                    ExitStack() as windows,
                ):
                    addr_a = endpoints.enter_context(self._start_engine_pipe(root, dispatch_a))
                    ctx_facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
                    facade = CompositeFacade(self._single_context_port(ctx_facade), 'local', ctx_facade) if use_composite else ctx_facade
                    initial_a = facade.snapshot()
                    window = self._make_window(facade, initial_a, cleanup_stack=windows)
                    desk = window.notice_desk
                    self.assertIsNone(desk.board)
                    self.assertEqual((window.state.version, window.state.engine_state), (17, 'RUNNING'))

                    # Capture a genuine authentic high-version RUNNING snapshot of A (v=25) before A shuts down.
                    a_state['current'] = late_a_running_raw
                    late_a_running = facade.snapshot()
                    a_state['current'] = base_state
                    # Also start a delayed no-command refresh on A before B arrives.
                    delayed_a_refresh = []
                    original_result = window._result
                    with patch.object(window, '_result', side_effect=lambda s, r, o: delayed_a_refresh.append((s, r, o))):
                        self._run_real_refresh(window)
                    self.assertEqual(len(delayed_a_refresh), 1)

                    # Execute one real SHUTDOWN_ENGINE on A with one confirmation, delaying its UI callback.
                    delayed_a_close = []
                    confirm_calls = []
                    with (
                        patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True),
                        patch.object(window, '_result', side_effect=lambda s, r, o: delayed_a_close.append((s, r, o))),
                    ):
                        window.shutdown_engine()
                        deadline = monotonic() + 5
                        while (not delayed_a_close or window._operation is not None) and monotonic() < deadline:
                            self.app.processEvents()
                            QTest.qWait(5)
                    self.assertEqual(len(confirm_calls), 1)
                    self.assertEqual(a_state['shutdowns'], 1)
                    state_a_closed, receipt_a, op_a = delayed_a_close[0]
                    self.assertEqual((state_a_closed.engine_state, state_a_closed.version), ('CLOSED', 17))

                    # Replace endpoint on exact same root, same PID, same context/epoch; reuse exact same facade/composite!
                    addr_b = endpoints.enter_context(self._start_engine_pipe(root, dispatch_b))
                    self.assertNotEqual(addr_a, addr_b)

                    # Deliver B strictly through REAL UI path (NO direct window.state / _rendered_version assignment!).
                    if delivery == 'apply_state':
                        state_b = facade.snapshot()
                        window.apply_state(state_b)
                        self.app.processEvents()
                    else:
                        self._run_real_refresh(window)

                    # UI MUST now genuinely display B (including full render even on equal version 17 -> 17 or reset 17 -> 1).
                    self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', b_version))
                    self.assertIn(f'b-live-{b_version}', window.diagnostics.text())
                    self.assertIsNone(desk.board)

                    # Late authentic A CLOSED command callback must NOT replace B or mark B closed.
                    original_result(state_a_closed, receipt_a, op_a)
                    self.app.processEvents()
                    self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', b_version))
                    self.assertFalse(desk.engine_closed())
                    self.assertIsNone(desk._closed_engine)

                    # Late authentic high-version RUNNING A snapshot (v=25 > b_version) via apply_state OR delayed refresh
                    # MUST NOT roll retired A backwards over B!
                    window.apply_state(late_a_running)
                    original_result(late_a_running, None, delayed_a_refresh[0][2])
                    self.app.processEvents()
                    self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', b_version))
                    self.assertIn(f'b-live-{b_version}', window.diagnostics.text())
                    self.assertFalse(desk.engine_closed())

                    # First NoticeBoard of B arrives with urgent notice -> MUST NOT be suppressed!
                    desk.clock = lambda: 10.0
                    desk.tick()
                    self._pump_desk(self.app, desk)
                    self.assertFalse(desk.engine_closed())
                    self.assertTrue(any(row.notice_id == urgent_b.notice_id for row in desk.notices()))
                    self.assertNotIn(ui_text('noticeui.badge_off'), desk.badge.text())
                    self.assertEqual((a_state['shutdowns'], b_state['shutdowns']), (1, 0))

    def test_same_run_numeric_ordering_and_unproved_or_wrong_source_context_never_reset(self):
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        with tempfile.TemporaryDirectory() as folder:
            root_a = Path(folder) / 'root_a'
            root_other = Path(folder) / 'root_other'
            root_a.mkdir()
            root_other.mkdir()
            state_a = {'current': replace(support.RecordingFacade().snapshot(), version=17, engine_state='RUNNING')}
            state_other = {'current': replace(support.RecordingFacade().snapshot(), version=1, engine_state='RUNNING')}

            def dispatch_a(request):
                if request.operation is Operation.SNAPSHOT:
                    return Response(request.request_id, state=state_a['current'])
                if request.operation is Operation.COMMAND:
                    return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=state_a['current'])
                raise AssertionError(f'unexpected A operation {request.operation}')

            def dispatch_other(request):
                if request.operation is Operation.SNAPSHOT:
                    return Response(request.request_id, state=state_other['current'])
                raise AssertionError(f'unexpected other operation {request.operation}')

            with (
                patch.object(server, '_dispatch', lambda bundle, request, _exec=None: bundle.dispatch(request)),
                ExitStack() as endpoints,
                ExitStack() as windows,
            ):
                endpoints.enter_context(self._start_engine_pipe(root_a, dispatch_a))
                endpoints.enter_context(self._start_engine_pipe(root_other, dispatch_other))
                facade_a = ContextIpcFacade(RuntimeLaunch(root_a, Environment.LOCAL, account_ref='local-stock'))
                facade_other = ContextIpcFacade(RuntimeLaunch(root_other, Environment.LOCAL, account_ref='local-stock'))
                window = self._make_window(facade_a, facade_a.snapshot(), cleanup_stack=windows)
                self.assertEqual((window.state.version, window.state.engine_state), (17, 'RUNNING'))

                # 1. Same-run older version (v=10 < v=17) MUST be rejected via both apply_state and real refresh.
                state_a['current'] = replace(state_a['current'], version=10)
                older_same_run = facade_a.snapshot()
                window.apply_state(older_same_run)
                self._run_real_refresh(window)
                self.assertEqual(window.state.version, 17)

                # 2. Unproved synthetic lower-version snapshot MUST NOT reset version.
                unproved_v1 = replace(window.state, version=1, engine_state='RUNNING')
                window.apply_state(unproved_v1)
                self.assertEqual(window.state.version, 17)

                # 3. Wrong-source authentic snapshot (different engine root, same context/epoch) MUST NOT reset version.
                wrong_source_v1 = facade_other.snapshot()
                window.apply_state(wrong_source_v1)
                self.assertEqual(window.state.version, 17)

                # 4. Different-run CLOSED snapshot MUST NOT establish a successor reset.
                closed_b_state = {'current': replace(state_a['current'], version=1, engine_state='CLOSED')}
                endpoints.enter_context(
                    self._start_engine_pipe(
                        root_a,
                        lambda req: Response(req.request_id, state=closed_b_state['current']) if req.operation is Operation.SNAPSHOT else None,
                    )
                )
                closed_b = facade_a.snapshot()
                window.apply_state(closed_b)
                self.assertEqual((window.state.version, window.state.engine_state), (17, 'RUNNING'))
                self.assertFalse(window.notice_desk.engine_closed())

    def test_valid_own_a_close_before_board_then_real_refresh_recovers_to_successor_b_v1_and_priority_stop_is_nonblocking(self):
        from threading import Thread
        from quantlab.trading.application.contextnavigation import bind_response_provenance, response_provenance
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.context_client import ContextIpcFacade
        from quantlab.trading.runtime.protocol import Operation

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base_state = replace(support.RecordingFacade().snapshot(), version=17, engine_state='RUNNING', events=('a-before-close',))
            a_state = {'current': base_state, 'shutdowns': 0}
            urgent_b = notice('EXIT_UNSENT', identity='urgent-b-after-own-close', position='YES')
            b_state = {'current': replace(base_state, version=1, engine_state='RUNNING', events=('b-after-a-close',)), 'stops': 0}

            def dispatch_a(request):
                if request.operation is Operation.SNAPSHOT:
                    return Response(request.request_id, state=a_state['current'])
                if request.operation is Operation.COMMAND and request.command.action is UiAction.SHUTDOWN_ENGINE:
                    a_state['shutdowns'] += 1
                    a_state['current'] = replace(a_state['current'], engine_state='CLOSED')
                    return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=a_state['current'])
                raise AssertionError(f'unexpected A operation {request.operation}')

            def dispatch_b(request):
                if request.operation is Operation.SNAPSHOT:
                    return Response(request.request_id, state=b_state['current'])
                if request.operation is Operation.COMMAND and request.command.action is UiAction.STOP_NEW:
                    b_state['stops'] += 1
                    b_state['current'] = replace(b_state['current'], version=2, engine_state='STOPPED')
                    return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=b_state['current'])
                if request.operation is Operation.NOTICES:
                    return Response(request.request_id, notices=NoticeBoard('RECORDING', checked_at=START, notices=(urgent_b,)))
                raise AssertionError(f'unexpected B operation {request.operation}')

            with (
                patch.object(server, '_dispatch', lambda bundle, request, _exec=None: bundle.dispatch(request)),
                ExitStack() as endpoints,
                ExitStack() as windows,
            ):
                endpoints.enter_context(self._start_engine_pipe(root, dispatch_a))
                facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
                window = self._make_window(facade, facade.snapshot(), cleanup_stack=windows)
                desk = window.notice_desk
                self.assertIsNone(desk.board)

                # Own valid A close before first NoticeBoard succeeds truthfully.
                confirm_calls = []
                with patch.object(window, '_confirm', side_effect=lambda text: confirm_calls.append(text) or True):
                    window.shutdown_engine()
                    deadline = monotonic() + 5
                    while window._operation is not None and monotonic() < deadline:
                        self.app.processEvents()
                        QTest.qWait(5)
                self.assertEqual((len(confirm_calls), a_state['shutdowns']), (1, 1))
                self.assertEqual(window.state.engine_state, 'CLOSED')
                self.assertTrue(desk.engine_closed())

                # Replacement B starts with reset version=1; real window.refresh() establishes B (no window.state bypass!).
                endpoints.enter_context(self._start_engine_pipe(root, dispatch_b))
                self._run_real_refresh(window)
                self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 1))
                self.assertIn('b-after-a-close', window.diagnostics.text())
                self.assertFalse(desk.engine_closed())
                desk.clock = lambda: 10.0
                desk.tick()
                self._pump_desk(self.app, desk)
                self.assertTrue(any(row.notice_id == urgent_b.notice_id for row in desk.notices()))

                # Concurrent provenance writer thread must never block GUI _stamp_origin / priority STOP_NEW admission.
                stop_churn = Event()

                def churn():
                    sample = replace(base_state, version=99)
                    while not stop_churn.is_set():
                        obj = replace(sample, version=99)
                        bind_response_provenance(obj, 'eng-churn', 'run-churn')
                        response_provenance(obj)

                worker = Thread(target=churn, daemon=True)
                worker_started = False
                try:
                    worker.start()
                    worker_started = True
                    window._priority_stop()
                    deadline = monotonic() + 5
                    while window._priority_operation is not None and monotonic() < deadline:
                        self.app.processEvents()
                        QTest.qWait(5)
                finally:
                    stop_churn.set()
                    if worker_started or worker.is_alive():
                        worker.join(5)
                self.assertEqual(b_state['stops'], 1)
                self.assertEqual((window.state.engine_state, window.state.version), ('STOPPED', 2))

    def test_retired_oldest_run_never_reaccepted_after_257_plus_successors(self):
        from quantlab.trading.application.contextnavigation import bind_response_provenance

        facade = Facade()
        base = facade.snapshot()
        saved_a = replace(base, version=1000, engine_state='RUNNING', events=('oldest-a-1000',))
        bind_response_provenance(saved_a, facade.engine, 'opaque-run-0000')

        window = self._make_window(facade, saved_a)
        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 1000))
        self.assertIn('oldest-a-1000', window.diagnostics.text())

        # Establish 258 distinct genuine opaque successor runs (exceeding 256) with version resets via real apply_state.
        final_b = None
        for index in range(1, 259):
            version = 2 if index == 258 else (index % 3) + 1
            tag = 'final-b-2' if index == 258 else f'successor-{index}'
            successor = replace(base, version=version, engine_state='RUNNING', events=(tag,))
            bind_response_provenance(successor, facade.engine, f'opaque-run-{index:04d}')
            window.apply_state(successor)
            if index == 258:
                final_b = successor

        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 2))
        self.assertIn('final-b-2', window.diagnostics.text())

        # Replay exact saved oldest A (v1000): retired identity MUST NOT be evicted or reaccepted.
        window.apply_state(saved_a)
        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 2))
        self.assertIn('final-b-2', window.diagnostics.text())
        self.assertNotIn('oldest-a-1000', window.diagnostics.text())

        # Negative control: same-run older snapshot of B (v1 < v2) remains rejected.
        older_b = replace(base, version=1, engine_state='RUNNING', events=('older-b-1',))
        bind_response_provenance(older_b, facade.engine, 'opaque-run-0258')
        window.apply_state(older_b)
        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 2))
        self.assertIn('final-b-2', window.diagnostics.text())

        # Positive control: brand-new successor C (v1 reset) is still accepted, and retired B cannot roll C back.
        new_c = replace(base, version=1, engine_state='RUNNING', events=('new-c-1',))
        bind_response_provenance(new_c, facade.engine, 'opaque-run-0259')
        window.apply_state(new_c)
        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 1))
        self.assertIn('new-c-1', window.diagnostics.text())

        window.apply_state(final_b)
        self.assertEqual((window.state.engine_state, window.state.version), ('RUNNING', 1))
        self.assertIn('new-c-1', window.diagnostics.text())


class NoticeCapabilityCompatibilityTests(unittest.TestCase):
    """Push NoticeDesk requires all three callables (notices, notice_source, book_source) without breaking legacy notices queries."""

    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)

    def _open_window(self, facade):
        window = TradingWindow(facade, facade.snapshot())
        window.setProperty('allow_close_for_tests', True)
        window.poll.stop()
        window.notice_desk.toaster = Toaster()

        def cleanup():
            if window._operation is not None:
                window._operation.wait(5000)
            window.close()
            window.deleteLater()
            self.app.processEvents()

        self.addCleanup(cleanup)
        return window

    def test_partial_or_noncallable_identity_capabilities_disable_push_desk_without_breaking_legacy_notices_query(self):
        class _LegacyNoticesOnly(support.RecordingFacade):
            def __init__(self):
                super().__init__()
                self.queries = []

            def notices(self, query):
                self.queries.append(query)
                return NoticeBoard('RECORDING', checked_at=START, summary=summary(), summary_dates=(DAY,))

        class _MissingBookSource(_LegacyNoticesOnly):
            def notice_source(self):
                return 'legacy-engine-a'

        class _MissingNoticeSource(_LegacyNoticesOnly):
            def book_source(self, context_id, context_epoch):
                return 'legacy-engine-a'

        class _NonCallableAccessors(_LegacyNoticesOnly):
            notice_source = 'not-a-callable'
            book_source = 123

        class _MissingNotices(support.RecordingFacade):
            def __init__(self):
                super().__init__()
                self.queries = []

            def notice_source(self):
                return 'legacy-engine-b'

            def book_source(self, context_id, context_epoch):
                return 'legacy-engine-b'

        for name, factory, has_legacy_query in (
            ('notices_only', _LegacyNoticesOnly, True),
            ('missing_book_source', _MissingBookSource, True),
            ('missing_notice_source', _MissingNoticeSource, True),
            ('noncallable_accessors', _NonCallableAccessors, True),
            ('missing_notices', _MissingNotices, False),
        ):
            with self.subTest(case=name):
                facade = factory()
                window = self._open_window(facade)
                desk = window.notice_desk

                self.assertFalse(desk.supported)
                self.assertFalse(desk.timer.isActive())
                self.assertEqual(desk._engine, '')
                self.assertEqual(desk._source(), '')
                self.assertEqual(desk._screen_engine(), '')
                self.assertEqual(desk.observed_run(), '')

                now_sec = 0.0
                desk.clock = lambda: now_sec
                desk.now = lambda: START + timedelta(seconds=now_sec)
                for _ in range(8):
                    now_sec += 3.0
                    desk.tick()
                self.app.processEvents()

                self.assertEqual(facade.queries, [])
                self.assertEqual(desk.toaster.sent, [])
                self.assertFalse(desk.badge.isVisible())
                self.assertFalse(window.daily_summary.isVisible())
                desk.open()
                self.assertEqual(desk.dialog.state.text(), ui_text('notice.state.offline'))
                self.assertEqual(desk.dialog.empty.text(), ui_text('noticeui.unknown_yet'))

                if has_legacy_query:
                    # Legitimate legacy notices query remains directly usable (e.g. performance page daily closes).
                    legacy_board = facade.notices(NoticeQuery('SUMMARY'))
                    self.assertEqual(legacy_board.summary_dates, (DAY,))
                    self.assertEqual(len(facade.queries), 1)

    def test_fully_capable_facade_remains_supported_and_keeps_empty_or_wrong_identity_fail_safe(self):
        facade = Facade()
        facade.current = (notice('EXIT_UNSENT', identity='urgent-cap-ok', position='YES'),)
        window = self._open_window(facade)
        desk = window.notice_desk

        self.assertTrue(desk.supported)
        self.assertTrue(desk.timer.isActive())
        desk.timer.stop()
        desk.clock = lambda: 1.0
        desk.now = lambda: START + timedelta(seconds=1)
        desk.tick()
        StaleShutdownGenerationTests._pump_desk(self.app, desk)
        self.assertEqual(desk._engine, facade.engine)
        self.assertTrue(any(row.notice_id == 'urgent-cap-ok' for row in desk.notices()))

        # Empty or mismatched source on an identity-capable facade still fails closed (never marks engine closed).
        closed = replace(window.state, engine_state='CLOSED', version=window.state.version + 1)
        desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, 'completed', ''), source='', run=facade.run, state=closed)
        desk.command_answered(UiAction.SHUTDOWN_ENGINE, UiReceipt(True, 'completed', ''), source='other-engine', run=facade.run, state=closed)
        self.assertFalse(desk.engine_closed())
        facade.book_source = lambda _ctx, _epoch: ''
        self.assertEqual(desk._screen_engine(), '')

    def test_composite_wrapped_legacy_view_navigates_and_never_polls_or_fabricates_notice_state(self):
        from tests import test_context_navigation_v2 as nav_support
        from quantlab.trading.application.contextnavigation import CompositeFacade

        port = nav_support.NavigationStub()
        # Legacy inner views lack notice_source and notices, while outer CompositeFacade exposes both callables.
        composite = CompositeFacade(port, 'local', port.facades['local'])
        window = self._open_window(composite)
        desk = window.notice_desk

        # CompositeFacade keeps stable desk.supported=True for auth/receipt gates, while watch source is unknown ''.
        self.assertTrue(desk.supported)
        self.assertFalse(composite.notice_read_available())
        self.assertEqual(desk._engine, '')
        self.assertEqual(desk._source(), '')
        self.assertEqual(desk._screen_engine(), '')
        desk.timer.stop()

        now_sec = 0.0
        desk.clock = lambda: now_sec
        desk.now = lambda: START + timedelta(seconds=now_sec)
        for _ in range(10):
            now_sec += 5.0
            desk.tick()
        self.app.processEvents()

        self.assertIsNone(desk.board)
        self.assertIsNone(desk.watch.notice)
        self.assertIsNone(desk.halt.notice)
        self.assertFalse(desk.engine_closed())
        self.assertEqual(desk._left, {})
        self.assertEqual(desk._busy, {})
        self.assertEqual(desk.toaster.sent, [])
        self.assertFalse(desk.badge.isVisible())
        desk.open()
        self.assertEqual(desk.dialog.state.text(), ui_text('noticeui.unknown_yet'))
        self.assertEqual(desk.dialog.empty.text(), ui_text('noticeui.unknown_yet'))

        # Read-only navigation and legacy command still route through CompositeFacade cleanly without AttributeError.
        window.command(UiAction.SWITCH_CONTEXT, context_id='broker', environment=Environment.BROKER_SIMULATION, account_ref='test-stock')
        if window._operation is not None:
            window._operation.wait(5000)
        self.app.processEvents()
        self.assertEqual((window.state.context_id, window.state.context_epoch), ('broker', 1))
        self.assertIs(window.state.environment, Environment.BROKER_SIMULATION)

        window.command(UiAction.FLATTEN)
        if window._operation is not None:
            window._operation.wait(5000)
        self.app.processEvents()
        self.assertEqual([cmd.action for cmd in port.facades['broker'].commands], [UiAction.FLATTEN])

    def test_composite_transition_a_to_unavailable_with_pending_read_to_b_to_a_preserves_warnings_and_fences_reads(self):
        from threading import Event
        from quantlab.trading.application.contextnavigation import CompositeFacade
        from tests import test_context_navigation_v2 as nav_support

        class _CapableInner(nav_support.ViewStub):
            def __init__(self, environment, account, version, event, engine_name, run_name, active_notice):
                super().__init__(environment, account, version, event)
                self.engine_name = engine_name
                self.run_name = run_name
                self.active_notice = active_notice
                self.queries = []
                self.gate = None
                self.entered = None
                self.stale_override = None

            def notice_source(self):
                return self.engine_name

            def notices(self, query):
                self.queries.append(query)
                if self.gate is not None:
                    if self.entered is not None:
                        self.entered.set()
                    self.gate.wait(5.0)
                if self.stale_override is not None and query.kind == 'CURRENT':
                    return self.stale_override
                if query.kind == 'SUMMARY':
                    return NoticeBoard('RECORDING', checked_at=START, summary=summary(), summary_dates=(DAY,), engine=self.engine_name, run=self.run_name)
                rows = (self.active_notice,) if self.active_notice is not None else ()
                return NoticeBoard('RECORDING', checked_at=START, notices=rows, engine=self.engine_name, run=self.run_name)

        class _PartialLegacyInner(nav_support.ViewStub):
            def __init__(self, environment, account, version, event):
                super().__init__(environment, account, version, event)
                self.queries = []

            def notices(self, query):
                self.queries.append(query)
                return NoticeBoard('RECORDING', checked_at=START, summary=summary(), summary_dates=(DAY,))

        urgent_a = notice('EXIT_UNSENT', identity='urgent-engine-a', position='YES')
        urgent_b = notice('ENGINE_FAULT', identity='urgent-engine-b', position='YES')
        inner_a = _CapableInner(Environment.LOCAL, 'local-stock', 10, 'BOOK_A', 'engine-a', 'run-a-1', urgent_a)
        inner_b = _CapableInner(Environment.BROKER_SIMULATION, 'test-stock', 20, 'BOOK_B', 'engine-b', 'run-b-1', urgent_b)
        inner_partial = _PartialLegacyInner(Environment.LOCAL, 'local-stock', 11, 'BOOK_PARTIAL')

        port = nav_support.NavigationStub()
        port.facades['local'] = inner_a
        port.facades['broker'] = inner_b
        composite = CompositeFacade(port, 'local', inner_a)
        window = self._open_window(composite)
        desk = window.notice_desk
        desk.timer.stop()

        now_sec = 0.0
        desk.clock = lambda: now_sec
        desk.now = lambda: START + timedelta(seconds=now_sec)

        # 1. Watch capable engine A: receives urgent_a and records run-a-1.
        now_sec = 1.0
        desk.tick()
        StaleShutdownGenerationTests._pump_desk(self.app, desk)
        self.assertEqual(desk._engine, 'engine-a')
        self.assertEqual(desk.observed_run('engine-a'), 'run-a-1')
        self.assertTrue(any(row.notice_id == 'urgent-engine-a' for row in desk.notices()))

        # 2. Start a second in-flight read on A (which will return a stale "recovered/empty" board) and hold it.
        gate, entered = Event(), Event()
        inner_a.gate, inner_a.entered = gate, entered
        inner_a.stale_override = NoticeBoard('RECORDING', checked_at=START + timedelta(seconds=10), notices=(), engine='engine-a', run='run-a-1')
        now_sec = 5.0
        desk.tick()
        self.assertTrue(entered.wait(2.0))

        # 3. Switch watched view to unavailable partial legacy view (has notices() for legacy summary, lacks notice_source).
        composite._connection = inner_partial
        self.assertFalse(composite.notice_read_available())
        now_sec = 6.0
        desk.tick()
        self.assertEqual(desk._engine, '')
        self.assertIn('engine-a', desk._left)
        self.assertNotIn('', desk._left)
        self.assertEqual(desk.observed_run('engine-a'), 'run-a-1')
        left_urgent, gone_urgent = desk.left_notices()
        self.assertIn('urgent-engine-a', {row.notice_id for row in (*left_urgent, *gone_urgent)})

        # Release A's stale pending reply while unavailable: must be dropped without clearing A's left warning or polling partial.
        gate.set()
        StaleShutdownGenerationTests._pump_desk(self.app, desk)
        inner_a.gate = inner_a.entered = inner_a.stale_override = None
        for _ in range(8):
            now_sec += 5.0
            desk.tick()
        self.app.processEvents()
        self.assertEqual(inner_partial.queries, [])
        self.assertIsNone(desk.watch.notice)
        self.assertIsNone(desk.halt.notice)
        self.assertFalse(desk.engine_closed())
        self.assertNotIn('', desk._left)
        left_urgent, gone_urgent = desk.left_notices()
        self.assertIn('urgent-engine-a', {row.notice_id for row in (*left_urgent, *gone_urgent)})

        # Independent legacy SUMMARY query directly on partial view still works.
        self.assertEqual(inner_partial.notices(NoticeQuery('SUMMARY')).summary_dates, (DAY,))
        self.assertEqual(len(inner_partial.queries), 1)

        # 4. Callback-initiated _read_due fence: if watch source goes unavailable before _read_due runs, no read fires.
        before_b_queries = len(inner_b.queries)
        desk._read_due(now_sec + 60.0)
        self.assertEqual(len(inner_b.queries), before_b_queries)
        self.assertEqual(len(inner_partial.queries), 1)

        # 5. Switch from unavailable '' to capable engine B: no phantom _left[''], B polls cleanly, A stays in _left.
        composite._connection = inner_b
        self.assertTrue(composite.notice_read_available())
        now_sec += 5.0
        desk.tick()
        StaleShutdownGenerationTests._pump_desk(self.app, desk)
        self.assertEqual(desk._engine, 'engine-b')
        self.assertEqual(desk.observed_run('engine-b'), 'run-b-1')
        self.assertTrue(any(row.notice_id == 'urgent-engine-b' for row in desk.notices()))
        self.assertNotIn('', desk._left)
        self.assertIn('engine-a', desk._left)

        # 6. Return from B to A: restores A's warnings/run, saves B in _left, and resumes valid reads on A.
        queries_a_before_return = len(inner_a.queries)
        composite._connection = None
        now_sec += 5.0
        desk.tick()
        self.assertEqual(desk._engine, 'engine-a')
        self.assertEqual(desk.observed_run('engine-a'), 'run-a-1')
        self.assertIn('engine-b', desk._left)
        self.assertNotIn('', desk._left)
        StaleShutdownGenerationTests._pump_desk(self.app, desk)
        self.assertGreater(len(inner_a.queries), queries_a_before_return)
        self.assertTrue(any(row.notice_id == 'urgent-engine-a' for row in desk.notices()))

    def test_composite_with_lying_nested_predicate_and_missing_notices_or_source_never_polls(self):
        from quantlab.trading.application.contextnavigation import CompositeFacade
        from tests import test_context_navigation_v2 as nav_support

        class _LyingMissingNotices(nav_support.ViewStub):
            def notice_source(self):
                return 'engine-lying-no-notices'

            def notice_read_available(self):
                return True

        class _LyingMissingSource(nav_support.ViewStub):
            def __init__(self, environment, account, version, event):
                super().__init__(environment, account, version, event)
                self.queries = []

            def notices(self, query):
                self.queries.append(query)
                return NoticeBoard('RECORDING', checked_at=START, summary=summary(), summary_dates=(DAY,))

            def notice_read_available(self):
                return True

        for label, inner, expected_truthful_source in (
            ('missing_notices', _LyingMissingNotices(Environment.LOCAL, 'local-stock', 10, 'BOOK_L1'), 'engine-lying-no-notices'),
            ('missing_source', _LyingMissingSource(Environment.LOCAL, 'local-stock', 10, 'BOOK_L2'), ''),
        ):
            with self.subTest(case=label):
                port = nav_support.NavigationStub()
                port.facades['local'] = inner
                composite = CompositeFacade(port, 'local', inner)
                self.assertFalse(composite.notice_read_available())
                self.assertEqual(composite.notice_source(), expected_truthful_source)
                self.assertEqual(composite.book_source('local', 0), expected_truthful_source)

                window = self._open_window(composite)
                desk = window.notice_desk
                desk.timer.stop()
                self.assertTrue(desk.supported)
                self.assertEqual(desk._engine, '')
                self.assertEqual(desk._source(), '')

                now_sec = 0.0
                desk.clock = lambda: now_sec
                desk.now = lambda: START + timedelta(seconds=now_sec)
                for _ in range(8):
                    now_sec += 5.0
                    desk.tick()
                self.app.processEvents()

                self.assertEqual(getattr(inner, 'queries', []), [])
                self.assertIsNone(desk.board)
                self.assertIsNone(desk.watch.notice)
                self.assertIsNone(desk.halt.notice)
                self.assertFalse(desk.engine_closed())
                self.assertEqual(desk._left, {})
                self.assertEqual(desk._busy, {})
                self.assertFalse(desk.badge.isVisible())


if __name__ == '__main__':
    unittest.main()
