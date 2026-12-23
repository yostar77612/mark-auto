"""M12-A shadow recorder over its own SQLite file: live decisions, restarts, faults, and the comparison after the close."""

from collections import namedtuple
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
from time import perf_counter
import unittest
from unittest.mock import patch

from test_shadow_events import ES_DAYS, NORMAL_DAY, SETTLEMENTS, batch_ds18, ds18_day, es_day, history_before, path_bars, short
from quantlab.trading.adapters.storage.shadow_store import ShadowStore
from quantlab.trading.application import shadow_record
from quantlab.trading.application.shadow_contracts import ShadowQuery
from quantlab.trading.application.shadow_record import ShadowRecorder
from quantlab.trading.domain import research_strategies as es, shadow_events as rules
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.shadow import ShadowRuntime

D = Decimal
NOTHING = es.SessionSet((), ())
LAG = timedelta(milliseconds=200)
Row = namedtuple('Row', 'action leg side minute price reason')


class Kline:
    """The two reads the recorder makes of the K-line store."""

    def __init__(self):
        self.bars, self.synced, self.error = (), True, None

    def read(self, instrument_id, start, end):
        if self.error:
            raise DomainError(self.error)
        return tuple(row for row in self.bars if start <= row.start < end)

    def missing_ranges(self, instrument_id, start, end):
        return () if self.synced else ((start, end),)


def ticks_of(bar: LiveBar, lag: timedelta = LAG):
    """The four trades of a minute, in the order the price took, with the forming bar after each."""
    path = (bar.open, bar.low, bar.high, bar.close) if bar.close >= bar.open else (bar.open, bar.high, bar.low, bar.close)
    for count, (seconds, price) in enumerate(zip((1, 15, 30, 45), path), 1):
        seen = path[:count]
        forming = replace(bar, high=max(seen), low=min(seen), close=price, volume=count, final=False)
        source = bar.start + timedelta(seconds=seconds)
        yield Tick(bar.instrument_id, price, 1, source, source + lag, bar.trade_date), forming


class Harness:
    def __init__(self, folder, day=NORMAL_DAY, settlements=SETTLEMENTS, history=NOTHING):
        self.path = Path(folder) / 'market' / 'shadow_record.sqlite3'
        self.day, self.settlements, self.history = day, settlements, history
        self.clock = rules.session_open(day) - timedelta(minutes=5)
        self.kline, self.code, self.history_pending = Kline(), '', False
        self.live: list[LiveBar] = []
        self.start()

    def start(self):
        """A run of the program."""
        self.store = ShadowStore(self.path)
        self.recorder = ShadowRecorder(
            self.store,
            self.kline,
            settlement_days=lambda: self.settlements,
            history_sessions=lambda day: self.history,
            history_pending=lambda: self.history_pending,
            subscription=lambda: self.code,
            now=lambda: self.clock,
            commit='abc1234',
        )
        self.runtime = ShadowRuntime(self.recorder, autostart=False)

    def close(self):
        self.runtime.close()

    def drain(self):
        while not self.recorder.queue.empty():
            self.runtime.turn()
        self.runtime.turn()

    def tick(self, tick, forming):
        self.clock = tick.received_at
        self.recorder.offer_tick(tick, (*self.live, forming))
        self.drain()

    def feed(self, bars, *, poll=True, keep=True):
        for row in bars:
            for tick, forming in ticks_of(row):
                self.tick(tick, forming)
            if keep:
                self.live.append(replace(row, final=True))
            if poll:  # the market round that notices the minute is over
                self.clock = row.end + timedelta(seconds=1)
                self.recorder.offer_bars(row.instrument_id, tuple(self.live), self.clock, self.day)
                self.drain()

    def finalize(self, bars=None, at=None):
        if bars is not None:
            self.kline.bars = tuple(bars)
        self.clock = at or rules.session_open(self.day).replace(hour=14, minute=0)
        self.runtime.turn()

    def decisions(self, strategy_id='DS18'):
        return self.store.decisions(strategy_id, rules.strategy_version(strategy_id))

    def made(self, strategy_id='DS18'):
        return [Row(*short(row.event)) for row in self.decisions(strategy_id)]

    def view(self, strategy_id='DS18', **query):
        return self.recorder.view(ShadowQuery(strategy_id, **query))


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.folder.cleanup()

    def harness(self, folder='', **values) -> Harness:
        result = Harness(Path(self.folder.name) / (folder or str(len(self.harnesses))), **values)
        self.harnesses.append(result)
        return result


class Ds18LiveTests(RecorderTest):
    def test_minute_by_minute_the_decisions_are_those_of_the_whole_day(self):
        for kind in ('normal', 'stop', 'settlement', 'missing', 'missing_entry'):
            for poll in (True, False):
                with self.subTest(kind=kind, poll=poll):
                    day, bars = ds18_day(kind)
                    h = self.harness(day=day)
                    h.feed(bars, poll=poll)
                    self.assertEqual([tuple(row) for row in h.made()], batch_ds18(bars))
                    for row in h.decisions():
                        self.assertEqual((row.commit, row.params), ('abc1234', rules.strategy_params('DS18')))

    def test_what_is_recorded_is_the_first_trade_after_the_decision(self):
        day, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        entry, exit_ = h.decisions()[:2]
        # Decided when minute 45 closed; the first trade after that is the open of minute 46, which the model also takes.
        self.assertEqual((entry.decision_minute, entry.event.minute, entry.seen_price), (45, 46, bars[46].open))
        self.assertEqual(entry.source_at, bars[46].start + timedelta(seconds=1))
        self.assertEqual(entry.received_at, entry.source_at + LAG)
        self.assertEqual(entry.delay_seconds, D('1.200'))
        self.assertEqual((exit_.decision_minute, exit_.event.reason, exit_.seen_price), (140, 'time_exit', bars[141].open))
        self.assertEqual(rules.price_gap('ENTER', 1, entry.event.price, entry.seen_price), 0)

    def test_without_the_market_round_the_next_trade_is_the_seen_price(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars, poll=False)
        entry = h.decisions()[0]
        self.assertEqual(entry.source_at, bars[46].start + timedelta(seconds=15))
        self.assertNotEqual(entry.seen_price, bars[46].open)  # the trade that revealed the close is not after the decision

    def test_a_stop_is_recorded_at_the_trade_after_the_one_that_reached_it(self):
        _, bars = ds18_day('stop')
        h = self.harness()
        h.feed(bars)
        stop = next(row for row in h.decisions() if row.event.reason == 'stop')
        level = next(event for event in rules.ds18_replay(bars, SETTLEMENTS).events if event.reason == 'stop').price + 1
        trades = [tick for bar in bars for tick, _ in ticks_of(bar)]
        first = next(index for index, tick in enumerate(trades) if tick.source_at >= bars[stop.event.minute].start and tick.price <= level)
        self.assertEqual((stop.source_at, stop.seen_price), (trades[first + 1].source_at, trades[first + 1].price))
        self.assertEqual(stop.decision_minute, stop.event.minute)

    def test_trades_of_other_instruments_and_of_the_night_are_ignored(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        other = replace(bars[0], instrument_id='TWSE:2330')
        night = replace(bars[0], session='NIGHT')
        for row in (other, night):
            for tick, forming in ticks_of(row):
                h.tick(replace(tick, session=row.session), forming)
        self.assertFalse(h.path.exists())


class EsLiveTests(RecorderTest):
    def test_each_kind_of_day_is_recorded_as_the_whole_day_shows_it(self):
        for kind in ES_DAYS:
            seed, day, settlements, bars = es_day(kind)
            history = history_before(seed, day)
            h = self.harness(day=day, settlements=settlements, history=history)
            h.feed(bars, poll=kind != 'stop')
            for strategy_id in es.STRATEGY_IDS:
                with self.subTest(kind=kind, strategy=strategy_id):
                    whole = rules.es_replay(history, bars, strategy_id, day).events
                    made = h.made(strategy_id)
                    self.assertEqual(sorted(tuple(row) for row in made), sorted(short(event) for event in whole))
                    self.assertTrue(whole)

    def test_the_open_is_recorded_at_its_first_trade(self):
        seed, day, settlements, bars = es_day('entry')
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.feed(bars[:2])
        row = h.decisions('ES10')[0]
        self.assertEqual((row.event.action, row.decision_minute, row.seen_price), ('ENTER', -1, bars[0].open))
        self.assertEqual(row.source_at, bars[0].start + timedelta(seconds=1))

    def test_too_little_history_or_history_still_loading_is_unobserved(self):
        _, bars = ds18_day('normal')
        short_history = self.harness()
        short_history.feed(bars[:3])
        self.assertEqual(short_history.view('ES10').code, 'research_model_data_insufficient')
        self.assertEqual(short_history.view('DS18').state, 'RECORDING')
        loading = self.harness()
        loading.history_pending = True
        loading.feed(bars[:3])
        self.assertEqual((loading.view('ES18').state, loading.view('ES18').code), ('UNOBSERVED', 'shadow_history_pending'))


class UnobservedTests(RecorderTest):
    def judged(self, h, bars):
        h.finalize(bars)
        return h.store.days('DS18', rules.strategy_version('DS18'))[h.day]

    def test_a_whole_complete_day_is_observed(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        self.assertEqual(self.judged(h, bars), ('OBSERVED', ''))

    def test_a_late_start_decides_nothing_and_fills_nothing_in(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[30:])
        self.assertEqual(h.made(), [])
        self.assertEqual((h.view().state, h.view().code), ('UNOBSERVED', 'shadow_late_start'))
        self.assertEqual(self.judged(h, bars), ('UNOBSERVED', 'shadow_late_start'))

    def test_an_incomplete_minute_stops_the_day(self):
        _, bars = ds18_day('normal')
        for name, spoil in (('forming', True), ('dropped', False)):
            with self.subTest(name):
                h = self.harness()
                h.feed(bars[:20])
                if spoil:
                    h.feed((replace(bars[20], incomplete=True),), keep=False)
                else:
                    h.feed((bars[20],), keep=False)  # the market did not keep the minute: it was not complete
                h.feed(bars[21:])
                self.assertEqual(h.made(), [])
                self.assertTrue(h.store.minutes(NORMAL_DAY)[20][1])
                self.assertEqual(self.judged(h, bars), ('UNOBSERVED', 'shadow_minute_incomplete'))

    def test_a_minute_the_shadow_never_saw_is_found_after_the_close(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:200] + bars[201:])
        self.assertEqual(self.judged(h, bars), ('UNOBSERVED', 'shadow_minutes_missing'))

    def test_a_disconnection_or_a_refused_subscription_stops_the_day(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:20])
        h.recorder.offer_note('market_data_not_connected')
        h.drain()
        h.feed(bars[20:60])
        self.assertEqual(h.made(), [])
        self.assertEqual((h.view().state, h.view().code), ('UNOBSERVED', 'market_data_not_connected'))

        refused = self.harness()
        refused.code, refused.clock = 'subscription_limit_reached', rules.session_open(NORMAL_DAY) + timedelta(minutes=1)
        refused.recorder.periodic()
        self.assertEqual((refused.view().state, refused.view().code), ('UNOBSERVED', 'subscription_limit_reached'))
        self.assertEqual(refused.store.notes(NORMAL_DAY), [('*', 'subscription_limit_reached')])

    def test_a_disconnection_after_the_close_takes_nothing_from_the_day(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        h.clock = rules.session_open(NORMAL_DAY).replace(hour=13, minute=50)
        h.recorder.offer_note('market_data_not_connected')  # closing the program does this
        h.drain()
        self.assertEqual(self.judged(h, bars), ('OBSERVED', ''))

    def test_not_yet_connected_is_offline_and_not_a_lost_day(self):
        h = self.harness()
        h.code, h.clock = 'market_data_not_connected', rules.session_open(NORMAL_DAY) + timedelta(minutes=1)
        h.recorder.periodic()
        self.assertEqual((h.view().state, h.view().code), ('OFFLINE', 'market_data_not_connected'))
        self.assertFalse(h.path.exists())
        h.code = ''
        h.clock += timedelta(seconds=10)
        h.recorder.periodic()
        h.code = 'market_data_not_connected'  # received before and lost now
        h.clock += timedelta(seconds=10)
        h.recorder.periodic()
        self.assertEqual(h.store.notes(NORMAL_DAY), [('*', 'market_data_not_connected')])

    def test_a_full_queue_stops_the_day(self):
        _, bars = ds18_day('normal')
        with patch.object(shadow_record, 'QUEUE_LIMIT', 3):
            h = self.harness()
        h.feed(bars[:2])
        for tick, forming in ticks_of(bars[2]):
            h.clock = tick.received_at
            h.recorder.offer_tick(tick, (*h.live, forming))  # nobody takes them
        h.drain()
        self.assertEqual(h.store.notes(NORMAL_DAY)[-1:], [('*', 'shadow_queue_overflow')])

    def test_nothing_is_judged_before_the_stored_minutes_are_there(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        h.kline.synced = False
        h.finalize(bars)
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18')), {})
        h.kline.synced, h.kline.error = True, 'kline_store_checking'
        h.finalize(at=h.clock + timedelta(minutes=1))
        self.assertEqual((h.view().state, h.store.days('DS18', rules.strategy_version('DS18'))), ('WAITING', {}))
        h.kline.error = None
        h.finalize(at=h.clock + timedelta(minutes=1))
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18'))[NORMAL_DAY], ('OBSERVED', ''))

    def test_a_day_the_program_did_not_run_is_unobserved_and_a_holiday_is_no_day(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        h.finalize(bars)
        later = NORMAL_DAY + timedelta(days=2)  # NORMAL_DAY + 1 has no stored minute: a holiday
        missed = path_bars(later, ((0, 20000), (299, 20000)), 300)
        h.kline.bars = (*bars, *missed)
        for _ in range(3):
            h.finalize(at=rules.session_open(later) + timedelta(hours=8, minutes=_))
        days = h.store.days('DS18', rules.strategy_version('DS18'))
        self.assertEqual(sorted(days), [NORMAL_DAY, later])
        self.assertEqual(days[later], ('UNOBSERVED', 'shadow_not_running'))


class RestartTests(RecorderTest):
    def test_a_restart_records_nothing_twice_and_fills_nothing_in(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:100])
        first = h.decisions()
        self.assertEqual(len(first), 1)
        h.close()
        h.start()
        h.live = []
        h.feed(bars[:100])  # the same trades again
        self.assertEqual(h.decisions(), first)
        h.close()
        h.start()
        h.feed(bars[180:])  # the minutes in between are gone
        self.assertEqual(h.decisions(), first)
        h.finalize(bars)
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18'))[NORMAL_DAY][0], 'UNOBSERVED')
        with closing(sqlite3.connect(h.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*),COUNT(DISTINCT minute) FROM minutes').fetchone(), (220, 220))


class AddOnlyTests(RecorderTest):
    def test_an_event_of_an_earlier_minute_is_never_filled_in(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:10])
        past = rules.ShadowEvent('ENTER', NORMAL_DAY, NORMAL_DAY, 'ds18_morn_L', 1, 3, D('20007'))
        with patch.object(rules, 'replay', return_value=rules.Replay((past,))):
            h.feed(bars[10:12])
        self.assertEqual(h.made(), [])

    def test_the_first_row_of_a_decision_stays(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:50])
        (first,) = h.decisions()
        later = replace(first, seen_price=first.seen_price + 100, received_at=first.received_at + timedelta(hours=1), commit='other')
        h.store.add_decision(later)
        self.assertEqual(h.decisions(), (first,))


class VersionTests(RecorderTest):
    def test_days_before_a_new_version_are_not_judged_against_it(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        h.finalize(bars)
        old = rules.strategy_version('ES10')
        with patch.object(es, 'IBS_TH', D('0.3')):
            h.finalize(at=h.clock + timedelta(minutes=1))
            self.assertNotEqual(rules.strategy_version('ES10'), old)
            self.assertEqual(h.store.days('ES10', rules.strategy_version('ES10')), {})
            self.assertEqual(h.view('ES10').comparisons, ())
        self.assertIn(NORMAL_DAY, h.store.days('ES10', old))


class FaultTests(RecorderTest):
    def test_a_damaged_file_stops_the_record_and_is_left_as_it_is(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.path.parent.mkdir(parents=True)
        h.path.write_bytes(b'not a database at all' * 100)
        h.feed(bars[:60])  # nothing raises to the caller
        view = h.view()
        self.assertEqual((view.state, view.code, view.comparisons), ('STOPPED', 'shadow_store_damaged', ()))
        h.finalize(bars)
        self.assertEqual(h.path.read_bytes(), b'not a database at all' * 100)

    def test_a_failed_write_is_shown_and_the_day_given_up(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:10])
        with closing(sqlite3.connect(h.path, isolation_level=None)) as other:
            other.execute('BEGIN IMMEDIATE')  # somebody else holds the file
            with self.assertLogs(shadow_record.logger, 'ERROR'):
                h.feed(bars[10:11], poll=True)
            self.assertEqual((h.view().state, h.view().code), ('STOPPED', 'journal_failed'))
            other.execute('ROLLBACK')
        h.feed(bars[11:60])
        self.assertEqual(h.made(), [])  # writes work again, the day stays given up
        self.assertEqual((h.view().state, h.view().code), ('STOPPED', 'journal_failed'))
        h.clock += timedelta(seconds=10)
        h.recorder.periodic()
        self.assertIn(('*', 'journal_failed'), h.store.notes(NORMAL_DAY))

    def test_an_unexpected_error_stays_in_the_shadow(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:10])
        with patch.object(rules, 'replay', side_effect=ZeroDivisionError()), self.assertLogs(shadow_record.logger, 'ERROR'):
            h.feed(bars[10:12])
        self.assertEqual((h.view().state, h.view().code), ('STOPPED', 'shadow_failed'))

    def test_the_market_thread_is_never_made_to_wait(self):
        _, bars = ds18_day('normal')
        with patch.object(shadow_record, 'QUEUE_LIMIT', 1):
            h = self.harness()
        tick, forming = next(ticks_of(bars[0]))
        started = perf_counter()
        for _ in range(2000):
            h.recorder.offer_tick(tick, (forming,))
        self.assertLess(perf_counter() - started, 1)
        self.assertFalse(h.path.exists())  # handing over writes nothing


class ViewTests(RecorderTest):
    def test_an_observed_day_compares_trade_by_trade(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        before = h.view()
        self.assertEqual((before.comparisons, [row.result for row in before.today]), ((), ['PENDING', 'PENDING']))
        h.finalize(bars)
        view = h.view()
        self.assertEqual([row.result for row in view.comparisons], ['MATCH', 'MATCH'])
        self.assertEqual((view.today, view.observed_days, view.unobserved_days, view.trade_count), ((), 1, 0, 2))
        self.assertEqual((view.match_rate, view.mean_price_gap, view.simulated), (D('1'), D('0'), 'NO_ACCOUNT'))
        self.assertEqual(view.model_net_pnl, view.shadow_net_pnl)
        newest, oldest = view.comparisons
        self.assertEqual((newest.leg, oldest.leg, oldest.quantity), ('ds18_aft_S', 'ds18_morn_L', 1))
        self.assertEqual((oldest.model_entry_minute, oldest.shadow_entry_minute, oldest.shadow_entry_price), (46, 46, bars[46].open))
        self.assertEqual(oldest.model_entry_price, bars[46].open + 1)

    def test_worse_seen_prices_are_price_differences_with_their_cost(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:-1], poll=False)
        h.feed(bars[-1:])
        h.finalize(bars)
        view = h.view()
        morning = view.comparisons[-1]
        self.assertEqual(morning.result, 'PRICE')
        self.assertEqual(morning.price_gap_twd, morning.price_gap_points * 50)
        self.assertEqual(
            morning.price_gap_points,
            (morning.shadow_entry_price - bars[46].open) + (bars[141].open - morning.shadow_exit_price),
        )
        self.assertAlmostEqual(float(morning.model_net_pnl - morning.shadow_net_pnl), float(morning.price_gap_twd), delta=2)
        self.assertEqual(view.match_rate, D('1'))  # the actions agree

    def test_missed_and_extra_signals_name_the_minutes_that_differ(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        flat = path_bars(NORMAL_DAY, ((0, 20000), (299, 20000)), 300)  # what the store says afterwards: no signal at all
        h.finalize(flat)
        view = h.view(trade_date=NORMAL_DAY)
        self.assertEqual([row.result for row in view.comparisons], ['EXTRA', 'EXTRA'])
        self.assertEqual((view.match_rate, view.model_net_pnl, view.differences_date), (D('0'), D('0'), NORMAL_DAY))
        self.assertEqual(view.shadow_net_pnl, sum(row.shadow_net_pnl for row in view.comparisons))
        self.assertEqual(view.differences[0].minute, 1)
        self.assertEqual(view.differences[0].stored[3], 20000)

        missed = self.harness()
        missed.feed(flat)
        missed.finalize(bars)
        view = missed.view(trade_date=NORMAL_DAY)
        self.assertEqual([row.result for row in view.comparisons], ['MISSED', 'MISSED'])
        self.assertTrue(view.differences)
        self.assertEqual((view.model_net_pnl, view.shadow_net_pnl), (sum(row.model_net_pnl for row in view.comparisons), D('0')))
        self.assertEqual(h.view().differences, ())

    def test_an_unobserved_day_is_not_counted(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[30:])
        h.finalize(bars)
        view = h.view()
        self.assertEqual({row.result for row in view.comparisons}, {'UNOBSERVED'})
        self.assertEqual((view.match_rate, view.trade_count, view.model_net_pnl, view.unobserved_days), (None, 0, None, 1))

    def test_twenty_rows_unless_all_are_asked_for(self):
        h = self.harness()
        version = rules.strategy_version('DS18')
        day = date(2026, 1, 5)
        for number in range(25):
            current = day + timedelta(days=number)
            event = rules.ShadowEvent('ENTER', current, current, 'ds18_morn_L', 1, 46, D('100'))
            h.store.finalize(current, 'DS18', version, 'OBSERVED', '', (event,), {})
        self.assertEqual((len(h.view().comparisons), len(h.view(all_rows=True).comparisons)), (20, 25))
        self.assertEqual(h.view().comparisons[0].trade_date, day + timedelta(days=24))


class SpeedTests(RecorderTest):
    def test_a_whole_day_is_worked_through_far_faster_than_it_arrives(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        longest = 0.0
        step = h.recorder.step

        def timed(timeout=0.0):
            nonlocal longest
            started = perf_counter()
            result = step(timeout)
            longest = max(longest, perf_counter() - started)
            return result

        h.recorder.step = timed
        started = perf_counter()
        h.feed(bars)
        total = perf_counter() - started
        print(f'shadow day of 1200 trades: {total:.2f}s, longest single step {longest * 1000:.0f}ms')
        self.assertLess(total, 60)  # a day session is 18000 seconds
        self.assertLess(longest, 2)


if __name__ == '__main__':
    unittest.main()
