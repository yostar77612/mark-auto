"""How the daily account queries are shared out, and when the positions and the quotes are asked for."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.storage.market_traffic_store import AccountQueryStore
from quantlab.trading.application.account_queries import AccountQueries, PositionReads
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.quote_rounds import QuoteRounds
from quantlab.trading.domain.account_quota import EVENTS, MOST, PER_DAY, REST, SLOWEST, SPARING, WATCH, read_pace, watched
from quantlab.trading.domain.market_quota import Purpose, engine_bytes_ahead
from quantlab.trading.domain.validation import DomainError

TAIPEI = ZoneInfo('Asia/Taipei')
MONDAY = datetime(2026, 12, 28, tzinfo=TAIPEI)


def at(hour, minute=0, second=0, day=0):
    return MONDAY + timedelta(days=day, hours=hour, minutes=minute, seconds=second)


class Clock:
    def __init__(self, value):
        self.value = value

    def now(self):
        return self.value


class PaceTests(unittest.TestCase):
    def test_no_pace_of_the_watch_lets_the_facts_grow_older_than_thirty_seconds(self):
        self.assertLess(max(WATCH, SPARING), 30)
        self.assertLess(MOST, PER_DAY)
        for hour, inside in ((7.99, False), (8, True), (8.75, True), (13.75, True), (13.99, True), (14, False), (22, False)):
            self.assertEqual(watched(MONDAY + timedelta(hours=hour)), inside, hour)
        self.assertFalse(watched(at(10, day=5)))

    def test_a_held_position_is_served_to_the_last_query_and_an_idle_watch_stops_before(self):
        self.assertEqual(read_pace(at(8), 0, 0, held=False), WATCH)
        self.assertEqual(read_pace(at(9), 2150, 2150, held=False), None)
        self.assertEqual(read_pace(at(9), 2150, 2150, held=True), SPARING)
        self.assertEqual(read_pace(at(9), MOST - 1, 0, held=True), SPARING)
        self.assertEqual(read_pace(at(9), 0, MOST, held=True), None)
        self.assertEqual(read_pace(at(9), 1900, 1900, held=False), SPARING)

    def test_the_night_never_takes_what_the_next_watch_needs_on_the_same_calendar_day(self):
        self.assertEqual(read_pace(at(20), 1500, 1500, held=True), REST)
        self.assertEqual(read_pace(at(20), 1500, 1500, held=False, wanted=True), SPARING)
        self.assertEqual(read_pace(at(3), 200, 2600, held=False), REST)
        self.assertEqual(read_pace(at(3), 200, MOST - EVENTS + 1, held=False), SLOWEST)
        self.assertEqual(read_pace(at(3), MOST - 1440 - EVENTS + 1, 0, held=False, wanted=True), SLOWEST)
        self.assertIsNone(read_pace(at(3), MOST - 864 - 50, 0, held=False))


class CountTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = AccountQueryStore(Path(folder.name) / 'market' / 'account_queries.json')
        self.clock = Clock(at(23, 59))

    def test_the_count_survives_a_restart_and_both_possible_days_must_have_turned(self):
        queries = AccountQueries(self.clock.now, self.store)
        for _ in range(3):
            queries.count()
        again = AccountQueries(self.clock.now, self.store)
        self.assertEqual(again.left(), MOST - 3)
        self.clock.value = at(0, 1, day=1)
        again.count()
        self.assertEqual((again.tally.asked_today, again.tally.asked_since_reset, again.left()), (1, 4, MOST - 4))
        self.clock.value = at(8, 0, day=1)
        self.assertEqual(again.left(), MOST - 1)

    def test_two_engines_of_one_program_share_the_count_and_a_damaged_file_does_not_stop_it(self):
        first, second = AccountQueries(self.clock.now, self.store), AccountQueries(self.clock.now, self.store)
        first.count()
        second.count()
        self.assertEqual(second.left(), MOST - 2)
        self.store.path.write_text('{"today": 5}', encoding='utf-8')
        with self.assertLogs('quantlab.trading.adapters.storage.market_traffic_store', 'WARNING') as logs:
            second.count()
        self.assertIn('account query tally ignored', logs.output[0])
        self.assertEqual(second.left(), MOST - 3)

    def test_a_persisted_burst_blocks_a_restarted_engine_without_spending_the_daily_count(self):
        self.clock.value = at(10)
        first = AccountQueries(self.clock.now, self.store)
        for _ in range(25):
            first.reserve(futures=False)
        self.clock.value = at(10, 0, 1)
        again = AccountQueries(self.clock.now, AccountQueryStore(self.store.path))
        before = (again.tally.asked_today, again.tally.asked_since_reset, again.left())
        with self.assertRaises(DomainError) as refused:
            again.reserve(futures=True)
        self.assertEqual(refused.exception.code, 'rate_limited')
        self.assertEqual((again.tally.asked_today, again.tally.asked_since_reset, again.left()), before)
        self.clock.value = at(10, 0, 5)
        again.reserve(futures=True)
        self.assertEqual(again.tally.asked_today, before[0] + 1)
        self.assertEqual(again.tally.asked_since_reset, before[1] + 1)
        self.assertEqual(again.left(), before[2] - 1)


class PositionReadTests(unittest.TestCase):
    def test_three_accounts_share_one_allowance_across_two_watches(self):
        accounts = frozenset('ABC')
        last = dict.fromkeys(accounts)
        for second in range(0, 2 * 86400, 5):
            self.clock.value = MONDAY + timedelta(seconds=second)
            self.reads.begin({}, accounts, held=True)
            for account in accounts:
                if self.reads.wanted(account, last[account], ()):
                    last[account] = self.clock.value
                if watched(self.clock.value):
                    self.assertLess((self.clock.value - last[account]).total_seconds(), 30)
            self.assertGreater(self.queries.left(), 0)

    def test_four_held_accounts_stay_fresh_through_the_day_session_below_the_daily_cap(self):
        accounts = frozenset('ABCD')
        last = dict.fromkeys(accounts)
        oldest = 0.0
        min_left = MOST
        max_asked = 0
        now = at(8)
        end = at(14, day=1)
        step = timedelta(seconds=0.5)
        day0_start, day0_end = at(8, 45), at(13, 45)
        day1_start, day1_end = at(8, 45, day=1), at(13, 45, day=1)
        while now <= end:
            self.clock.value = now
            self.reads.begin({}, accounts, held=True)
            in_session = (day0_start <= now <= day0_end) or (day1_start <= now <= day1_end)
            for account in accounts:
                if self.reads.wanted(account, last[account], ()):
                    last[account] = now
                if in_session:
                    if last[account] is None:
                        self.fail(f'no observation for {account} at {now}')
                    age = (now - last[account]).total_seconds()
                    if age > oldest:
                        oldest = age
            left = self.queries.left()
            if left < min_left:
                min_left = left
            asked = max(self.queries.tally.asked_today, self.queries.tally.asked_since_reset)
            if asked > max_asked:
                max_asked = asked
            now += step
        self.assertLess(oldest, 30)
        self.assertGreater(min_left, 0)
        self.assertLess(max_asked, MOST)
        self.assertLess(max_asked, PER_DAY)

    def test_connection_and_refresh_share_burst_and_daily_limits(self):
        for _ in range(24):
            self.queries.reserve(futures=False)
        self.assertTrue(self.round())
        with self.assertRaises(DomainError) as refused:
            self.queries.reserve(futures=True)
        self.assertEqual(refused.exception.code, 'rate_limited')
        self.clock.value += timedelta(seconds=5)
        self.queries.reserve(futures=True)
        self.assertEqual(self.queries.left(), MOST - 2)
        while self.queries.left():
            self.queries.count()
        with self.assertRaises(DomainError):
            self.queries.reserve(futures=True)
        self.assertEqual(self.queries.left(), 0)

    def setUp(self):
        self.clock = Clock(at(10))
        self.queries = AccountQueries(self.clock.now)
        self.reads = PositionReads(self.clock.now, self.queries)
        self.read_at = None

    def round(self, seconds=0.5, *, local=(), remote=(), fails=False, held=False):
        self.clock.value += timedelta(seconds=seconds)
        self.reads.begin({'F': local}, frozenset('F'), held=held)
        read = self.reads.wanted('F', self.read_at, remote)
        if read:
            self.read_at = None if fails else self.clock.now()
        return read

    def test_unchanged_facts_are_read_every_fifteen_seconds_and_any_change_at_once(self):
        self.assertEqual([self.round() for _ in range(61)], [index in (0, 30, 60) for index in range(61)])
        self.assertTrue(self.round(remote=('filled',)))
        self.assertFalse(self.round(remote=('filled',)))
        self.assertTrue(self.round(remote=('filled',), local=('lot',)))
        self.assertFalse(self.round(remote=('filled',), local=('lot',)))
        self.assertEqual(self.queries.left(), MOST - 5)

    def test_a_refused_round_is_checked_again_at_once_and_a_lasting_refusal_ever_more_slowly(self):
        self.round()
        self.reads.doubt(('F',))
        asked = 0
        for _ in range(1200):
            asked += self.round()
        self.assertEqual(asked, 10 + 12 + 38)  # five seconds of rounds, then every 2 and every 15 seconds
        self.reads.settled()
        self.assertFalse(self.round())

    def test_a_failed_query_leaves_nothing_to_go_by_and_backs_off(self):
        self.assertTrue(self.round(fails=True))
        asked = refused = 0
        for _ in range(1200):
            try:
                asked += self.round(fails=True)
            except DomainError as error:
                self.assertEqual(error.code, 'manual_account_observation_required')
                refused += 1
        self.assertEqual((asked, asked + refused), (60, 1200))
        self.reads.settled()
        self.assertTrue(self.round())
        self.reads.settled()
        self.assertFalse(self.round())

    def test_the_last_query_is_never_exceeded(self):
        self.round()
        while self.queries.left():
            self.queries.count()
        self.assertFalse(self.round(60))  # nothing changed: the facts grow old and every rule refuses them
        with self.assertRaises(DomainError):
            self.round(remote=('filled',))
        self.assertEqual(self.queries.left(), 0)

    def test_a_stock_only_round_still_reads_every_fifteen_seconds_when_futures_allowance_is_exhausted(self):
        while self.queries.left():
            self.queries.count()
        self.assertEqual(self.queries.left(), 0)
        self.clock.value += timedelta(seconds=5)
        read_at = None
        asked = []
        for _ in range(61):
            self.clock.value += timedelta(seconds=0.5)
            self.reads.begin({'S': ()}, frozenset(), held=False)
            read = self.reads.wanted('S', read_at, ())
            if read:
                read_at = self.clock.now()
            asked.append(read)
        self.assertEqual(asked, [index in (0, 30, 60) for index in range(61)])
        self.assertEqual(self.queries.left(), 0)

    def day(self, *, held=False, wanted=False, changes=0):
        """From 08:00 to 08:00 in rounds of half a second: the queries, and the oldest facts of the day session."""
        self.clock.value = at(8) - timedelta(seconds=0.5)
        oldest = 0
        for index in range(172800):
            change = changes and index * changes // 172800
            if wanted:
                self.reads.wanted_until = self.clock.now() + timedelta(minutes=5)
            try:
                self.round(local=(change,), held=held)
            except DomainError:
                self.read_at = at(0)
            if at(8, 45) <= self.clock.now() <= at(13, 45):
                oldest = max(oldest, (self.clock.now() - self.read_at).total_seconds())
        return MOST - self.queries.left(), oldest

    def test_a_whole_day_held_or_not_fits_with_fresh_facts_through_the_day_session(self):
        for held in (False, True):
            with self.subTest(held=held):
                self.setUp()
                asked, oldest = self.day(held=held)
                self.assertIn(asked, range(2500, 2521))
                self.assertLessEqual(oldest, 15)

    def test_a_day_of_many_orders_or_of_commands_all_night_ends_below_the_limit(self):
        for options in ({'changes': 900, 'held': True}, {'wanted': True}):
            with self.subTest(**options):
                self.setUp()
                asked, oldest = self.day(**options)
                self.assertLess(asked, MOST)
                self.assertLessEqual(oldest, 15)

    def test_a_clock_put_back_reads_again(self):
        self.round()
        self.assertTrue(self.round(-60))


class QuoteRoundTests(unittest.TestCase):
    KEYS = ('A', 'B', 'C', 'D', 'E')

    def setUp(self):
        self.rounds, self.now = QuoteRounds(), at(10)

    def ask(self, held=(), closed=()):
        self.now += timedelta(seconds=0.5)
        return self.rounds.choose(self.KEYS, frozenset(held), lambda key: key not in closed, self.now)

    def test_a_held_contract_is_asked_for_in_every_round_the_others_every_two_seconds(self):
        asked = [self.ask(held=('B',))[0] for _ in range(9)]
        self.assertEqual(asked, [self.KEYS if index % 4 == 0 else ('B',) for index in range(9)])

    def test_out_of_the_session_even_a_held_contract_is_asked_for_every_five_minutes_and_at_once_when_it_starts(self):
        asked = [self.ask(held=('B',), closed=self.KEYS)[0] for _ in range(1300)]
        self.assertEqual([index for index, keys in enumerate(asked) if keys], [0, 600, 1200])
        self.assertEqual(self.ask(held=('B',)), (self.KEYS, False))

    def test_a_contract_left_out_three_times_is_asked_for_alone_in_place_of_a_joint_query(self):
        missing = DomainError('reconciliation_required', 'quote missing')
        seen = []
        for _ in range(24):
            keys, alone = self.ask(held=('A', 'B'))
            seen.append((keys, alone))
            if not alone:
                self.rounds.answered({key: missing if key == 'C' else None for key in keys})
        self.assertEqual([index for index, row in enumerate(seen) if row[1]], [9, 19])
        self.assertTrue(all(row[0] == ('C',) for row in seen if row[1]))
        self.assertTrue(all({'A', 'B'} <= set(row[0]) for row in seen if not row[1]))

    def test_while_every_joint_query_fails_the_held_contract_goes_first_and_the_others_keep_a_turn(self):
        failed = DomainError('reconciliation_required', 'quote query failed')
        single = []
        for index in range(60):
            keys, alone = self.ask(held=('B',))
            if alone:
                single.append((index, keys[0]))
            else:
                self.rounds.answered(dict.fromkeys(keys, failed))
        held = [index for index, key in single if key == 'B']
        self.assertEqual(held[0], 3)
        self.assertLessEqual(max(late - early for early, late in zip(held, held[1:])), 4)  # two seconds
        self.assertEqual({key for _, key in single}, set(self.KEYS))
        self.assertTrue(all(late - early > 1 for (early, _), (late, _) in zip(single, single[1:])))


class ReserveTests(unittest.TestCase):
    def test_what_the_engine_still_needs_today_is_kept_from_the_board_and_the_downloads(self):
        self.assertEqual(engine_bytes_ahead(at(8), 5, 1), 46_035_000)
        self.assertEqual(engine_bytes_ahead(at(8, 40), 5, 1), 46_035_000)
        self.assertEqual([engine_bytes_ahead(moment, 5, 1) for moment in (at(7), at(13, 50), at(22), at(10, day=5))], [0] * 4)
        self.assertGreater(engine_bytes_ahead(at(10), 5, 4), engine_bytes_ahead(at(10), 5, 1))
        budget = TrafficBudget(lambda: at(10), lambda: 2000)
        budget.spent(rows=(budget.limit * 85 // 100) // 450, answered=True)
        self.assertTrue(budget.allows(Purpose.TODAY))
        self.assertIsNotNone(budget.round_pace())
        budget.engine_ahead = lambda: engine_bytes_ahead(at(10), 5, 1)
        self.assertFalse(budget.allows(Purpose.TODAY))
        self.assertIsNone(budget.round_pace())


if __name__ == '__main__':
    unittest.main()
