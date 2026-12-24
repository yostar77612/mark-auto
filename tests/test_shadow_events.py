"""M12-A rules of the shadow record: a day replayed minute by minute reports what one replay of the whole day reports.

The synthetic days here are also used by the recorder tests.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from random import Random
import unittest
from unittest.mock import patch

from quantlab.trading.domain import research_strategies as es, shadow_events as rules
from quantlab.trading.domain.intraday_models import build_intraday_sessions, run_ds18
from quantlab.trading.domain.live_bars import LiveBar

D = Decimal
NORMAL_DAY = date(2026, 3, 10)  # a Tuesday
SETTLEMENT_DAY = date(2026, 3, 18)  # the third Wednesday
SETTLEMENTS = frozenset({SETTLEMENT_DAY})
# Minutes without trades: in the holding and at the time exit and the forced close of one day, at both entries of another.
GAPS = {'missing': frozenset({60, 90, 91, 92, 141, 295, 296}), 'missing_entry': frozenset({46, 168})}


def bar(day: date, index: int, open_, high, low, close) -> LiveBar:
    start = rules.session_open(day) + timedelta(minutes=index)
    return LiveBar(rules.INSTRUMENT_ID, start, start + timedelta(minutes=1), day, 'DAY', D(open_), D(high), D(low), D(close), 4)


def path_bars(day: date, points, length: int, *, spread: int = 6) -> tuple[LiveBar, ...]:
    """Minutes that walk the closes through ``points`` ((minute, price) pairs), each with the same small range."""
    closes = []
    for index in range(length):
        for (left, a), (right, b) in zip(points, points[1:]):
            if left <= index <= right:
                closes.append(a + round((b - a) * (index - left) / max(1, right - left)))
                break
        else:
            closes.append(points[-1][1])
    result, previous = [], closes[0]
    for index, close in enumerate(closes):
        high, low = max(previous, close) + spread, min(previous, close) - spread
        result.append(bar(day, index, previous, high, low, close))
        previous = close
    return tuple(result)


def ds18_day(kind: str) -> tuple[date, tuple[LiveBar, ...]]:
    """A morning rise (DS18 goes long at minute 46) and an afternoon fall (it goes short), or a stop in between."""
    if kind == 'settlement':
        points = ((0, 20000), (45, 20090), (141, 20090), (146, 20090), (164, 19890), (284, 19890))
        return SETTLEMENT_DAY, path_bars(SETTLEMENT_DAY, points, es.SETTLEMENT_MINUTES)
    if kind == 'stop':
        points = ((0, 20000), (45, 20090), (70, 20090), (90, 19890), (143, 19890), (150, 19940), (180, 19850), (299, 19850))
    else:
        points = ((0, 20000), (45, 20090), (144, 20090), (184, 19890), (299, 19890))
    bars = path_bars(NORMAL_DAY, points, es.NORMAL_MINUTES)
    if kind in GAPS:
        bars = tuple(row for index, row in enumerate(bars) if index not in GAPS[kind])
    return NORMAL_DAY, bars


def batch_ds18(bars) -> list[tuple]:
    """The whole day through the research engine itself, as the shadow events."""
    result = run_ds18(build_intraday_sessions(bars, SETTLEMENTS), fixed_quantity=1, point_value=D('50'), fee_per_side=D('40'))
    events = []
    for trade in result.trades:
        events.append(('ENTER', trade.leg, trade.side, trade.entry_minute, trade.entry_fill, ''))
        if trade.reason != 'forced_close_tail_missing':
            events.append(('EXIT', trade.leg, trade.side, trade.exit_minute, trade.exit_fill, trade.reason))
    return events


def short(event: rules.ShadowEvent) -> tuple:
    return event.action, event.leg, event.side, event.minute, event.price, event.reason


def prefix_events(replay, bars) -> list[tuple]:
    """What becomes new with each minute, as the program sees the day grow."""
    seen, result = set(), []
    for count in range(1, len(bars) + 1):
        for event in replay(bars[:count]).events:
            if short(event) in seen:
                continue
            seen.add(short(event))
            assert event.minute == rules.minute_index(bars[count - 1], SETTLEMENTS), (event, count)
            result.append(short(event))
    return result


def session_dates(count: int, last: date) -> list[date]:
    result, day = [], last
    while len(result) < count:
        if day.weekday() < 5:
            result.append(day)
        day -= timedelta(days=1)
    return result[::-1]


@lru_cache(maxsize=None)
def daily_path(seed: int, count: int = 100) -> tuple[tuple[date, tuple[int, int, int, int]], ...]:
    """Daily open, high, low and close of a rising, noisy market: what the daily models buy dips of."""
    random, price, rows = Random(seed), 18000, []
    for day in session_dates(count, date(2026, 6, 30)):
        open_ = price + random.randint(-60, 60)
        close = open_ + random.randint(-170, 200)
        high = max(open_, close) + random.randint(5, 120)
        low = min(open_, close) - random.randint(5, 120)
        rows.append((day, (open_, high, low, close)))
        price = close
    return tuple(rows)


def daily_bars(day: date, prices, length: int = es.NORMAL_MINUTES) -> tuple[LiveBar, ...]:
    """One session with this daily bar: the open, then the low and the high, then the close."""
    open_, high, low, close = prices
    points = ((0, open_), (length // 4, low), (length * 2 // 3, high), (length - 1, close))
    return path_bars(day, points, length, spread=0)


def settlements_of(rows) -> frozenset[date]:
    """The third Wednesdays."""
    return frozenset(day for day, _ in rows if day.weekday() == 2 and 15 <= day.day <= 21)


@lru_cache(maxsize=None)
def history_before(seed: int, day: date) -> es.SessionSet:
    rows = daily_path(seed)
    settlements = settlements_of(rows)
    minutes = [item for current, (open_, high, low, close) in rows if current < day for item in _compact(current, open_, high, low, close)]
    return es.build_sessions(minutes, settlements, min_coverage=D('0'))


def _compact(day, open_, high, low, close):
    """A day in twelve minutes: its daily bar, and enough small minutes for the median minute range the models require."""
    first = (bar(day, 0, open_, open_, open_, open_), bar(day, 1, open_, high, low, close))
    return first + tuple(bar(day, index, close, close + 2, close - 2, close) for index in range(2, 12))


# (seed, date) of days on which the whole-day replay shows each kind of event, for ES10 and ES18 alike.
ES_DAYS = {
    'entry': (0, date(2026, 6, 18)),
    'rule_exit': (0, date(2026, 6, 8)),
    'max_hold': (1, date(2026, 6, 11)),
    'settlement_forced_close': (1, date(2026, 6, 17)),
    'stop': (19, date(2026, 6, 19)),
}


def es_day(kind: str) -> tuple[int, date, frozenset[date], tuple[LiveBar, ...]]:
    seed, day = ES_DAYS[kind]
    rows = daily_path(seed)
    settlements = settlements_of(rows)
    length = es.SETTLEMENT_MINUTES if day in settlements else es.NORMAL_MINUTES
    return seed, day, settlements, daily_bars(day, dict(rows)[day], length)


class Ds18PrefixTests(unittest.TestCase):
    def check(self, kind, reasons):
        _, bars = ds18_day(kind)
        whole = batch_ds18(bars)
        replayed = [short(event) for event in rules.ds18_replay(bars, SETTLEMENTS).events]
        self.assertEqual(replayed, whole)
        self.assertEqual(prefix_events(lambda part: rules.ds18_replay(part, SETTLEMENTS), bars), whole)
        self.assertTrue(set(reasons) <= {row[5] for row in whole}, whole)

    def test_a_normal_day(self):
        self.check('normal', ('', 'time_exit', 'forced_close'))

    def test_a_stop_day(self):
        self.check('stop', ('', 'stop'))

    def test_a_settlement_day(self):
        self.check('settlement', ('', 'forced_close'))

    def test_a_day_with_missing_minutes(self):
        self.check('missing', ('', 'time_exit', 'forced_close'))

    def test_a_day_without_the_minute_of_either_entry(self):
        self.check('missing_entry', ())
        self.assertEqual(rules.ds18_replay(ds18_day('missing_entry')[1], SETTLEMENTS).events, ())

    def test_the_end_of_the_data_is_not_an_exit(self):
        _, bars = ds18_day('normal')
        replay = rules.ds18_replay(bars[:100], SETTLEMENTS)
        self.assertEqual([event.action for event in replay.events], ['ENTER'])
        self.assertEqual((replay.position.leg, replay.position.side), ('ds18_morn_L', 1))

    def test_one_small_contract_at_its_own_cost(self):
        _, bars = ds18_day('normal')
        exit_ = next(event for event in rules.ds18_replay(bars, SETTLEMENTS).events if event.action == 'EXIT')
        entry = rules.ds18_replay(bars, SETTLEMENTS).events[0]
        self.assertEqual(exit_.quantity, 1)
        gross = (exit_.price - entry.price) * 50
        self.assertEqual(exit_.net_pnl, rules.round_trip_net('DS18', 1, entry.price, exit_.price, 1))
        self.assertLess(exit_.net_pnl, gross - 80)  # 40 a side and the tax


class StopTouchTests(unittest.TestCase):
    def test_a_price_exactly_at_the_stop_has_reached_it_on_both_sides(self):
        row = bar(NORMAL_DAY, 0, 100, 105, 95, 100)
        for side, stop, reached in ((1, 95, True), (1, 94, False), (-1, 105, True), (-1, 106, False)):
            with self.subTest(side=side, stop=stop):
                self.assertEqual(rules.touched(rules.OpenPosition('main', side, D(stop), NORMAL_DAY), row), reached)


class EsPrefixTests(unittest.TestCase):
    def test_every_kind_of_day_grows_to_the_whole_day(self):
        for strategy_id in es.STRATEGY_IDS:
            for kind in ES_DAYS:
                with self.subTest(strategy=strategy_id, kind=kind):
                    self._grows(strategy_id, kind)

    def _grows(self, strategy_id, kind):
        seed, day, settlements, bars = es_day(kind)
        history = history_before(seed, day)
        self.assertEqual(rules.history_gap(history, history.sessions[-1].trade_date), '')
        whole = [short(event) for event in rules.es_replay(history, bars, strategy_id, day).events]
        expected = ('ENTER', '') if kind == 'entry' else ('EXIT', kind)
        self.assertTrue(any((row[0], row[5]) == expected or kind == 'stop' and row[5] == 'stop_gap' for row in whole), whole)
        # Against the engine itself: the trades that enter or leave on the day, and the position still open.
        sessions = es.build_sessions(bars, settlements).sessions
        result = es.run_model(es.SessionSet((*history.sessions, *sessions), (), settlements), strategy_id)
        engine = [('ENTER', t.leg, t.side, t.entry_minute, t.entry_fill, '') for t in result.trades if t.entry_date == day]
        engine += [('EXIT', t.leg, t.side, t.exit_minute, t.exit_fill, t.reason) for t in result.trades if t.exit_date == day]
        held = result.position
        if held is not None and held.entry_date == day:
            engine.append(('ENTER', held.leg, held.side, 0, held.entry_fill, ''))
        self.assertEqual(sorted(whole), sorted(engine))
        # Minute by minute. Replaying all 300 takes too long: the ends, every minute around an event and every 17th.
        length = len(bars)
        around = {count for row in whole for count in (row[3], row[3] + 1, row[3] + 2) if 1 <= count <= length}
        counts = sorted({1, 2, length} | around | set(range(1, length, 17)))
        first_seen = {}
        for count in counts:
            for event in rules.es_replay(history, bars[:count], strategy_id, day).events:
                first_seen.setdefault(short(event), count)
        self.assertEqual(sorted(first_seen), sorted(whole))
        self.assertEqual({row: count - 1 for row, count in first_seen.items()}, {row: row[3] for row in whole})


class ComparisonTests(unittest.TestCase):
    def event(self, action, minute, price, reason='', side=1):
        return rules.ShadowEvent(action, NORMAL_DAY, NORMAL_DAY, 'leg1', side, minute, D(price), reason)

    def seen(self, action, minute, price, reason='', side=1):
        event = self.event(action, minute, price, reason, side)
        at = rules.session_open(NORMAL_DAY) + timedelta(minutes=minute)
        return rules.ShadowDecision('ES10', 'v', '{}', '', minute, event, D(price), at, at, D('0'))

    def test_the_five_results(self):
        entry, leave = self.event('ENTER', 0, '101'), self.event('EXIT', 60, '119', 'stop')
        sides = rules.TradeSides
        same = self.seen('ENTER', 0, '100'), self.seen('EXIT', 60, '120', 'stop')  # one point of slippage on each
        self.assertEqual(rules.classify(sides(entry, leave, *same)), 'MATCH')
        self.assertEqual(rules.classify(sides(entry, leave, self.seen('ENTER', 0, '103'), same[1])), 'PRICE')
        self.assertEqual(rules.classify(sides(entry, leave, same[0], self.seen('EXIT', 61, '120', 'stop'))), 'TIME')
        self.assertEqual(rules.classify(sides(entry, leave, same[0], self.seen('EXIT', 60, '120', 'rule_exit'))), 'TIME')
        self.assertEqual(rules.classify(sides(entry, leave, same[0], None)), 'MISSED')
        self.assertEqual(rules.classify(sides(entry, None, *same)), 'EXTRA')
        self.assertEqual(rules.classify(sides(None, None, *same)), 'EXTRA')

    def test_a_worse_price_is_a_positive_gap_for_both_sides_of_both_directions(self):
        for side in (1, -1):
            with self.subTest(side=side):
                entry_fill = D(100 + side)
                exit_fill = D(100 - side)
                self.assertEqual(rules.price_gap('ENTER', side, entry_fill, D(100 + 3 * side)), 3)
                self.assertEqual(rules.price_gap('EXIT', side, exit_fill, D(100 - 3 * side)), 3)
                self.assertEqual(rules.price_gap('ENTER', side, entry_fill, D(100)), 0)

    def test_an_observed_day_has_every_stored_minute_complete(self):
        _, bars = ds18_day('normal')
        seen = {index: False for index in range(len(bars))}
        self.assertEqual(rules.observation_gap(bars, seen, SETTLEMENTS), '')
        self.assertEqual(rules.observation_gap(bars, {}, SETTLEMENTS), 'shadow_not_running')
        self.assertEqual(rules.observation_gap(bars, {**seen, 7: True}, SETTLEMENTS), 'shadow_minute_incomplete')
        self.assertEqual(rules.observation_gap(bars, {k: v for k, v in seen.items() if k != 7}, SETTLEMENTS), 'shadow_minutes_missing')
        # A minute without trades is not stored either, so it is not missing.
        self.assertEqual(rules.observation_gap(bars[:7] + bars[8:], {k: v for k, v in seen.items() if k != 7}, SETTLEMENTS), '')

    def test_a_download_covers_a_day_with_every_minute_seen_complete(self):
        _, bars = ds18_day('normal')
        seen = {index: False for index in range(len(bars))}
        self.assertTrue(rules.history_covers(bars, seen, SETTLEMENTS))
        self.assertTrue(rules.history_covers(bars, {}, SETTLEMENTS))
        self.assertFalse(rules.history_covers(bars[:7] + bars[8:], seen, SETTLEMENTS))
        self.assertFalse(rules.history_covers(bars[:-1], seen, SETTLEMENTS))
        # Of a minute that was not seen complete nothing can be demanded.
        self.assertTrue(rules.history_covers(bars[:7] + bars[8:], {**seen, 7: True}, SETTLEMENTS))

    def test_only_weekday_day_session_minutes_count(self):
        saturday = bar(date(2026, 3, 14), 0, 1, 1, 1, 1)
        self.assertIsNone(rules.minute_index(saturday, SETTLEMENTS))
        self.assertEqual(rules.minute_index(bar(NORMAL_DAY, 299, 1, 1, 1, 1), SETTLEMENTS), 299)
        self.assertIsNone(rules.minute_index(bar(NORMAL_DAY, 300, 1, 1, 1, 1), SETTLEMENTS))
        self.assertIsNone(rules.minute_index(bar(SETTLEMENT_DAY, 285, 1, 1, 1, 1), SETTLEMENTS))
        night = LiveBar(
            rules.INSTRUMENT_ID,
            datetime(2026, 3, 10, 8, 0, tzinfo=es.TAIPEI),
            datetime(2026, 3, 10, 8, 1, tzinfo=es.TAIPEI),
            NORMAL_DAY,
            'NIGHT',
            D(1),
            D(1),
            D(1),
            D(1),
            1,
        )
        self.assertIsNone(rules.minute_index(night, SETTLEMENTS))

    def test_a_changed_parameter_is_a_new_version(self):
        versions = {strategy_id: rules.strategy_version(strategy_id) for strategy_id in ('DS18', 'ES10', 'ES18')}
        self.assertEqual({key: value.split('.')[0] for key, value in versions.items()}, {'DS18': 'D-0043', 'ES10': 'E-0057', 'ES18': 'E-0103'})
        with patch.object(es, 'IBS_TH', D('0.3')):
            self.assertNotEqual(rules.strategy_version('ES10'), versions['ES10'])
            self.assertEqual(rules.strategy_version('DS18'), versions['DS18'])


if __name__ == '__main__':
    unittest.main()
