"""M12-B: when a condition becomes a notice and when it is over, what survives a restart, and what a bad disk may cost."""

from contextlib import closing
from dataclasses import fields, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from desktop_app.strings.m12_notices import ENTRIES
from quantlab.trading.adapters.storage.notice_store import NoticeStore
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.notice_center import Close, Fill, NoticeCenter, ShadowDay, shadow_day
from quantlab.trading.application.notice_contracts import ClosingPoint, DailySummaryView, NoticeQuery
from quantlab.trading.application.shadow_contracts import ShadowComparison, ShadowView
from quantlab.trading.domain.notices import DOWN, KINDS, NO, UNKNOWN, UP, YES, Episodes, Snapshot, Strategy, judge, unobserved
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.protocol import Response
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar

D = Decimal
DAY = date(2026, 12, 24)  # a Thursday; the 25th is a holiday
FRIDAY, MONDAY = date(2026, 12, 18), date(2026, 12, 21)
DAYS = tuple(built_in_calendar().days)


def at(day=DAY, hour=10, minute=0, second=0):
    return datetime.combine(day, time(hour, minute, second), TAIPEI)


def well(now, **values):
    """Everything works and there is a position."""
    good = Snapshot(
        now,
        in_session=now.astimezone(TAIPEI).date() in DAYS and time(8, 45) <= now.astimezone(TAIPEI).time() < time(13, 45),
        position=YES,
        ledger_percent=0,
        lock='',
        exits=(),
        unknown_orders=(),
        quotes=(),
        mismatched=(),
        unrecognized=False,
        broker=UP,
        reconciliation=UP,
        market=UP,
        automatic='RUNNING',
        strategies=(Strategy('s1', 1, 'DS18', 'ACTIVE'),),
        shadow=UP,
        backup=UP,
        market_connected=True,
        settlements=frozenset(),
    )
    return replace(good, **values)


# One snapshot of each condition: what is wrong, the code, and the subject.
WRONG = {
    'EXIT_UNSENT': (dict(exits=(('TMF', 'EXIT_UNSENT'),)), 'TMF'),
    'EXIT_REJECTED': (dict(exits=(('TMF', 'EXIT_REJECTED'),)), 'TMF'),
    'EXIT_UNKNOWN': (dict(exits=(('TMF', 'EXIT_UNKNOWN'),)), 'TMF'),
    'EXIT_OVERDUE': (dict(exits=(('TMF', 'EXIT_OVERDUE'),)), 'TMF'),
    'EXIT_UNFILLED': (dict(exits=(('TMF', 'EXIT_UNFILLED'),)), 'TMF'),
    'EXIT_PARTLY_FILLED': (dict(exits=(('TMF 2/4', 'EXIT_PARTLY_FILLED'),)), 'TMF 2/4'),
    'EXIT_LEFT_OPEN': (dict(exits=(('TMF', 'EXIT_LEFT_OPEN'),)), 'TMF'),
    'ORDER_UNKNOWN': (dict(unknown_orders=('TMF',)), 'TMF'),
    'LEDGER_FAILED': (dict(lock='LEDGER'), ''),
    'LEDGER_USAGE': (dict(ledger_percent=50), ''),
    'ENGINE_FAULT': (dict(lock='FAULT'), ''),
    'ENGINE_STALLED': (dict(lock='STALLED'), ''),
    'BROKER_DISCONNECTED': (dict(broker=DOWN), ''),
    'RECONCILE_INTERRUPTED': (dict(reconciliation=DOWN), ''),
    'QUOTE_INTERRUPTED': (dict(quotes=(('TMF', True),)), 'TMF'),
    'QUOTE_LIMIT_LOCKED': (dict(locked=(('TMF', True),)), 'TMF'),
    'POSITION_MISMATCH': (dict(mismatched=(('TMF', True),)), 'TMF'),
    'POSITION_UNRECOGNIZED': (dict(unrecognized=True), ''),
    'QUOTE_UNTRADED': (dict(untraded=('TMF',)), 'TMF'),
    'MARKET_INTERRUPTED': (dict(market=DOWN), ''),
    'AUTOMATIC_PAUSED': (dict(automatic='HALTED', automatic_code='automatic_market_gap'), ''),
    'STRATEGY_EVIDENCE_EXPIRED': (dict(strategies=(Strategy('s1', 1, 'DS18', 'RULE_VALID', True),)), 'DS18'),
    'SHADOW_STOPPED': (dict(shadow=DOWN, shadow_code='journal_failed'), ''),
    'BACKUP_FAILED': (dict(backup=DOWN), ''),
    'BACKGROUND_FAULT': (dict(faulted=('MARKET',)), 'MARKET'),
}
URGENT = {code for code in WRONG if KINDS[code].level == 'URGENT'}


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'market' / 'notices.sqlite3'
        self.center = self.open()

    def open(self):
        center = NoticeCenter(NoticeStore(self.path), DAYS)
        self.addCleanup(center.store.close)
        return center

    def restart(self):
        self.center.store.close()
        self.center = self.open()

    def shown(self, code=None, kind='CURRENT'):
        rows = self.center.board(NoticeQuery(kind), 'RECORDING').notices
        return [row for row in rows if code is None or row.code == code]

    def run_from(self, start, seconds, step=2, **values):
        """Looks every ``step`` seconds, the last one at the end."""
        now = start
        while now <= start + timedelta(seconds=seconds):
            self.center.turn(well(now, **values))
            now += timedelta(seconds=step)
        return start + timedelta(seconds=seconds)


class RuleTests(Folder):
    def test_each_condition_begins_lasts_repeats_when_urgent_and_ends(self):
        self.assertEqual(set(WRONG), {code for code, kind in KINDS.items() if kind.level != 'INFO'})
        for code, (wrong, subject) in WRONG.items():
            with self.subTest(code):
                self.setUp()
                start = at(hour=9)
                self.center.turn(well(start))
                self.assertEqual(self.shown(), [])
                now = self.run_from(start + timedelta(seconds=2), 40, **wrong)
                (row,) = self.shown()
                self.assertEqual((row.code, row.subject, row.level, row.ended_at), (code, subject, KINDS[code].level, None))
                self.assertEqual(row.action_code, KINDS[code].action)
                began, told = row.started_at, row.notified_at
                now = self.run_from(now, 540, 10, **wrong)
                self.assertEqual([(row.started_at, row.notified_at) for row in self.shown()], [(began, told)])  # once
                now = self.run_from(now, 100, 10, **wrong)
                (row,) = self.shown()
                waited = row.notified_at - told
                self.assertTrue(timedelta(minutes=10) <= waited <= timedelta(minutes=10, seconds=12) if code in URGENT else not waited, waited)
                over = now + timedelta(seconds=2)
                clear = int(KINDS[code].clear.total_seconds()) or 60
                self.run_from(over, clear - 2)
                self.assertEqual(self.shown()[0].ended_at, None if KINDS[code].clear else over)
                self.run_from(over + timedelta(seconds=clear), 0)
                (row,) = self.shown()
                self.assertEqual((row.ended_at, row.superseded), (over, False))
                self.run_from(over + timedelta(seconds=clear + 2), 60)
                self.assertEqual(self.shown(), [row])  # and once only

    def test_whether_a_position_is_affected_is_never_guessed(self):
        def positions(position):
            result = {}
            for code, (wrong, _subject) in WRONG.items():
                rows = [row for row in judge(well(at(), position=position, **wrong), was_running=True).raised if row.code == code]
                result[code] = rows[0].position if rows else None
            return result

        with_one, without, unknown = positions(YES), positions(NO), positions(UNKNOWN)
        for code in ('LEDGER_FAILED', 'ENGINE_FAULT', 'ENGINE_STALLED', 'MARKET_INTERRUPTED', 'AUTOMATIC_PAUSED', 'BACKGROUND_FAULT'):
            self.assertEqual((with_one[code], without[code], unknown[code]), (YES, NO, UNKNOWN), code)
        for code in ('BROKER_DISCONNECTED', 'RECONCILE_INTERRUPTED'):  # urgent only when there is or may be one
            self.assertEqual((with_one[code], without[code], unknown[code]), (YES, None, UNKNOWN), code)
        for code in ('EXIT_UNKNOWN', 'ORDER_UNKNOWN'):
            self.assertEqual({with_one[code], without[code], unknown[code]}, {UNKNOWN}, code)

    def test_a_fault_of_the_engine_is_urgent_unless_there_is_no_position(self):
        for position, level in ((YES, 'URGENT'), (UNKNOWN, 'URGENT'), (NO, 'WARNING')):
            self.assertEqual(judge(well(at(), position=position, lock='FAULT')).raised[0].level, level)
            self.assertEqual(judge(well(at(), position=position, lock='LEDGER')).raised[0].level, 'URGENT')

    def test_a_program_just_started_says_nothing(self):
        self.assertEqual(judge(Snapshot(at(), in_session=True)).raised, ())
        self.assertEqual(self.run_from(at(), 0), at())
        self.center.turn(Snapshot(at(minute=1), in_session=True))
        self.assertEqual(self.shown(), [])

    def test_outside_the_session_a_connection_is_no_notice_and_an_exit_still_is(self):
        for now in (at(hour=20), at(hour=8, minute=30), at(date(2026, 12, 26)), at(date(2026, 12, 25))):  # night, before the open, Saturday, a holiday
            facts = well(now, broker=DOWN, reconciliation=DOWN, market=DOWN, exits=(('TMF', 'EXIT_UNKNOWN'),))
            self.assertEqual([row.code for row in judge(facts).raised], ['EXIT_UNKNOWN'], now)

    def test_outside_the_session_a_position_mismatch_is_undecided_and_ends_at_the_close(self):
        wrong = dict(mismatched=(('TMF', True),))
        self.assertEqual([row.code for row in judge(well(at(hour=10), **wrong)).raised], ['POSITION_MISMATCH'])
        for now in (at(hour=13, minute=45), at(hour=20), at(hour=8, minute=30), at(date(2026, 12, 26)), at(date(2026, 12, 25))):
            judgement = judge(well(now, **wrong))
            self.assertEqual(judgement.raised, (), now)
            self.assertIn('POSITION_MISMATCH', judgement.undecided, now)
        self.run_from(at(FRIDAY, 13, 44), 30, **wrong)
        self.run_from(at(FRIDAY, 13, 46), 60 * 60 * 20, 600, **wrong)
        (row,) = self.shown()
        self.assertEqual((row.code, row.ended_at, row.unresolved, row.superseded), ('POSITION_MISMATCH', at(FRIDAY, 13, 45), True, True))
        self.run_from(at(MONDAY, 8, 30), 60, **wrong)
        self.assertEqual([row for row in self.shown() if not row.ended_at], [])
        self.run_from(at(MONDAY, 8, 45), 20, **wrong)
        self.assertEqual([row.started_at >= at(MONDAY, 8, 45) for row in self.shown() if not row.ended_at], [True])

    def test_what_lasts_at_the_close_ends_with_it_unresolved_and_is_judged_anew(self):
        for code in ('BROKER_DISCONNECTED', 'RECONCILE_INTERRUPTED', 'QUOTE_INTERRUPTED', 'MARKET_INTERRUPTED'):
            with self.subTest(code):
                self.setUp()
                wrong = WRONG[code][0]
                self.run_from(at(FRIDAY, 13, 44), 30, **wrong)
                self.run_from(at(FRIDAY, 13, 46), 60 * 60 * 20, 600, **wrong)
                (row,) = self.shown()
                self.assertEqual((row.ended_at, row.unresolved, row.superseded), (at(FRIDAY, 13, 45), True, True))
                self.run_from(at(MONDAY, 8, 30), 60, **wrong)
                self.assertEqual([row for row in self.shown() if not row.ended_at], [])  # the market is still closed
                self.run_from(at(MONDAY, 8, 45), 20, **wrong)
                self.assertEqual([row.started_at >= at(MONDAY, 8, 45) for row in self.shown() if not row.ended_at], [True])

    def test_one_left_open_by_a_program_that_was_closed_ends_where_it_was_last_watched(self):
        self.run_from(at(FRIDAY, 10, 0), 90, market=DOWN)
        self.restart()
        self.run_from(at(MONDAY, 9, 0), 0)
        (row,) = (row for row in self.shown(kind='HISTORY') if row.code == 'MARKET_INTERRUPTED')
        self.assertEqual((row.ended_at, row.unresolved), (at(FRIDAY, 10, 2), True))

    def test_the_position_follows_what_is_known_now(self):
        halted = dict(automatic='HALTED', automatic_code='preflight_market')
        self.center.turn(well(at(second=0), position=NO))
        self.center.turn(well(at(second=2), position=NO, **halted))
        self.assertEqual(self.shown()[0].position, NO)
        for second, position in ((4, YES), (6, UNKNOWN), (8, YES)):
            self.center.turn(well(at(second=second), position=position, automatic='HALTED'))
            self.assertEqual((self.shown()[0].position, self.shown()[0].notified_at), (position, at(second=2)))  # and nobody is told again
        self.restart()
        self.center.turn(Snapshot(at(second=30), settlements=frozenset()))
        self.assertEqual(self.shown()[0].position, YES)

    def test_a_pause_right_after_the_owner_resumed_is_another_one(self):
        halted = dict(automatic='HALTED', automatic_code='preflight_market')
        self.center.turn(well(at(second=0)))
        self.center.turn(well(at(second=2), **halted))
        self.center.turn(well(at(second=20)))
        self.center.turn(well(at(second=22), **halted))
        self.assertEqual([row.ended_at for row in self.shown()], [None, at(second=20)])
        self.center.turn(well(at(second=24), resumed_at=at(second=23), **halted))  # both between two looks
        self.assertEqual([row.ended_at for row in self.shown()], [None, at(second=23), at(second=20)])
        self.center.turn(well(at(second=26), resumed_at=at(second=23), **halted))
        self.assertEqual(len(self.shown()), 3)

    def test_an_order_on_its_way_is_in_doubt_only_after_a_while(self):
        for code in ('EXIT_UNKNOWN', 'ORDER_UNKNOWN'):
            self.setUp()
            now = self.run_from(at(), 8, sending=(('TMF', code),))
            self.assertEqual(self.shown(), [])
            self.run_from(now, 4, sending=(('TMF', code),))
            self.assertEqual([(row.code, row.level) for row in self.shown()], [(code, 'URGENT')])

    def test_the_quote_of_a_position_the_owner_guards_himself_is_a_warning(self):
        self.run_from(at(), 12, quotes=(('TMF', False),))
        self.assertEqual([(row.code, row.level) for row in self.shown()], [('QUOTE_INTERRUPTED', 'WARNING')])

    def test_a_thin_contract_is_told_once_a_session_also_after_a_restart(self):
        thin = dict(untraded=('TMF',))
        self.run_from(at(FRIDAY, 9, 10), 20, **thin)
        self.assertEqual([(row.code, row.level, row.position) for row in self.shown()], [('QUOTE_UNTRADED', 'WARNING', YES)])
        now = self.run_from(at(FRIDAY, 9, 11), 700, 10)
        self.assertIsNotNone(self.shown()[0].ended_at)
        self.run_from(now, 60, **thin)
        self.restart()
        self.run_from(now + timedelta(minutes=2), 60, **thin)
        self.assertEqual(len(self.shown()), 1)
        self.run_from(at(MONDAY, 9, 10), 20, **thin)
        self.assertEqual(len(self.shown(kind='HISTORY')), 2)

    def test_a_thin_contract_whose_quotes_then_stop_did_not_recover(self):
        now = self.run_from(at(), 20, untraded=('TMF', '2330'))
        self.run_from(now, 20, quotes=(('TMF', True),), untraded=('2330',))
        rows = {(row.code, row.subject): row for row in self.shown()}
        self.assertEqual((rows['QUOTE_UNTRADED', 'TMF'].superseded, rows['QUOTE_UNTRADED', '2330'].ended_at), (True, None))
        self.assertEqual((rows['QUOTE_INTERRUPTED', 'TMF'].level, rows['QUOTE_INTERRUPTED', 'TMF'].ended_at), ('URGENT', None))

    def test_a_moment_that_says_nothing_about_one_contract_leaves_its_notice(self):
        now = self.run_from(at(), 20, quotes=(('TMF', True), ('2330', True)))
        self.run_from(now, 90, unjudged=frozenset({('QUOTE_INTERRUPTED', '2330')}))
        self.assertEqual({row.subject: row.ended_at is None for row in self.shown()}, {'TMF': False, '2330': True})

    def test_a_notice_ends_with_the_session_of_its_own_contract(self):
        now = self.run_from(at(hour=13, minute=29), 60, quotes=(('TMF', True), ('2330', True)))
        ended = (('QUOTE_INTERRUPTED', '2330', at(hour=13, minute=30)), ('EXIT_LEFT_OPEN', 'TMF', at(hour=8, minute=45)))
        self.run_from(now, 20, quotes=(('TMF', True),), ended=ended)
        rows = {row.subject: row for row in self.shown()}
        self.assertEqual((rows['2330'].ended_at, rows['2330'].unresolved, rows['TMF'].ended_at), (at(hour=13, minute=30), True, None))

    def test_a_position_left_open_is_told_until_its_market_opens_again(self):
        self.run_from(at(FRIDAY, 13, 45), 60, exits=(('TMF 2/4', 'EXIT_LEFT_OPEN'),))
        self.run_from(at(FRIDAY, 14), 3600 * 60, 3600, exits=(('TMF 2/4', 'EXIT_LEFT_OPEN'),))
        (row,) = (row for row in self.shown() if row.code == 'EXIT_LEFT_OPEN')
        self.assertEqual((row.level, row.notified_at, row.ended_at), ('WARNING', row.started_at, None))
        self.run_from(at(MONDAY, 8, 45), 4, ended=(('EXIT_LEFT_OPEN', 'TMF', at(MONDAY, 8, 45)),))
        (row,) = (row for row in self.shown() if row.code == 'EXIT_LEFT_OPEN')
        self.assertEqual((row.ended_at, row.unresolved), (at(MONDAY, 8, 45), True))

    def test_an_exit_that_is_filled_bit_by_bit_stays_the_same_trouble(self):
        now = self.run_from(at(), 0, exits=(('TMF', 'EXIT_UNFILLED'),))
        for left in ('3/4', '1/4'):
            now = self.run_from(now + timedelta(seconds=2), 0, exits=((f'TMF {left}', 'EXIT_PARTLY_FILLED'),))
        self.assertEqual(
            [(row.subject, row.superseded, row.ended_at is None) for row in self.shown()],
            [('TMF 1/4', False, True), ('TMF 3/4', True, False), ('TMF', True, False)],
        )
        self.run_from(now + timedelta(seconds=2), 60)
        self.assertEqual((self.shown()[0].superseded, self.shown()[0].ended_at), (False, now + timedelta(seconds=2)))

    def test_without_a_ledger_ever_nothing_is_urgent(self):
        for lock in ('LEDGER', 'STALLED', 'FAULT'):
            self.assertEqual(judge(well(at(), position=UNKNOWN, book=False, lock=lock)).raised[0].level, 'WARNING')

    def test_a_flapping_condition_does_not_fill_the_screen(self):
        now = at(hour=9)
        for _ in range(60):  # ten seconds away, ten seconds back
            now = self.run_from(now, 10, market=DOWN)
            now = self.run_from(now, 10)
        self.assertEqual(len(self.shown()), 1)
        self.setUp()
        now = at(hour=9)
        for _ in range(20):  # two minutes each: it is over once, and then no more while it goes on like that
            now = self.run_from(now, 120, 10, market=DOWN)
            now = self.run_from(now, 120, 10)
        self.assertEqual(len(self.shown()), 2)

    def test_what_is_over_in_a_moment_is_no_notice(self):
        for wrong in ('EXIT_UNSENT', 'BROKER_DISCONNECTED', 'LEDGER_FAILED'):
            self.center.turn(well(at(second=0), **WRONG[wrong][0]))
            self.center.turn(well(at(second=2)))
        self.assertEqual(self.shown(), [])

    def test_the_same_trouble_under_another_name_did_not_recover(self):
        now = self.run_from(at(), 12, lock='LEDGER')
        self.run_from(now, 2, lock='STALLED')
        rows = {row.code: row for row in self.shown()}
        self.assertTrue(rows['LEDGER_FAILED'].superseded)
        self.assertIsNone(rows['ENGINE_STALLED'].ended_at)

    def test_a_pause_counts_only_when_it_was_running_and_ends_when_resumed(self):
        halted = dict(automatic='HALTED', automatic_code='preflight_market')
        self.center.turn(well(at(second=0), automatic='PAUSED'))
        self.center.turn(well(at(second=2), **halted))  # the owner tried to resume before the market was there
        self.assertEqual(self.shown(), [])
        self.center.turn(well(at(second=4)))
        self.center.turn(well(at(second=6), **halted))
        (row,) = self.shown()
        self.assertEqual(row.detail_code, 'preflight_market')
        self.assertTrue(row.detail)
        self.run_from(at(second=8), 200, 10, automatic='PAUSED')
        self.assertIsNone(self.shown()[0].ended_at)
        self.run_from(at(minute=5), 60, 10)
        self.assertEqual(self.shown()[0].ended_at, at(minute=5))

    def test_a_disabled_strategy_is_told_once_each_time_and_only_when_it_was_active(self):
        off = (Strategy('s1', 1, 'DS18', 'DISABLED'), Strategy('old', 1, 'Old', 'DISABLED'))
        self.center.turn(well(at(second=0)))
        self.run_from(at(second=2), 20, strategies=off)
        self.assertEqual([(row.subject, row.level) for row in self.shown('STRATEGY_DISABLED')], [('DS18', 'INFO')])
        self.center.turn(well(at(minute=1)))
        self.center.turn(well(at(minute=2), strategies=off))
        self.assertEqual(len(self.shown('STRATEGY_DISABLED')), 2)

    def test_a_clock_set_back_does_not_silence_an_urgent_notice(self):
        self.run_from(at(hour=11), 20, lock='STALLED')
        self.run_from(at(hour=10), 0, lock='STALLED')
        self.assertEqual(self.shown()[0].notified_at, at(hour=10))

    def test_unobserved_stretches(self):
        opens = at(hour=8, minute=45)
        whole = ((opens, at(hour=13, minute=45)),)
        self.assertEqual(unobserved(DAY, False, ()), whole)
        self.assertEqual(unobserved(DAY, True, ())[0][1], at(hour=13, minute=30))
        self.assertEqual(unobserved(DAY, False, range(300)), ())
        self.assertEqual(
            unobserved(DAY, False, [*range(10), *range(20, 298)]),
            ((opens + timedelta(minutes=10), opens + timedelta(minutes=20)), (opens + timedelta(minutes=298), whole[0][1])),
        )
        self.assertEqual(unobserved(DAY, False, (), at(hour=9), at(hour=9, minute=5)), ((at(hour=9), at(hour=9, minute=5)),))
        self.assertEqual(unobserved(DAY, False, (), at(hour=14)), ())
        self.assertEqual(unobserved(DAY, False, (), None, at(hour=8)), ())


class RestartTests(Folder):
    def test_what_still_lasts_is_not_told_again_after_a_restart(self):
        for code, (wrong, _subject) in WRONG.items():
            with self.subTest(code):
                self.setUp()
                self.center.turn(well(at(second=0)))
                now = self.run_from(at(second=2), 20, **wrong)
                before = self.shown()
                self.restart()
                self.center.turn(Snapshot(now, in_session=True, settlements=frozenset()))  # nothing is known yet
                self.run_from(now + timedelta(seconds=30), 20, **wrong)
                self.assertEqual(self.shown(code), before)

    def test_an_urgent_one_is_repeated_when_its_ten_minutes_are_over(self):
        self.run_from(at(), 20, lock='STALLED')
        self.restart()
        self.run_from(at(minute=11), 0, lock='STALLED')
        self.assertEqual(self.shown()[0].notified_at, at(minute=11))
        self.restart()
        self.run_from(at(minute=12), 0, lock='STALLED')
        self.assertEqual(self.shown()[0].notified_at, at(minute=11))

    def test_a_restart_that_cured_it_is_a_recovery(self):
        self.run_from(at(), 20, lock='STALLED')
        self.restart()
        self.run_from(at(minute=5), 60)
        self.assertEqual(self.shown('ENGINE_STALLED')[0].ended_at, at(minute=5))

    def test_a_fill_is_told_once(self):
        fill = Fill('fill:1', 'SIMULATED_ENTRY', 'DS18 TMF')
        for _ in range(2):
            self.center.turn(well(at()), (fill, Fill('shadow:1', 'SHADOW_ENTRY', 'DS18', at(hour=9))))
            self.center.turn(well(at(second=2)), (fill,))
            self.restart()
        self.center.turn(well(at(second=4)), (fill,))
        self.assertEqual([(row.code, row.position, row.ended_at) for row in self.shown()], [('SIMULATED_ENTRY', YES, at()), ('SHADOW_ENTRY', NO, at(hour=9))])

    def test_a_strategy_whose_evidence_expired_over_an_update_was_active_before(self):
        self.center.turn(well(at()))
        self.restart()
        expired = (Strategy('s1', 1, 'DS18', 'RULE_VALID', True), Strategy('s2', 1, 'Old', 'RULE_VALID', True))
        self.run_from(at(minute=1), 20, strategies=expired)
        self.assertEqual([row.subject for row in self.shown()], ['DS18'])

    def test_the_sessions_missed_are_listed_across_a_weekend_and_a_holiday(self):
        now = at(FRIDAY, 13, 0)
        self.run_from(now, 0)
        self.restart()
        self.run_from(at(date(2026, 12, 22), 9, 15), 0)
        board = self.center.board(NoticeQuery(), 'RECORDING')
        monday = (at(MONDAY, 8, 45), at(MONDAY, 13, 45))
        self.assertEqual(board.unobserved, ((at(FRIDAY, 13, 1), at(FRIDAY, 13, 45)), monday, (at(date(2026, 12, 22), 8, 45), at(date(2026, 12, 22), 9, 15))))
        self.assertEqual([row.code for row in board.notices], ['UNOBSERVED_SESSIONS'])
        self.restart()
        self.run_from(at(date(2026, 12, 22), 9, 16), 0)
        self.assertEqual(self.center.board(NoticeQuery(), 'RECORDING').unobserved, ())  # nothing since

    def test_the_first_start_has_missed_nothing(self):
        self.run_from(at(), 0)
        self.assertEqual(self.center.board(NoticeQuery(), 'RECORDING').unobserved, ())

    def test_the_position_of_the_book_is_remembered_and_a_starting_program_does_not_overwrite_it(self):
        self.run_from(at(), 0)
        self.restart()
        self.center.turn(Snapshot(at(minute=1), settlements=frozenset()))
        self.assertEqual(self.center.position, YES)


class DiskTests(Folder):
    def test_a_damaged_file_is_left_as_it_is_and_the_notices_go_on(self):
        self.run_from(at(), 0)
        self.center.store.close()
        for raw in (b'not a database' * 500, b'\x00' * 5000):
            for path in self.path.parent.glob('notices.sqlite3*'):
                path.unlink()
            self.path.write_bytes(raw)
            self.center = self.open()
            with self.assertLogs('quantlab.trading.application.notice_center', 'ERROR') as logs:
                self.run_from(at(), 20, lock='LEDGER')
            self.assertEqual(len(logs.output), 1)
            board = self.center.board(NoticeQuery(), 'RECORDING')
            self.assertEqual((board.state, board.code), ('UNSAVED', 'notice_store_damaged'))
            self.assertEqual([row.code for row in board.notices], ['LEDGER_FAILED'])
            for kind in ('HISTORY', 'SUMMARY', 'CLOSES'):
                self.assertEqual(self.center.board(NoticeQuery(kind), 'RECORDING').state, 'UNSAVED')
            self.assertEqual(self.path.read_bytes(), raw)
            self.center.store.close()

    def test_a_file_of_a_later_version_is_not_touched(self):
        self.run_from(at(), 0)
        self.center.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA user_version=9')
        before = self.path.read_bytes()
        self.center = self.open()
        with self.assertLogs('quantlab.trading.application.notice_center', 'ERROR'):
            self.run_from(at(minute=1), 20, lock='LEDGER')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.shown()[0].code, 'LEDGER_FAILED')

    def test_what_a_full_disk_refused_is_written_later(self):
        self.run_from(at(), 0)
        with patch.object(self.center.store, 'add', side_effect=DomainError('journal_failed')), self.assertLogs(level='ERROR'):
            self.run_from(at(second=2), 20, lock='LEDGER')
            board = self.center.board(NoticeQuery(), 'RECORDING')
            self.assertEqual((board.state, board.code, [row.code for row in board.notices]), ('UNSAVED', 'journal_failed', ['LEDGER_FAILED']))
        self.run_from(at(second=24), 0, lock='LEDGER')
        self.assertEqual(self.center.board(NoticeQuery(), 'RECORDING').state, 'RECORDING')
        self.restart()
        self.run_from(at(second=26), 0, lock='LEDGER')
        self.assertEqual([row.code for row in self.shown()], ['LEDGER_FAILED'])

    def test_a_locked_file_is_a_passing_fault(self):
        self.run_from(at(), 0)
        self.restart()
        real = sqlite3.connect
        with patch('quantlab.trading.adapters.storage.notice_store.sqlite3.connect', lambda path, timeout, **named: real(path, timeout=0.01, **named)):
            with closing(real(self.path, isolation_level=None)) as other:
                other.execute('PRAGMA locking_mode=EXCLUSIVE')
                other.execute('BEGIN EXCLUSIVE')
                with self.assertLogs(level='ERROR'):
                    self.center.turn(well(at(second=2), lock='STALLED'))
                self.assertEqual(self.shown()[0].code, 'ENGINE_STALLED')  # at the first look: only the file has to wait
                self.assertEqual(self.center.board(NoticeQuery(), 'RECORDING').state, 'UNSAVED')
                other.execute('ROLLBACK')
        self.run_from(at(minute=1), 0, lock='STALLED')
        self.assertEqual(self.center.board(NoticeQuery(), 'RECORDING').state, 'RECORDING')
        self.assertEqual([row.code for row in self.center.store.notices()], ['ENGINE_STALLED'])

    def test_what_an_earlier_run_wrote_is_there_as_soon_as_the_file_answers(self):
        point = ClosingPoint(FRIDAY, 'SHADOW', 'DS18', 'v', D(1), D(0), D(1), D(1))
        self.run_from(at(), 20, lock='STALLED', backup=DOWN)
        self.center.turn(well(at(second=22), lock='STALLED', backup=DOWN), (), (Close(point),))
        self.restart()
        with patch.object(self.center.store, '_open', side_effect=sqlite3.OperationalError('database is locked')), self.assertLogs(level='ERROR'):
            self.assertEqual(self.center.position, UNKNOWN)
            self.run_from(at(minute=1), 4, lock='STALLED')
            self.assertEqual([row.code for row in self.shown()], ['ENGINE_STALLED'])
        self.run_from(at(minute=2), 0, lock='STALLED', backup=DOWN)
        self.assertEqual(self.center.board(NoticeQuery('CLOSES'), 'RECORDING').closes, (point,))
        self.assertEqual(sorted(row.code for row in self.shown() if not row.ended_at), ['BACKUP_FAILED', 'ENGINE_STALLED'])
        self.restart()
        self.run_from(at(minute=3), 0, lock='STALLED', backup=DOWN)
        self.assertEqual(sorted(row.code for row in self.shown() if not row.ended_at), ['BACKUP_FAILED', 'ENGINE_STALLED'])

    def test_reading_does_not_create_the_file_and_nothing_is_written_after_closing(self):
        for kind in ('CURRENT', 'HISTORY', 'SUMMARY', 'CLOSES'):
            self.center.board(NoticeQuery(kind), 'WAITING')
        self.assertFalse(self.path.exists())
        self.center.store.close()
        with self.assertRaises(DomainError):
            self.center.store.add([('seen', ('2026-12-24', 1))])

    def test_ninety_days_are_kept_and_what_lasts_and_the_closes_stay(self):
        old = at(date(2026, 9, 1))
        self.run_from(old, 20, backup=DOWN, lock='STALLED')
        self.run_from(old + timedelta(minutes=2), 60, backup=DOWN)  # the stall is over, the backup is not
        point = ClosingPoint(old.date(), 'SHADOW', 'DS18', 'v', D(1), D(0), D(1), D(1))
        self.center.turn(well(old + timedelta(minutes=5), backup=DOWN), (), (Close(point),))
        self.center.add_day(old.date(), (ShadowDay('DS18', False),), at(old.date(), 14, 30), late=True)
        for days, summaries in ((89, 1), (92, 0)):
            self.restart()
            self.center.turn(well(old + timedelta(days=days), backup=DOWN))
            codes = {row.code for row in self.shown(kind='HISTORY')} - {'UNOBSERVED_SESSIONS'}
            self.assertEqual(codes, {'BACKUP_FAILED', 'ENGINE_STALLED', 'SUMMARY_PARTIAL'} if summaries else {'BACKUP_FAILED'})
            self.assertEqual(len(self.center.board(NoticeQuery('SUMMARY'), 'RECORDING').summary_dates), summaries)
            self.assertEqual(self.center.board(NoticeQuery('CLOSES'), 'RECORDING').closes, (point,))
            self.restart()  # also on disk
            self.run_from(old + timedelta(days=days, minutes=1), 0, backup=DOWN)
            self.assertEqual(self.center.board(NoticeQuery('CLOSES'), 'RECORDING').closes, (point,))


def close(day, equity, source='BROKER_SIMULATION', strategy='s1', version='1'):
    return ClosingPoint(day, source, strategy, version, D(equity), D(0), D(10), D(equity))


class SummaryTests(Folder):
    BEFORE = date(2026, 12, 23)

    def ran(self, day=DAY):
        self.center.turn(well(at(day, 9)))

    def summary(self, day=None):
        return self.center.board(NoticeQuery('SUMMARY', day), 'RECORDING').summary

    def test_it_waits_for_the_minutes_until_half_past_two_and_is_replaced_when_they_come(self):
        self.ran()
        self.assertEqual(self.center.due_days(at(hour=13, minute=44)), ())
        self.assertEqual(self.center.due_days(at(hour=13, minute=45)), ((DAY, False),))
        partly = (ShadowDay('DS18', True, D(100), D(90), ('PRICE',)), ShadowDay('ES10', False))
        self.assertFalse(self.center.add_day(DAY, partly, at(hour=14), late=False))
        self.assertIsNone(self.summary())
        self.assertEqual(self.center.due_days(at(hour=14, minute=30)), ((DAY, True),))
        self.assertTrue(self.center.add_day(DAY, partly, at(hour=14, minute=30), late=True))
        self.assertFalse(self.summary().complete)
        self.assertEqual([row.model_net_pnl for row in self.summary().strategies], [D(100), None])  # unknown is not zero
        self.assertEqual(self.center.due_days(at(hour=14, minute=31)), ((DAY, False),))
        self.restart()
        self.center.turn(well(at(hour=15)))
        whole = (ShadowDay('DS18', True, D(100), D(90), ('PRICE',)), ShadowDay('ES10', True, D(0), D(0)))
        self.assertTrue(self.center.add_day(DAY, whole, at(hour=15), late=False))
        self.assertTrue(self.summary().complete)
        self.assertEqual([row.model_net_pnl for row in self.summary(DAY).strategies], [D(100), D(0)])
        self.assertEqual(self.summary().differences, (('DS18', 'PRICE'),))
        self.assertEqual(self.center.due_days(at(hour=15)), ())
        self.assertEqual([row.code for row in self.shown() if row.code.startswith('SUMMARY')], ['SUMMARY_READY', 'SUMMARY_PARTIAL'])
        self.restart()
        self.assertTrue(self.summary().complete)

    def test_a_day_the_program_missed_is_summed_up_later_and_none_before_it_first_ran(self):
        self.ran(FRIDAY)
        self.assertEqual([day for day, _late in self.center.due_days(at(date(2026, 12, 22), 9))], [FRIDAY, MONDAY])

    def test_the_faults_of_the_day_and_the_unobserved_time(self):
        for minute in range(300):
            if not 60 <= minute < 70:
                self.center.turn(well(at(hour=8, minute=45) + timedelta(minutes=minute)))
        self.run_from(at(hour=13, minute=50), 30, backup=DOWN)
        self.run_from(at(hour=13, minute=52), 60, backup=UP)
        self.run_from(at(hour=13, minute=55), 20, lock='STALLED')
        self.center.add_day(DAY, (), at(hour=14), late=False, deployed=True)
        summary = self.summary()
        self.assertEqual(summary.unobserved, ((at(hour=9, minute=45), at(hour=9, minute=55)),))
        self.assertEqual([(row.code, row.seconds) for row in summary.faults], [('BACKUP_FAILED', 120), ('ENGINE_STALLED', None)])
        self.assertEqual(summary.tomorrow, ('RESTART_AND_RECONCILE', 'PREPARE_AND_RESUME'))
        self.run_from(at(hour=14, minute=5), 60)
        self.assertEqual(self.summary().faults[1].seconds, 600)

    def test_the_simulated_result_needs_the_close_of_the_day_before(self):
        self.ran(self.BEFORE)
        self.center.turn(well(at(self.BEFORE, 14)), (), (Close(close(self.BEFORE, 500), 'DS18'), Close(close(FRIDAY, 7, strategy='gap'))))
        today = (Close(close(DAY, 620), 'DS18'), Close(close(DAY, 9, strategy='gap')), Close(close(DAY, -30, strategy='new'), 'ES10', True))
        self.center.turn(well(at(hour=14)), (), today)
        rows = (ShadowDay('DS18', True, D(1), D(1)), ShadowDay('ES10', True), ShadowDay('ES18', True))
        self.center.add_day(DAY, rows, at(hour=14), late=False)
        found = {row.strategy_id: row.simulated_net_pnl for row in self.summary().strategies}
        self.assertEqual(found, {'DS18': D(120), 'ES10': D(-30), 'ES18': None, 'gap': None})

    def simulated(self):
        return {row.strategy_id: row.simulated_net_pnl for row in self.summary(DAY).strategies}

    def test_the_simulated_result_is_read_from_the_points_whenever_they_come(self):
        """S2: neither a later rewrite of the summary nor a point sealed after it makes a known result unknown."""
        self.ran(self.BEFORE)
        self.center.turn(well(at(self.BEFORE, 14)), (), (Close(close(self.BEFORE, 500), 'DS18'),))
        self.ran()
        self.center.add_day(DAY, (ShadowDay('DS18', False),), at(hour=14, minute=30), late=True)
        self.assertEqual(self.simulated(), {'DS18': None})
        self.center.turn(well(at(hour=15)), (), (Close(close(DAY, 620), 'DS18'),))
        self.assertEqual(self.simulated(), {'DS18': D(120)})
        self.restart()
        self.center.turn(well(at(date(2026, 12, 28), 14)))
        self.center.add_day(DAY, (ShadowDay('DS18', True, D(1), D(1)),), at(date(2026, 12, 28), 14), late=False)
        self.assertEqual((self.summary(DAY).complete, self.simulated()), (True, {'DS18': D(120)}))
        self.restart()
        self.assertEqual(self.simulated(), {'DS18': None})  # nothing was read yet
        self.center.turn(well(at(date(2026, 12, 28), 15)))
        self.assertEqual(self.simulated(), {'DS18': D(120)})

    def test_an_older_close_does_not_stand_in_for_the_missing_one(self):
        self.ran(FRIDAY)
        self.center.turn(well(at(hour=14)), (), (Close(close(FRIDAY, 500), 'DS18'), Close(close(DAY, 620), 'DS18')))
        self.center.add_day(DAY, (ShadowDay('DS18', True),), at(hour=14), late=False)
        self.assertEqual(self.simulated(), {'DS18': None})

    def test_one_of_two_versions_without_its_close_makes_the_result_unknown(self):
        self.ran(self.BEFORE)
        both = Close(close(self.BEFORE, 500), 'DS18'), Close(close(self.BEFORE, 100, version='2'), 'DS18')
        self.center.turn(well(at(hour=14)), (), (*both, Close(close(DAY, 620), 'DS18')))
        self.center.add_day(DAY, (ShadowDay('DS18', True),), at(hour=14), late=False)
        self.assertEqual(self.simulated(), {'DS18': None})

    def test_it_is_shown_although_the_disk_refuses_it(self):
        self.ran()
        with patch.object(self.center.store, 'add', side_effect=DomainError('journal_failed')), self.assertLogs(level='ERROR'):
            self.center.add_day(DAY, (), at(hour=14), late=False)
            self.assertEqual(self.summary().trade_date, DAY)


class CloseTests(Folder):
    def closes(self):
        return self.center.board(NoticeQuery('CLOSES'), 'RECORDING').closes

    def test_one_point_a_day_a_version_and_a_source(self):
        points = [close(FRIDAY, 1), close(FRIDAY, 2, 'SHADOW'), close(FRIDAY, 3, 'LOCAL'), close(FRIDAY, 4, version='2'), close(DAY, 5)]
        for _ in range(2):
            self.center.turn(well(at()), (), tuple(Close(point) for point in points))
            self.restart()
        self.center.turn(well(at()))
        self.assertEqual(sorted(self.closes(), key=lambda row: row.equity), points)
        self.assertEqual([row.trade_date for row in self.closes() if (row.source, row.version) == ('BROKER_SIMULATION', '1')], [FRIDAY, DAY])  # no day between

    def test_a_correction_is_a_new_revision_and_the_former_value_stays_on_file(self):
        self.center.turn(well(at()), (), (Close(close(DAY, 5)),))
        with self.assertLogs('quantlab.trading.application.notice_center', 'WARNING'):
            self.center.turn(well(at(second=2)), (), (Close(close(DAY, 999)),))
        self.center.turn(well(at(second=4)), (), (Close(close(DAY, 999)),))
        for _ in range(2):
            self.assertEqual([(row.equity, row.revision) for row in self.closes()], [(D(999), 1)])
            self.restart()
            self.center.turn(well(at(second=5)))  # what is on disk alone
            self.assertEqual([(row.equity, row.revision) for row in self.closes()], [(D(999), 1)])
            self.center.turn(well(at(second=6)), (), (Close(close(DAY, 999)),))
        self.assertEqual(self.center.store._rows('SELECT equity,revision FROM closes ORDER BY revision'), [('5', 0), ('999', 1)])

    def test_a_close_the_engine_no_longer_stands_by_is_gone(self):
        self.center.turn(well(at()), (), (Close(close(DAY, 5)), Close(close(DAY, 6, 'SHADOW'))))
        for _ in range(2):
            self.center.turn(well(at()), (), (Close(close(DAY, 5)),), ((DAY.isoformat(), 'BROKER_SIMULATION', 's1', '1'),))
            self.assertEqual([row.source for row in self.closes()], ['SHADOW'])
            self.restart()

    def test_taking_a_correction_back_brings_the_former_value_not_back(self):
        self.center.turn(well(at()), (), (Close(close(DAY, 5)),))
        with self.assertLogs('quantlab.trading.application.notice_center', 'WARNING'):
            self.center.turn(well(at(second=2)), (), (Close(close(DAY, 6)),))
        self.center.turn(well(at(second=4)), (), (), ((DAY.isoformat(), 'BROKER_SIMULATION', 's1', '1'),))
        for _ in range(2):
            self.assertEqual(self.closes(), ())
            self.restart()
            self.center.turn(well(at(second=6)))  # what is on disk alone
        self.assertEqual(self.center.store._rows('SELECT revision FROM revoked'), [(1,)])

    def test_a_new_value_after_one_was_taken_back_is_there_after_a_restart_as_well(self):
        key = (DAY.isoformat(), 'BROKER_SIMULATION', 's1', '1')
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.setUp()
                self.center.turn(well(at()), (), (Close(close(DAY, 5)),))
                self.center.turn(well(at(second=2)), (), (Close(close(DAY, 5)),), (key,))
                if restarted:
                    self.restart()
                    self.center.turn(well(at(second=3)), (), (Close(close(DAY, 5)),), (key,))
                self.assertEqual(self.closes(), ())
                self.center.turn(well(at(second=4)), (), (Close(close(DAY, 7)),))
                for _ in range(2):
                    self.assertEqual([(row.equity, row.revision) for row in self.closes()], [(D(7), 1)])
                    self.restart()
                    self.center.turn(well(at(second=6)))
                self.center.turn(well(at(second=8)), (), (), (key,))
                self.restart()
                self.center.turn(well(at(second=10)))
                self.assertEqual(self.closes(), ())

    def test_the_shadow_point_counts_finished_trades_and_the_open_one_at_the_close(self):
        def trade(entry, leave, result='MATCH', **values):
            row = ShadowComparison(
                entry,
                result,
                1,
                model_entry_price=D(100),
                shadow_entry_price=D(100),
                exit_date=leave,
                quantity=1,
                shadow_net_pnl=D(300),
                shadow_exit_price=D(110),
            )
            return replace(row, **{'model_net_pnl': D(310), **values})

        still = dict(exit_date=None, shadow_exit_price=None, shadow_net_pnl=None, model_net_pnl=None)
        view = ShadowView(
            'DS18', 'WAITING', version='v', comparisons=(trade(DAY, None, **still), trade(DAY, DAY), trade(FRIDAY, FRIDAY), trade(FRIDAY, MONDAY, 'UNOBSERVED'))
        )
        row = shadow_day(view, ('OBSERVED', ''), D(105), DAY)
        self.assertEqual((row.model, row.shadow, row.differences), (D(310), D(300), ()))
        self.assertEqual((row.close.realized, row.close.source, row.close.equity), (D(600), 'SHADOW', row.close.realized + row.close.unrealized))
        self.assertTrue(0 < row.close.unrealized < 250)
        self.assertTrue(row.close.costs > 0)
        self.assertIsNone(shadow_day(view, ('OBSERVED', ''), None, DAY).close)  # an open position without a price
        self.assertIsNone(shadow_day(view, ('OBSERVED', ''), D(105), FRIDAY).close)  # it held one whose end nobody saw
        unseen = shadow_day(view, ('UNOBSERVED', 'shadow_minutes_missing'), D(105), DAY)
        self.assertEqual((unseen.model, unseen.shadow, unseen.close), (D(310), None, None))
        unknown = shadow_day(view, ('UNOBSERVED', 'shadow_history_incomplete'), D(105), DAY)
        self.assertEqual((unknown.model, unknown.shadow), (None, None))
        quiet = shadow_day(replace(view, comparisons=()), ('OBSERVED', ''), D(105), DAY)
        self.assertEqual((quiet.model, quiet.shadow, quiet.close.equity), (0, 0, 0))  # nothing happened: that is known
        self.assertFalse(shadow_day(view, None, D(105), DAY).judged)


class ContractTests(Folder):
    def test_the_screen_gets_every_field_over_the_wire(self):
        self.center.turn(well(at(hour=9), lock='STALLED'), (), (Close(close(DAY, 5)),))
        self.center.add_day(DAY, (ShadowDay('DS18', True, D(1), None, ('PRICE',)),), at(hour=14), late=False)
        for query in (NoticeQuery(), NoticeQuery('HISTORY'), NoticeQuery('CLOSES'), NoticeQuery('SUMMARY', DAY)):
            board = self.center.board(query, 'RECORDING')
            self.assertEqual(loads(dumps(Response('request', notices=board))).notices, board)
            self.assertEqual(loads(dumps(query)), query)
        self.assertIsInstance(board.summary, DailySummaryView)

    def test_a_query_is_checked(self):
        for values in (('NOW',), ('CURRENT', DAY), ('SUMMARY', at())):
            with self.assertRaises(DomainError):
                NoticeQuery(*values)

    def test_every_code_has_its_three_sentences(self):
        texts = {key.lower(): value for _phase, _order, key, value in ENTRIES}
        for code, kind in KINDS.items():
            self.assertTrue(texts['notice.what.' + code.lower()].endswith('。'))
            self.assertIn('notice.action.' + kind.action.lower(), texts)
            self.assertIn('notice.level.' + kind.level.lower(), texts)
        for position in (YES, NO, UNKNOWN):
            self.assertIn('notice.position.' + position.lower(), texts)
        numbers = [order for _phase, order, _key, _value in ENTRIES]
        self.assertEqual(numbers, [*range(3996, 4067), 4299, 4300, 4301, 4302, 4303, 4304])
        self.assertNotIn('行情查詢正常', ''.join(texts.values()))  # nobody checked that
        self.assertNotIn('網路', texts['notice.what.quote_limit_locked'] + texts['notice.action.watch_price'])

    def test_no_field_is_meant_for_an_account_or_a_message_of_the_broker(self):
        names = {part for cls in (Snapshot, *(type(row) for row in self.shown())) for field in fields(cls) for part in field.name.split('_')}
        self.assertEqual(names & {'account', 'message', 'error', 'key', 'secret'}, set())

    def test_an_episode_keeps_its_name(self):
        self.assertEqual(Episodes().step(judge(well(at())), at()), [])


if __name__ == '__main__':
    unittest.main()
