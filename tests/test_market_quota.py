"""The broker's daily market-data allowance: empty answers are failures, rounds are rare and budgeted, limits are kept."""

from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from quantlab.trading.adapters.shioaji.snapshot_poller import ShioajiSnapshotSource
from quantlab.trading.adapters.storage.market_traffic_store import MarketTrafficStore
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.sector_contracts import SectorBoardView
from quantlab.trading.application.sector_service import SectorService
from quantlab.trading.domain.market_quota import Purpose, bytes_allowed, next_reset, queries_allowed, round_pace, traffic_day
from quantlab.trading.domain.sector import QuoteRow
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.runtime.sector_board import SectorPoller, tally_path
from tests.market_quota_day import CASES, COMBINED, run_days

import quantlab.trading.runtime.protocol  # noqa: F401  (registers wire types)
from tests.market_time_fixtures import wall_ns

TAIPEI = timezone(timedelta(hours=8))
MB = 1_000_000
LIMIT = 500 * MB
OPEN = datetime(2026, 12, 24, 10, 0, tzinfo=TAIPEI)  # a Thursday, in session
STOCKS = 1998
COST = STOCKS * 450


def stock(code):
    return WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, 'N' + code, '24')


def quote(code, at, amount=100):
    return QuoteRow(code, Decimal(100), Decimal(1), '', 1000, amount, Decimal(1), at)


class Source:
    def __init__(self, rows=()):
        self.rows, self.connected, self.fail, self.calls = list(rows), True, False, 0

    def snapshots(self, instruments):
        self.calls += 1
        if self.fail:
            raise DomainError('market_data_snapshot_failed')
        return tuple(self.rows)


class EmptyRoundTests(unittest.TestCase):
    """The broker answers an exhausted quota with empty lists, never with an error."""

    def setUp(self):
        self.now = OPEN
        self.source = Source([quote('2330', OPEN), quote('2454', OPEN)])
        self.service = SectorService(lambda: (stock('2330'), stock('2454')), self.source, lambda: self.now)
        self.rounds = []
        self.service.on_round = lambda now, stats: self.rounds.append(now) or ()

    def test_an_empty_answer_keeps_the_last_round_and_is_shown_as_expired_not_as_a_closed_market(self):
        self.service.refresh()
        self.source.rows = []
        self.now = OPEN + timedelta(minutes=2)
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.state, view.failed, view.stock_count, view.data_at), ('STALE', True, 2, OPEN))
        self.assertEqual(view.notice, 'NO_DATA')
        self.assertTrue(view.groups)
        self.assertEqual(self.rounds, [OPEN])  # nothing reached the minutes, the screener or the alerts
        self.now = OPEN.replace(hour=13, minute=36)
        self.assertEqual(self.service.board().notice, 'NO_DATA')  # the closing totals are still missing
        self.source.rows = [quote('2330', self.now)]
        self.service.refresh()
        self.assertEqual(self.service.board().notice, '')

    def test_one_failure_right_after_a_good_round_is_not_yet_old_data(self):
        self.service.refresh()
        self.source.fail, self.now = True, OPEN + timedelta(seconds=20)
        self.service.refresh()
        self.assertEqual((self.service.board().state, self.service.board().failed), ('LIVE', True))

    def test_an_empty_answer_outside_the_session_is_not_stored_either(self):
        self.source.rows = []
        self.now = OPEN.replace(hour=20)
        self.service.refresh()
        self.assertEqual(self.rounds, [])
        self.assertEqual((self.service.board().state, self.service.board().failed), ('EMPTY', True))

    def test_empty_answers_do_not_poll_all_night_and_ask_again_just_after_the_reset(self):
        self.source.rows = []
        self.now = OPEN.replace(hour=13, minute=36)
        reset = OPEN.replace(hour=8) + timedelta(days=1)
        while self.now < reset + timedelta(seconds=30):
            if self.service.due():
                self.service.refresh()
            self.now += timedelta(seconds=10)
        self.assertEqual(self.source.calls, 3)
        self.assertTrue(self.service.due())  # 08:00:30: the reading may lag the reset by a moment

    def test_an_empty_allowance_before_the_open_waits_for_the_session_and_not_for_the_next_day(self):
        self.source.rows = []
        self.now = OPEN.replace(hour=8, minute=1)
        for _ in range(3):
            self.service.refresh()
        self.now = OPEN.replace(hour=8, minute=54)
        self.assertFalse(self.service.due())
        self.now = OPEN.replace(hour=8, minute=55)
        self.assertTrue(self.service.due())

    def fail_after_the_close(self, minutes):
        """Broken connection from 13:36 on; the moments the poller would try."""
        self.service.refresh()
        self.source.fail, tries = True, []
        self.now = OPEN.replace(hour=13, minute=36)
        until = self.now + timedelta(minutes=minutes)
        while self.now < until:
            if self.service.due():
                tries.append(self.now)
                self.service.refresh()
            self.now += timedelta(seconds=10)
        return tries

    def test_a_broken_connection_keeps_trying_until_the_closing_round_is_in(self):
        tries = self.fail_after_the_close(60)
        gaps = [second - first for first, second in zip(tries, tries[1:])]
        self.assertEqual(gaps[-1], timedelta(minutes=5))
        self.assertGreaterEqual(len(tries), 12)
        self.source.fail = False
        self.now += timedelta(minutes=5)
        self.assertTrue(self.service.due())
        self.service.refresh()
        self.assertEqual(self.rounds, [OPEN, self.now])
        self.assertTrue(self.service.after_close_round)
        self.assertFalse(self.service.due())

    def test_a_success_and_a_new_connection_both_forget_earlier_failures(self):
        self.fail_after_the_close(30)
        self.service.disconnected()
        self.assertTrue(self.service.due())
        self.service.refresh()
        self.now += timedelta(seconds=10)
        self.assertTrue(self.service.due())  # the first failure again, not the ninth
        self.source.fail = False
        self.service.refresh()
        self.source.fail, self.now = True, OPEN.replace(hour=13, minute=36) + timedelta(days=1)
        self.service.refresh()
        self.assertTrue(self.service.due())

    def test_failures_in_session_and_after_the_close_are_counted_apart(self):
        self.service.refresh()
        self.source.fail = True
        for _ in range(6):
            self.now += timedelta(minutes=1)
            self.service.refresh()
            self.assertTrue(self.service.due())  # in session the next minute tries again
        self.now = OPEN.replace(hour=13, minute=36)
        self.service.refresh()
        self.now += timedelta(seconds=10)
        self.assertTrue(self.service.due())

    def test_repeated_empty_answers_in_session_are_asked_for_every_five_minutes(self):
        self.source.rows = []
        for _ in range(3):
            self.service.refresh()
        self.now += timedelta(minutes=4)
        self.assertFalse(self.service.due())
        self.now += timedelta(minutes=1)
        self.assertTrue(self.service.due())
        self.source.rows = [quote('2330', self.now)]
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.state, view.failed, view.notice), ('LIVE', False, ''))

    def test_a_round_that_runs_dry_half_way_is_a_failed_round_not_a_smaller_market(self):
        codes = tuple(stock(str(1000 + index)) for index in range(1100))
        batches = []

        def snapshots(contracts):
            batches.append(len(contracts))
            if len(batches) > 1:
                return []
            stamp = wall_ns(OPEN)
            fields = dict(close=100, change_rate=1, change_type='Up', volume_ratio=1, ts=stamp, total_amount=1, total_volume=1)
            return [SimpleNamespace(code=contract.code, **fields) for contract in contracts]

        facade = SimpleNamespace(market_contract=lambda code: SimpleNamespace(code=code), snapshots=snapshots)
        source = ShioajiSnapshotSource(SimpleNamespace(connected=True, facade=facade))
        with self.assertRaises(DomainError):
            source.snapshots(codes)


class HolidayTests(unittest.TestCase):
    """No exchange calendar here: a weekday whose quotes all carry an earlier date is a holiday."""

    def setUp(self):
        self.now = OPEN.replace(hour=8, minute=56)
        self.source = Source([quote('2330', OPEN - timedelta(days=1))])
        self.service = SectorService(lambda: (stock('2330'),), self.source, lambda: self.now)
        self.service.usage = lambda: HistoryUsage(300 * MB, LIMIT)
        self.service.traffic = TrafficBudget(lambda: self.now, lambda: STOCKS)

    def test_a_holiday_is_looked_at_every_quarter_of_an_hour_without_a_traffic_notice(self):
        self.service.refresh()
        self.assertTrue(self.service.due())  # before 09:05 nobody has traded yet
        self.now = OPEN.replace(hour=9, minute=5)
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.state, view.notice), ('CLOSED', ''))
        self.now += timedelta(minutes=14)
        self.assertFalse(self.service.due())
        self.now += timedelta(minutes=1)
        self.assertTrue(self.service.due())
        self.source.rows = [quote('2330', self.now)]
        self.service.refresh()
        self.assertEqual(self.service.board().state, 'LIVE')
        self.assertTrue(self.service.due())


class PolicyTests(unittest.TestCase):
    def test_a_round_is_never_faster_than_a_minute_whatever_the_allowance(self):
        early = OPEN.replace(hour=8, minute=55)
        for limit in (LIMIT, 2000 * MB, 10_000 * MB):
            self.assertEqual(round_pace(0, limit, COST, early), 60)

    def test_the_rounds_slow_down_before_they_stop_and_near_the_close_a_small_rest_is_enough(self):
        self.assertEqual(round_pace(280 * MB, LIMIT, COST, OPEN), 120)
        self.assertEqual(round_pace(432 * MB, LIMIT, COST, OPEN), 600)
        self.assertIsNone(round_pace(445 * MB, LIMIT, COST, OPEN))
        late = OPEN.replace(hour=13, minute=20)
        self.assertEqual(round_pace(int(LIMIT * 0.8), LIMIT, COST, late), 60)

    def test_a_slower_pace_is_left_only_with_room_to_spare(self):
        used = LIMIT * 87 // 100 - COST * 216  # exactly what a minute's pace needs from 10:00
        self.assertEqual(round_pace(used, LIMIT, COST, OPEN), 60)
        self.assertEqual(round_pace(used, LIMIT, COST, OPEN, 120), 120)

    def test_the_closing_round_may_use_what_the_session_must_leave(self):
        evening = OPEN.replace(hour=13, minute=36)
        self.assertEqual(round_pace(480 * MB, LIMIT, COST, evening), 60)
        self.assertIsNone(round_pace(490 * MB, LIMIT, COST, evening))

    def test_purposes_give_way_in_order(self):
        early, late = OPEN.replace(hour=8, minute=55), OPEN.replace(hour=14)

        def allowed(share, now):
            return [purpose.value for purpose in Purpose if bytes_allowed(purpose, int(LIMIT * share), LIMIT, COST, now)]

        self.assertEqual(allowed(0.10, early), ['TODAY', 'OLDER', 'OPTIONAL'])
        self.assertEqual(allowed(0.30, early), ['TODAY', 'OLDER'])
        self.assertEqual(allowed(0.79, late), ['TODAY', 'OLDER', 'OPTIONAL'])
        self.assertEqual(allowed(0.82, late), ['TODAY', 'OLDER'])
        self.assertEqual(allowed(0.87, late), ['TODAY'])
        self.assertEqual(allowed(0.91, late), [])
        self.assertEqual([[queries_allowed(purpose, asked) for purpose in Purpose] for asked in (129, 130, 230, 260)],
                         [[True, True, True], [True, True, False], [True, False, False], [False, False, False]])  # fmt: skip

    def test_the_traffic_day_turns_at_eight(self):
        self.assertEqual(traffic_day(OPEN.replace(hour=7, minute=59)), date(2026, 12, 23))
        self.assertEqual(traffic_day(OPEN.replace(hour=8)), date(2026, 12, 24))
        self.assertEqual(next_reset(OPEN.replace(hour=7)), OPEN.replace(hour=8))
        friday = OPEN + timedelta(days=1)
        self.assertEqual(next_reset(friday), datetime(2026, 12, 28, 8, tzinfo=TAIPEI))  # the broker resets on trading days


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'market' / 'market_traffic.json'
        self.now = OPEN
        self.budget = self.make()

    def make(self):
        return TrafficBudget(lambda: self.now, lambda: STOCKS, MarketTrafficStore(self.path))

    def rounds(self, count, bytes_a_row=None):
        for _ in range(count):
            self.budget.spent(rows=STOCKS, answered=True)
            if bytes_a_row:
                self.reading += STOCKS * bytes_a_row
                self.budget.observe(HistoryUsage(self.reading, LIMIT))
            self.now += timedelta(minutes=1)

    def test_the_cost_of_a_row_follows_the_reading_within_fixed_bounds_and_only_for_rows_to_come(self):
        for real, taken in ((600, 600), (200, 450), (5000, 900)):
            with self.subTest(real):
                self.now, self.reading = OPEN, 0
                self.budget = TrafficBudget(lambda: self.now, lambda: STOCKS)
                self.budget.observe(HistoryUsage(0, LIMIT))
                self.rounds(9, real)
                self.assertEqual(self.budget.row_bytes, 450)
                self.rounds(5, real)
                self.assertEqual(self.budget.row_bytes, taken)
        before = self.budget.tally.spent
        self.budget.spent(rows=STOCKS, answered=True)
        self.assertEqual(self.budget.tally.spent - before, STOCKS * 900)

    def test_a_reading_that_stopped_does_not_make_the_rows_cheaper(self):
        self.reading = 0
        self.rounds(20, 900)
        for _ in range(30):
            self.budget.spent(rows=STOCKS, answered=True)
            self.now += timedelta(minutes=1)
            self.budget.observe(HistoryUsage(self.reading, LIMIT))
            self.assertEqual(self.budget.row_bytes, 900)
        self.budget.observe(HistoryUsage(self.reading - MB, LIMIT))
        self.assertEqual(self.budget.row_bytes, 450)  # a falling reading starts anew
        self.rounds(15, 450)
        self.assertEqual(self.budget.row_bytes, 450)

    def test_a_new_day_forgets_the_cost_of_a_row(self):
        self.reading = 0
        self.rounds(15, 900)
        self.assertEqual(self.budget.row_bytes, 900)
        self.now = OPEN + timedelta(days=1)
        self.assertEqual((self.budget.used(), self.budget.row_bytes), (0, 450))

    def test_what_the_reading_shows_beyond_our_own_queries_counts_even_when_it_is_silent_afterwards(self):
        self.budget.observe(HistoryUsage(0, LIMIT))
        self.rounds(10)
        self.budget.observe(HistoryUsage(0, LIMIT))
        self.assertEqual(self.budget.used(), 10 * COST)  # a stuck reading does not hide our own rounds
        self.budget.observe(HistoryUsage(300 * MB, LIMIT))
        self.assertEqual(self.budget.used(), 300 * MB)  # other programs count too
        self.rounds(10)
        self.assertGreaterEqual(self.budget.used(), 300 * MB + 10 * COST)
        self.assertLessEqual(self.budget.used(), 300 * MB + 20 * COST)

    def test_one_wrong_reading_is_forgotten_with_the_next_one(self):
        self.reading = 0
        self.rounds(20, 450)
        self.budget.observe(HistoryUsage(LIMIT * 99 // 100, LIMIT))
        self.assertIsNone(self.budget.round_pace())  # while it stands it is obeyed
        self.budget = self.make()  # also when the program is started again in that very moment
        self.budget.observe(HistoryUsage(self.reading, LIMIT))
        self.assertEqual((self.budget.used(), self.budget.row_bytes, self.budget.round_pace()), (self.reading, 450, 60))

    def test_a_late_reading_does_not_swallow_our_own_rounds_and_a_falling_one_forgets_the_cost(self):
        self.budget.observe(HistoryUsage(200 * MB, LIMIT))  # spent before the open
        self.rounds(10)
        self.budget.observe(HistoryUsage(200 * MB, LIMIT))  # still the same figure
        self.assertEqual(self.budget.used(), 200 * MB + 10 * COST)
        self.reading = 220 * MB
        self.rounds(15, 900)
        self.assertEqual(self.budget.row_bytes, 900)
        self.budget.observe(HistoryUsage(210 * MB, LIMIT))
        self.assertEqual(self.budget.row_bytes, 450)

    def test_a_reading_that_really_is_high_still_slows_the_rounds(self):
        self.budget.observe(HistoryUsage(200 * MB, LIMIT))
        self.budget.observe(HistoryUsage(330 * MB, LIMIT))
        self.assertGreater(self.budget.round_pace(), 60)

    def test_a_reading_that_still_shows_yesterday_is_corrected_when_it_drops(self):
        self.now = OPEN.replace(hour=8)
        self.budget.observe(HistoryUsage(LIMIT, LIMIT))
        self.assertFalse(self.budget.allows(Purpose.TODAY))
        self.budget.observe(HistoryUsage(0, LIMIT))
        self.assertTrue(self.budget.allows(Purpose.OPTIONAL))

    def test_a_clock_a_day_behind_empties_nothing_and_one_far_ahead_freezes_nothing(self):
        self.rounds(10)
        for _ in range(100):
            self.budget.count_kbars_query()
        self.now -= timedelta(days=1)
        self.assertEqual(self.budget.used(), 10 * COST)
        self.budget.count_kbars_query()
        self.now += timedelta(days=1)
        self.assertEqual((self.budget.used(), self.budget.allows(Purpose.OPTIONAL)), (10 * COST, True))
        self.budget.count_kbars_query()
        self.assertEqual(self.budget.tally.queries, 102)
        self.now += timedelta(days=900)
        self.rounds(1)
        self.now -= timedelta(days=900)
        self.assertEqual(self.budget.used(), 0)

    def test_two_environments_share_one_file_and_each_connection_takes_it_over(self):
        other = self.make()
        self.rounds(10)
        for _ in range(130):
            self.budget.count_kbars_query()
        self.budget.asked_for_round()
        self.assertTrue(other.allows(Purpose.OPTIONAL))
        other.reload()
        self.assertEqual((other.used(), other.allows(Purpose.OPTIONAL)), (10 * COST, False))
        self.assertEqual(other.last_round(), self.budget.last_round())
        self.path.unlink()
        other.reload()  # a file that cannot be read takes nothing away
        self.assertEqual((other.used(), other.tally.queries), (10 * COST, 130))
        base = Path(self.temp.name) / 'context-engines'
        self.assertEqual(tally_path(base / 'sinopac-live'), tally_path(base / 'sinopac-simulation'))
        self.assertEqual(tally_path(base).parent.name, 'market')

    def test_without_readings_the_tally_starts_from_nothing_at_the_reset_only(self):
        self.rounds(200)
        self.assertEqual(self.budget.used(), 200 * COST)
        self.now = OPEN.replace(hour=7, minute=59) + timedelta(days=1)
        self.assertEqual(self.budget.used(), 200 * COST)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.budget.used(), 0)

    def test_a_restart_keeps_the_tally_and_the_number_of_queries(self):
        self.rounds(10)
        self.budget.spent(bars=1000, answered=True)
        for _ in range(260):
            self.budget.count_kbars_query()
        self.budget = self.make()
        self.assertEqual(self.budget.used(), 10 * COST + 120_000)
        self.assertFalse(self.budget.allows(Purpose.TODAY))
        with self.assertRaises(DomainError) as caught:
            self.budget.count_kbars_query()
        self.assertEqual(caught.exception.code, 'history_quota_low')
        self.now = OPEN.replace(hour=13, minute=46)  # the limit is one of the session
        self.budget.count_kbars_query()
        self.assertTrue(self.budget.allows(Purpose.TODAY))
        self.now = OPEN + timedelta(days=1)
        self.budget.count_kbars_query()
        self.assertEqual(self.budget.tally.queries, 1)

    def test_a_damaged_or_unwritable_file_is_ignored_and_the_tally_goes_on(self):
        self.path.parent.mkdir(parents=True)
        good = asdict(self.budget.tally)
        broken = ({'spent': -1}, {'spent': '1'}, {'day': 'x'}, {'asked': float('nan')}, {'asked': float('inf')})
        for text in ('{', '[]', '{"day": 1}', '[' * 200_000, *(json.dumps({**good, **change}) for change in broken)):
            self.path.write_text(text, encoding='utf-8')
            with self.assertLogs('quantlab.trading.adapters.storage.market_traffic_store', 'WARNING'):
                self.assertEqual(self.make().used(), 0)
        self.path.unlink()
        self.path.mkdir()
        with self.assertLogs('quantlab.trading.adapters.storage.market_traffic_store', 'WARNING'):
            self.rounds(1)
        self.assertEqual(self.budget.used(), COST)


class ServiceQuotaTests(unittest.TestCase):
    def setUp(self):
        self.now, self.used = OPEN, 0
        self.stocks = tuple(stock(str(1000 + index)) for index in range(STOCKS))
        self.source = Source([quote('1000', OPEN)])
        self.service = SectorService(lambda: self.stocks, self.source, lambda: self.now)
        self.service.usage = lambda: None if self.used is None else HistoryUsage(self.used, LIMIT)
        self.service.traffic = TrafficBudget(lambda: self.now, lambda: STOCKS)

    def test_a_slowed_board_names_its_pace_and_stays_live_between_two_rounds(self):
        self.used = 280 * MB
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.state, view.interval_seconds, view.notice), ('LIVE', 120, 'QUOTA_SLOWED'))
        self.now += timedelta(seconds=125)
        self.assertEqual(self.service.board().state, 'LIVE')
        self.now += timedelta(seconds=30)
        self.assertEqual(self.service.board().state, 'STALE')

    def test_a_paused_board_asks_for_nothing_and_names_the_reset(self):
        self.service.refresh()
        self.used = 450 * MB
        self.now += timedelta(minutes=2)
        self.service.refresh()
        self.assertEqual(self.source.calls, 1)
        view = self.service.board()
        self.assertEqual((view.state, view.notice, view.stock_count), ('STALE', 'QUOTA_PAUSED', 1))
        self.assertEqual(view.resume_at, OPEN.replace(hour=8) + timedelta(days=1))
        self.assertEqual(loads(dumps(view)), view)
        self.assertFalse(self.service.due())
        self.now = OPEN.replace(hour=13, minute=29)
        self.service.refresh()
        self.now = OPEN.replace(hour=13, minute=35, second=2)
        self.assertTrue(self.service.due())  # the closing round does not wait for the recheck
        self.assertEqual(self.service.board().notice, 'QUOTA_PAUSED')
        self.service.refresh()
        self.assertEqual((self.source.calls, self.service.board().notice), (2, ''))

    def test_the_saved_interval_cannot_make_the_rounds_faster(self):
        self.service.interval_seconds = 5
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.interval_seconds, view.notice), (60, ''))
        self.assertEqual(self.service.round_in(), 85)  # 10:00:00 -> 10:01:25 -> 10:02:40, then every minute at that second

    def test_rounds_keep_a_full_minute_apart_and_none_of_the_minutes_is_left_out(self):
        self.now = OPEN.replace(hour=8, minute=55, second=1)
        asked = []
        while self.now < OPEN.replace(hour=13, minute=34, second=30):
            self.now += timedelta(seconds=self.service.round_in() + 0.04)  # a timer is always a little late
            asked.append(self.now)
            self.service.refresh()
        self.assertGreaterEqual(min(second - first for first, second in zip(asked, asked[1:])), timedelta(seconds=60))
        self.assertEqual(len({moment.strftime('%H:%M') for moment in asked}), 280)
        self.now = OPEN  # after a long stall: back to the usual second, and not sooner
        self.service.traffic.asked_for_round()
        self.assertEqual((self.now + timedelta(seconds=self.service.round_in())).second, 25)

    def test_a_reconnect_does_not_start_the_minute_anew(self):
        self.service.refresh()
        self.now += timedelta(seconds=5)
        self.service.disconnected()
        self.assertTrue(self.service.due())
        self.assertGreaterEqual(self.service.round_in(), 55)
        self.now = OPEN.replace(hour=14)
        self.assertEqual(self.service.round_in(), 0)  # the rule is one of the session

    def test_a_restart_does_not_start_the_minute_anew_and_a_clock_put_back_waits_one_minute_at_most(self):
        path = Path(self.enterContext(TemporaryDirectory())) / 'market_traffic.json'
        self.service.traffic = TrafficBudget(lambda: self.now, lambda: STOCKS, MarketTrafficStore(path))
        self.service.refresh()
        self.now += timedelta(seconds=10)
        again = SectorService(lambda: self.stocks, self.source, lambda: self.now)
        again.traffic = TrafficBudget(lambda: self.now, lambda: STOCKS, MarketTrafficStore(path))
        self.assertGreaterEqual(again.round_in(), 50)
        self.now -= timedelta(hours=1)
        waits = []
        while (left := again.round_in()) > 0:
            waits.append(left)
            self.now += timedelta(seconds=5)
        self.assertLessEqual(self.now, OPEN + timedelta(seconds=10) - timedelta(hours=1) + timedelta(seconds=90))
        self.assertGreaterEqual(len(waits), 12)

    def test_a_clock_put_forward_does_not_shorten_the_minute(self):
        elapsed = [0.0]
        self.service.clock = lambda: elapsed[0]
        for jump in (0, 20, 120, 3600, -120, -3600):
            with self.subTest(jump):
                self.service.refresh()
                self.now += timedelta(seconds=jump)
                waited = 0
                while self.service.round_in() > 0:
                    self.now += timedelta(seconds=1)
                    elapsed[0] += 1
                    waited += 1
                self.assertGreaterEqual(waited, 60)
                self.assertLessEqual(waited, 146)

    def test_the_first_rounds_of_a_session_are_never_shown_as_late_but_a_real_delay_is(self):
        self.now = OPEN.replace(hour=8, minute=55, second=1)
        self.source.rows = [quote('1000', self.now)]
        for _ in range(4):
            self.service.refresh()
            for _ in range(int(self.service.round_in()) + 3):  # the answer takes three seconds
                self.assertEqual(self.service.board().state, 'LIVE')
                self.now += timedelta(seconds=1)
        self.now += timedelta(seconds=30)
        self.assertEqual(self.service.board().state, 'STALE')

    def test_the_poller_asks_only_when_a_round_is_allowed(self):
        calls, answers = [], iter((30, 0, 0))

        def round_in():
            left = next(answers, 0)
            poller._kick.set()
            return left

        def refresh():
            calls.append(1)
            poller.stop()

        poller = SectorPoller(SimpleNamespace(due=lambda: True, refresh=refresh, interval_seconds=0), round_in)
        poller._run()
        self.assertEqual((calls, next(answers, 'used')), ([1], 'used'))

    def test_the_views_carry_a_known_notice_only(self):
        with self.assertRaises(DomainError):
            SectorBoardView('LIVE', notice='vendor text')


class WholeDayTests(unittest.TestCase):
    """Every situation an independent review asked for; see tests/market_quota_day.py for the broker."""

    FULL = {
        '500 B a row',
        '600 B a row',
        '15 downloads',
        'reading 5 min late',
        'reading 30 min late',
        '30 % unreadable',
        'reading stuck at 0',
        '12 year charts',
        '20 year charts',
        '2 GB',
    }

    def test_every_situation_reaches_the_close(self):
        for case in CASES:
            with self.subTest(case.name):
                (day,) = run_days(case)
                self.assertEqual(day.last_round, '13:34')
                self.assertGreaterEqual(day.shortest_gap, 60)
                self.assertTrue(day.closing and day.today_after_close)
                self.assertGreater(day.lowest_left, 0.10)  # the share no K-line query may touch
                self.assertLessEqual(day.queries, 260)
                if case.name in self.FULL:
                    self.assertEqual((day.minutes, [pace for _, pace in day.paces]), (280, [60]))
                    self.assertLess(day.longest_gap, 90)
                else:  # the allowance cannot pay a round a minute: slower first, every minute towards the close
                    self.assertGreaterEqual(day.minutes, 220)
                    self.assertEqual((day.longest_gap <= 180, day.paces[-1][1]), (True, 60))
                if case.charts == 12:
                    self.assertEqual(day.charts_done, 12)

    def test_troubles_that_come_together_cost_minutes_and_never_the_close_or_the_next_day(self):
        least = {  # minutes with a round, of 280: the troubled day, then the days after it
            'another program takes 30 % at 10:30': (265, 280, 280),
            'one reading says 99 % at 09:30': (269, 280, 280),
            'one reading says 95 % at 09:01, 30 min late': (269, 280, 280),
            'one reading says 99 % at 13:25': (269, 280, 280),
            'reset 20 min late, restart after a bad reading': (278, 280, 280),
            'reset 15 s late, two restarts, 10 downloads, 6 charts': (280, 280, 280),
        }
        for case in COMBINED:
            days = run_days(case)
            for index, day in enumerate(days):
                with self.subTest(case.name, day=index):
                    self.assertGreaterEqual(day.shortest_gap, 60)
                    self.assertTrue(day.closing and day.today_after_close)
                    self.assertGreaterEqual(day.last_round, '13:24')
                    # One point below the 10 % of a single trouble, for one case only: with readings 30 minutes late the
                    # price of a 900-byte row is learned 30 minutes late, and what was spent by then is already spent.
                    # Not to be lowered further: a new case that needs it means that the rules spend too much.
                    late = case.lag_minutes >= 30 and case.row_bytes >= 900
                    self.assertGreater(day.lowest_left, 0.09 if late else 0.10)
                    self.assertLessEqual(day.queries, 260)
                    self.assertLessEqual(day.longest_gap, 720)  # one wrong reading costs some ten minutes
                    self.assertGreaterEqual(day.minutes, least.get(case.name, (150, 150, 150))[index])
                    self.assertEqual(day.empties, 0)


if __name__ == '__main__':
    unittest.main()
