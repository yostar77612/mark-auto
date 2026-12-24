"""M12-A shadow recorder over its own SQLite file: live decisions, restarts, faults, and the comparison after the close."""

from collections import namedtuple
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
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
    """The reads the recorder makes of the K-line store."""

    def __init__(self):
        self.bars, self.synced, self.error = (), True, None
        self.downloaded = True  # every stored minute came with the history download
        self.unsynced: set[date] = set()  # days the download has not reached
        self.before: tuple[LiveBar, ...] = ()  # the trading day before, which the daily models decide by
        self.revision = 0  # moves with every write

    def read(self, instrument_id, start, end):
        if self.error:
            raise DomainError(self.error)
        return tuple(row for row in (*self.before, *self.bars) if start <= row.start < end)

    def missing_ranges(self, instrument_id, start, end):
        return () if self.synced and start.astimezone(es.TAIPEI).date() not in self.unsynced else ((start, end),)

    def history_downloaded(self, instrument_id, start, end):
        return self.downloaded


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
        if history.sessions:
            last = history.sessions[-1]
            self.kline.before = path_bars(last.trade_date, ((0, 20000), (last.expected - 1, 20000)), last.expected)
        self.previous = None  # the trading day before; None takes the last day of the history to be it
        self.loads: list[date] = []
        self.asked_again: list[date] = []
        self.live: list[LiveBar] = []
        self.start()

    def start(self):
        """A run of the program."""
        self.store = ShadowStore(self.path)
        self.recorder = ShadowRecorder(
            self.store,
            self.kline,
            settlement_days=lambda: self.settlements,
            history_sessions=self.sessions,
            previous_trading_day=self.previous_day,
            history_pending=lambda: self.history_pending,
            ask_again=self.asked_again.append,
            subscription=lambda: self.code,
            now=lambda: self.clock,
            commit='abc1234',
        )
        self.runtime = ShadowRuntime(self.recorder, autostart=False)

    def sessions(self, day):
        self.loads.append(day)
        return self.history

    def previous_day(self, day):
        if self.previous is not None:
            return self.previous
        return self.history.sessions[-1].trade_date if self.history.sessions else day - timedelta(days=1)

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

    def day_notes(self):
        """What was given up for every strategy."""
        return [code for strategy_id, code in self.store.notes(self.day) if strategy_id == '*']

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


class NoTradeAtTheOpenTests(RecorderTest):
    def test_a_decision_the_model_does_not_take_up_waits_no_longer(self):
        """The entry of minute 46 was decided at the close of 45, and there was no trade in 46: the model does not enter."""
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:46])
        self.assertEqual([row.key[0] for row in h.recorder._day.pending], ['ENTER'])
        with patch.object(rules, 'replay', return_value=rules.Replay()):
            h.feed(bars[47:49])
            self.assertEqual(h.recorder._day.pending, [])
        self.assertEqual(h.made(), [])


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


class JudgeInputTests(RecorderTest):
    def test_a_day_is_judged_only_from_downloaded_minutes(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        h.kline.downloaded = False  # what the live trades left in the store would be compared with itself
        h.finalize(bars)
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18')), {})
        h.kline.downloaded = True
        h.finalize(at=h.clock + timedelta(minutes=1))
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18'))[NORMAL_DAY], ('OBSERVED', ''))

    def test_a_day_is_judged_ten_minutes_after_its_close(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        end = rules.session_end(NORMAL_DAY, False)
        h.finalize(bars, at=end + timedelta(minutes=9, seconds=59))
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18')), {})
        h.finalize(at=end + timedelta(minutes=10, seconds=31))
        self.assertIn(NORMAL_DAY, h.store.days('DS18', rules.strategy_version('DS18')))

    def test_without_the_day_before_the_daily_models_neither_decide_nor_are_judged(self):
        seed, day, settlements, bars = es_day('entry')
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.previous = day - timedelta(days=1)
        while h.previous == h.history.sessions[-1].trade_date:
            h.previous -= timedelta(days=1)
        h.previous = h.history.sessions[-1].trade_date + timedelta(days=1)  # a trading day the store lacks
        h.feed(bars[:3])
        for strategy_id in es.STRATEGY_IDS:
            self.assertEqual(h.made(strategy_id), [])
            self.assertEqual((h.view(strategy_id).state, h.view(strategy_id).code), ('UNOBSERVED', 'shadow_previous_day_missing'))
        self.assertEqual(h.view('DS18').state, 'RECORDING')  # it needs no earlier day

    def test_the_day_before_missing_when_judged_is_unobserved(self):
        seed, day, settlements, bars = es_day('entry')
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.feed(bars)
        h.previous = h.history.sessions[-1].trade_date + timedelta(days=1)
        h.finalize(bars)
        self.assertEqual(h.store.days('ES10', rules.strategy_version('ES10'))[day], ('UNOBSERVED', 'shadow_previous_day_missing'))

    def test_the_history_is_loaded_before_the_open(self):
        seed, day, settlements, bars = es_day('entry')
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.clock = rules.session_open(day) - timedelta(minutes=30)
        h.recorder.periodic()
        self.assertEqual(h.loads, [day])
        h.feed(bars[:2])
        self.assertEqual(h.loads, [day])  # nothing left to load when the first trade waits
        self.assertTrue(h.made('ES10'))

    def test_history_not_ready_before_the_open_is_asked_again(self):
        seed, day, settlements, bars = es_day('entry')
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.history_pending, h.clock = True, rules.session_open(day) - timedelta(minutes=30)
        h.recorder.periodic()
        self.assertEqual(h.loads, [])
        h.history_pending = False
        h.clock += timedelta(minutes=2)
        h.recorder.periodic()
        self.assertEqual(h.loads, [day])


class HistoryBeforeTheOpenTests(RecorderTest):
    """N3: the daily models decide by the day before, so that day has to be there, whole, and stay as it was."""

    def day_of(self, kind='entry'):
        seed, day, settlements, bars = es_day(kind)
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.clock = rules.session_open(day) - timedelta(minutes=30)
        return h, bars

    def assert_refused(self, h, code):
        for strategy_id in es.STRATEGY_IDS:
            self.assertEqual(h.made(strategy_id), [])
            self.assertEqual((h.view(strategy_id).state, h.view(strategy_id).code), ('UNOBSERVED', code))
        self.assertEqual(h.view('DS18').state, 'RECORDING')

    def test_a_day_before_that_is_not_all_downloaded_is_not_decided_by(self):
        def not_covered(h):
            h.kline.unsynced = {h.history.sessions[-1].trade_date}

        def from_live(h):
            h.kline.downloaded = False

        def less_than_seen(h):  # the download was marked as done, and the shadow of that day saw trades until the close
            last = h.kline.before[-1]
            h.store.add_minute(last.trade_date, 299, last, False)
            h.kline.before = h.kline.before[:226]  # to 12:30

        def nothing(h):
            h.kline.before = ()

        for spoil in (not_covered, from_live, less_than_seen, nothing):
            with self.subTest(spoil.__name__):
                h, bars = self.day_of()
                spoil(h)
                h.recorder.periodic()
                h.feed(bars[:3])
                self.assert_refused(h, 'shadow_previous_day_incomplete')

    def test_a_day_before_without_its_last_minute_is_whole_only_for_who_saw_it_end(self):
        """No download says whether the last minute had no trade or is missing; a shadow that ran all that day does."""
        for verdict in ('', 'UNOBSERVED', 'OBSERVED'):
            with self.subTest(verdict):
                h, bars = self.day_of()
                before, h.kline.before = h.kline.before, h.kline.before[:-1]
                day = before[0].trade_date
                if verdict:
                    for index, row in enumerate(h.kline.before):
                        h.store.add_minute(day, index, row, False)
                    h.store.finalize(day, 'DS18', rules.strategy_version('DS18'), verdict, '', (), {})
                h.feed(bars[:3])
                if verdict == 'OBSERVED':
                    self.assertTrue(h.made('ES10'))
                else:
                    self.assert_refused(h, 'shadow_previous_day_incomplete')

    def test_the_day_before_is_asked_for_once_when_it_is_found_incomplete_before_the_open(self):
        h, bars = self.day_of()
        previous, whole = h.history.sessions[-1].trade_date, h.kline.before
        h.kline.before = whole[:200]
        for _ in range(5):
            h.recorder.periodic()
            h.clock += timedelta(minutes=2)
        self.assertEqual(h.asked_again, [previous])
        h.kline.before, h.kline.revision = whole, 1  # it came
        h.recorder.periodic()
        h.feed(bars[:3])
        self.assertTrue(h.made('ES10'))

        for spoil in (lambda h: None, lambda h: setattr(h, 'history_pending', True)):  # nothing is wrong, or it is on its way
            h, _ = self.day_of()
            spoil(h)
            h.recorder.periodic()
            self.assertEqual(h.asked_again, [])

    def test_a_write_while_the_history_is_read_makes_it_old(self):
        h, bars = self.day_of()
        read = h.sessions

        def sessions(day):
            h.kline.revision += len(h.loads) == 0
            return read(day)

        h.recorder.history_sessions = sessions
        h.recorder.periodic()
        h.feed(bars[:2])
        self.assertEqual(h.loads, [h.day] * 2)

    def test_the_day_before_completed_before_the_open_is_loaded_again(self):
        h, bars = self.day_of()
        whole, day = h.history, h.day
        h.history = replace(whole, sessions=(*whole.sessions[:-1], replace(whole.sessions[-1], minutes=whole.sessions[-1].minutes[:5])))
        h.recorder.periodic()
        h.clock += timedelta(minutes=2)
        h.recorder.periodic()
        self.assertEqual(h.loads, [day])  # nothing was written meanwhile
        h.history, h.kline.revision = whole, 1
        h.clock += timedelta(minutes=2)
        h.recorder.periodic()
        self.assertEqual(h.loads, [day] * 2)
        h.feed(bars[:3])
        self.assertEqual(h.loads, [day] * 2)
        self.assertEqual([tuple(row) for row in h.made('ES10')], [short(event) for event in rules.es_replay(whole, bars[:3], 'ES10', day).events])

    def test_a_change_after_the_last_look_is_loaded_at_the_first_trade(self):
        h, bars = self.day_of()
        whole = h.history
        h.history = replace(whole, sessions=whole.sessions[:-1])
        h.previous = whole.sessions[-1].trade_date - timedelta(days=1)
        while h.previous != h.history.sessions[-1].trade_date:
            h.previous -= timedelta(days=1)
        h.kline.before = (*path_bars(h.previous, ((0, 20000), (299, 20000)), 300), *h.kline.before)
        h.recorder.periodic()
        h.history, h.previous, h.kline.revision = whole, None, 1
        h.feed(bars[:3])
        self.assertEqual(h.loads, [h.day] * 2)
        self.assertTrue(h.made('ES10'))

    def test_a_change_that_leaves_the_day_before_unusable_is_unobserved(self):
        h, bars = self.day_of()
        h.recorder.periodic()
        h.kline.unsynced, h.kline.revision = {h.history.sessions[-1].trade_date}, 1
        h.feed(bars[:3])
        self.assert_refused(h, 'shadow_previous_day_incomplete')

    def test_a_store_that_cannot_say_whether_it_changed_is_unobserved(self):
        h, bars = self.day_of()
        h.recorder.periodic()
        with patch.object(Kline, 'revision', property(lambda kline: (_ for _ in ()).throw(DomainError('official_stock_invalid'))), create=True):
            del h.kline.__dict__['revision']
            h.recorder.periodic()
            self.assertEqual(h.recorder.fault, '')
            h.feed(bars[:3])
        self.assert_refused(h, 'kline_store_unavailable')

    def test_what_was_loaded_for_another_day_is_not_used(self):
        h, bars = self.day_of()
        h.recorder.periodic()
        h.recorder._preloaded = replace(h.recorder._preloaded, day=h.day - timedelta(days=1))
        h.feed(bars[:2])
        self.assertEqual(h.loads, [h.day] * 2)

    def test_history_that_changed_after_the_open_is_unobserved_when_judged(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                h, bars = self.day_of()
                h.feed(bars)
                if changed:
                    first, *rest = h.history.sessions
                    h.history = replace(h.history, sessions=(replace(first, minutes=first.minutes[:-1]), *rest))
                h.finalize(bars)
                expected = ('UNOBSERVED', 'shadow_history_changed') if changed else ('OBSERVED', '')
                self.assertEqual(h.store.days('ES10', rules.strategy_version('ES10'))[h.day], expected)
                self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18'))[h.day], ('OBSERVED', ''))

    def test_a_restart_in_the_first_minute_does_not_go_on_with_another_history(self):
        h, bars = self.day_of()
        tick, forming = next(ticks_of(bars[0]))
        h.tick(tick, forming)
        made = h.made('ES10')
        h.close()
        h.history = replace(h.history, sessions=h.history.sessions[1:])
        h.start()
        h.feed(bars[:3])
        self.assertEqual(h.view('ES10').code, 'shadow_history_changed')
        self.assertEqual(h.made('ES10'), made)

    def test_the_mark_of_a_history_follows_its_values(self):
        history = history_before(*ES_DAYS['entry'])
        first, *rest = history.sessions
        minute = first.minutes[0]
        same = replace(history, sessions=(replace(first, minutes=(replace(minute, open=D(str(minute.open) + '.0')), *first.minutes[1:])), *rest))
        self.assertEqual(rules.history_digest(same), rules.history_digest(history))
        for name in ('index', 'open', 'high', 'low', 'close', 'volume'):
            other = replace(minute, **{name: getattr(minute, name) + 1})
            with self.subTest(name):
                changed = replace(history, sessions=(replace(first, minutes=(other, *first.minutes[1:])), *rest))
                self.assertNotEqual(rules.history_digest(changed), rules.history_digest(history))


class IncompleteHistoryTests(RecorderTest):
    """N2: what the download brought is less than what the shadow saw, and the verdict is for good."""

    NEXT = NORMAL_DAY + timedelta(days=1)

    def seen(self, history, *, feed=True):
        """The day of the shadow with this much of it downloaded, asked at 14:00."""
        _, bars = ds18_day('normal')
        h = self.harness()
        if feed:
            h.feed(bars)
        h.finalize(history(bars))
        return h, bars

    def verdict(self, h, day=NORMAL_DAY):
        return h.store.days('DS18', rules.strategy_version('DS18')).get(day)

    def next_day(self, h, minute=0):
        """The next trading day is over and downloaded as well."""
        h.kline.bars = (*h.kline.bars, *path_bars(self.NEXT, ((0, 20000), (299, 20000)), 300))
        h.finalize(at=rules.session_open(self.NEXT).replace(hour=14, minute=minute))

    HOLES = {
        'to eleven': lambda bars: bars[:135],
        'one minute': lambda bars: bars[:200] + bars[201:],
        'the last minute': lambda bars: bars[:-1],
        '2026-01-08': lambda bars: bars[:189] + bars[198:],  # the holes the real K-line store has on these days
        '2026-01-09': lambda bars: bars[:222] + bars[232:],
        '2026-11-24': lambda bars: tuple(bar for index, bar in enumerate(bars) if index < 108 or index % 4),
        'nothing': lambda bars: (),
    }

    def test_a_part_of_the_day_is_waited_for_and_then_judged_whole(self):
        for name, cut in self.HOLES.items():
            with self.subTest(name):
                h, bars = self.seen(cut)
                self.assertIsNone(self.verdict(h))
                self.assertEqual(h.store.history_minutes(NORMAL_DAY), {})  # these stay as first written
                h.finalize(bars, at=h.clock + timedelta(minutes=1))
                self.assertEqual(self.verdict(h), ('OBSERVED', ''))

    def test_what_is_still_missing_after_the_next_trading_day_is_unobserved_with_its_reason(self):
        for name, cut in self.HOLES.items():
            with self.subTest(name):
                h, bars = self.seen(cut)
                h.kline.unsynced = {self.NEXT}
                self.next_day(h)
                self.assertIsNone(self.verdict(h))  # that day is not downloaded yet
                h.kline.unsynced = set()
                h.finalize(at=h.clock + timedelta(minutes=1))
                self.assertEqual(self.verdict(h), ('UNOBSERVED', 'shadow_history_incomplete'))
                h.finalize(bars, at=h.clock + timedelta(minutes=1))
                self.assertEqual(self.verdict(h), ('UNOBSERVED', 'shadow_history_incomplete'))
                self.assertEqual(h.view().observed_days, 0)

    def test_a_day_the_download_never_reached_is_unobserved_too(self):
        h, bars = self.seen(lambda bars: bars[:135])
        h.kline.unsynced = {NORMAL_DAY}
        self.next_day(h)
        self.assertEqual(self.verdict(h), ('UNOBSERVED', 'shadow_history_incomplete'))
        self.assertEqual(h.store.history_minutes(NORMAL_DAY), {})  # they may be the live ones

    def test_a_holiday_in_between_does_not_end_the_waiting(self):
        h, bars = self.seen(lambda bars: bars[:135])
        h.finalize(at=rules.session_open(self.NEXT).replace(hour=14))  # downloaded, and there is nothing of that day
        self.assertIsNone(self.verdict(h))
        h.finalize(bars, at=h.clock + timedelta(minutes=1))
        self.assertEqual(self.verdict(h), ('OBSERVED', ''))

    def test_a_trading_day_given_up_without_a_trade_is_no_holiday(self):
        for trading in (True, False):
            with self.subTest(trading=trading):
                h = self.harness()
                h.previous = NORMAL_DAY if trading else NORMAL_DAY - timedelta(days=1)  # what the calendar says before the next day
                h.clock = rules.session_open(NORMAL_DAY) + timedelta(minutes=5)
                h.code = 'subscription_limit_reached'
                h.recorder.periodic()
                h.code = ''
                self.next_day(h)
                self.assertEqual(self.verdict(h), ('UNOBSERVED', 'subscription_limit_reached') if trading else None)

    def test_a_store_that_does_not_answer_is_asked_again(self):
        h, bars = self.seen(lambda bars: bars[:135])
        with patch.object(h.kline, 'read', side_effect=OSError()):
            h.finalize(bars, at=h.clock + timedelta(minutes=1))
        self.assertEqual((h.recorder.fault, self.verdict(h)), ('', None))
        h.finalize(at=h.clock + timedelta(minutes=1))
        self.assertEqual(self.verdict(h), ('OBSERVED', ''))


class LateAndNotedTests(RecorderTest):
    def test_a_late_trade_gives_up_the_day_even_after_the_close(self):
        _, bars = ds18_day('normal')
        for name, at in (('in the session', 100), ('after the close', 299)):
            with self.subTest(name):
                h = self.harness()
                h.feed(bars[: at + 1])
                tick, _ = next(ticks_of(bars[at]))
                if at == 299:
                    h.clock = rules.session_end(NORMAL_DAY, False) + timedelta(seconds=30)
                h.recorder.offer_late(tick)
                h.drain()
                self.assertEqual(h.day_notes(), ['shadow_minute_incomplete'])

    def test_only_trades_refused_for_the_clock_are_said_to_be(self):
        h = self.harness()
        at = rules.session_open(NORMAL_DAY) + timedelta(minutes=3)
        h.recorder.offer_loss('tick_queue_overflow', at, at)
        h.drain()
        self.assertFalse(h.path.exists())
        h.recorder.offer_loss('tick_clock_behind', at - timedelta(hours=2), at)
        h.drain()
        self.assertEqual(h.day_notes(), ['shadow_clock_behind'])

    def test_a_late_trade_of_the_night_takes_nothing_from_the_day(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:10])
        tick, _ = next(ticks_of(bars[5]))
        h.recorder.offer_late(replace(tick, session='NIGHT'))
        h.drain()
        self.assertEqual(h.day_notes(), [])

    def test_a_restart_keeps_what_the_earlier_run_gave_up(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:10])
        h.recorder.offer_note('market_data_not_connected')
        h.drain()
        h.close()
        h.start()
        h.live = []
        h.feed(bars[10:60])
        self.assertEqual(h.made(), [])  # the entry of minute 46 is not taken up again
        self.assertEqual(h.view().code, 'market_data_not_connected')

    def test_a_fault_outside_the_session_takes_nothing_from_the_day(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        h.clock = rules.session_open(NORMAL_DAY).replace(hour=15)
        with self.assertLogs(shadow_record.logger, 'ERROR'):
            h.recorder.failed(ZeroDivisionError())
        for _ in range(h.recorder.queue.maxsize + 1):  # the night's trades run the queue full
            h.recorder.wake()
        h.drain()
        self.assertEqual(h.day_notes(), [])

    def test_a_drop_of_the_day_is_found_behind_one_of_the_night(self):
        _, bars = ds18_day('normal')
        tick, forming = next(ticks_of(bars[3]))
        for name, stamps, code in (
            ('day after night', (-600, 0), 'shadow_queue_overflow'),  # minutes from the trade: the thread was stuck since the night
            ('only the night', (-600, -300), None),
            ('after the close', (400, 700), None),
        ):
            with self.subTest(name), patch.object(shadow_record, 'QUEUE_LIMIT', 1):
                h = self.harness()
                h.recorder.wake()
                for shift in stamps:
                    h.clock = tick.received_at + timedelta(minutes=shift)
                    h.recorder.offer_tick(replace(tick, source_at=tick.source_at + timedelta(minutes=shift), received_at=h.clock), (forming,))
                h.clock = tick.received_at + timedelta(minutes=701)
                h.drain()
                self.assertEqual(h.day_notes(), [code] if code else [])

    def test_a_trade_received_before_the_decision_is_not_the_price_seen(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:46], poll=True)  # the close of minute 45 has decided the entry
        first, second = tuple(ticks_of(bars[46]))[:2]
        early = replace(first[0], source_at=bars[46].start, received_at=bars[46].start + LAG)  # in before the decision
        h.recorder.offer_tick(early, (*h.live, first[1]))
        h.drain()
        self.assertEqual(h.made(), [])
        h.tick(*second)
        (row,) = h.decisions()
        self.assertEqual(row.seen_price, second[0].price)

    def test_the_round_that_closes_a_minute_writes_it(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars[:2], poll=False)
        self.assertEqual(sorted(h.store.minutes(NORMAL_DAY)), [0])  # the second is not over until something says so
        h.live.append(replace(bars[1], final=True))
        h.clock = bars[1].end + timedelta(seconds=1)
        h.recorder.offer_bars(bars[1].instrument_id, tuple(h.live), h.clock, NORMAL_DAY)
        h.drain()
        self.assertEqual(sorted(h.store.minutes(NORMAL_DAY)), [0, 1])


class SameQuantityTests(RecorderTest):
    def test_the_two_nets_use_one_quantity_so_that_only_prices_differ(self):
        h = self.harness()
        entry_day, exit_day = NORMAL_DAY, NORMAL_DAY + timedelta(days=1)
        version = rules.strategy_version('ES10')
        entry = rules.ShadowEvent('ENTER', entry_day, entry_day, 'main', 1, 0, D('20001'), quantity=3)
        # The replay of the exit day has another window, another capital and so another size.
        exit_ = rules.ShadowEvent('EXIT', entry_day, exit_day, 'main', 1, 0, D('20099'), 'rule_exit', 5, D('99999'))
        h.store.finalize(entry_day, 'ES10', version, 'OBSERVED', '', (entry,), {})
        h.store.finalize(exit_day, 'ES10', version, 'OBSERVED', '', (exit_,), {})
        for event, seen in ((entry, D('20000')), (exit_, D('20100'))):
            h.store.add_decision(rules.ShadowDecision('ES10', version, 'p', 'c', -1, replace(event, net_pnl=None), seen, h.clock, h.clock, D('0')))
        (row,) = h.view('ES10').comparisons
        expected = rules.round_trip_net('ES10', 1, D('20001'), D('20099'), 3)
        self.assertEqual((row.quantity, row.result), (3, 'MATCH'))
        self.assertEqual((row.model_net_pnl, row.shadow_net_pnl), (expected, expected))


class StoreEdgeTests(RecorderTest):
    def test_the_first_bar_of_a_minute_stays(self):
        _, bars = ds18_day('normal')
        store = ShadowStore(Path(self.folder.name) / 'one.sqlite3')
        store.add_minute(NORMAL_DAY, 0, bars[0], False)
        store.add_minute(NORMAL_DAY, 0, replace(bars[0], close=bars[0].close + 1), True)
        first = store.minutes(NORMAL_DAY)[0]
        store.close()
        self.assertEqual(first, ((bars[0].open, bars[0].high, bars[0].low, bars[0].close), False))

    def test_a_file_that_opens_but_does_not_check_out_is_left_alone(self):
        path = Path(self.folder.name) / 'torn.sqlite3'
        store = ShadowStore(path)
        for index in range(400):
            store.add_note(NORMAL_DAY, 'DS18', f'code{index:04}' + 'x' * 80)
        store.close()
        raw = bytearray(path.read_bytes())
        raw[-4096:] = b'\xff' * 4096
        path.write_bytes(raw)
        again = ShadowStore(path)
        with self.assertRaises(DomainError) as caught:
            again.add_note(NORMAL_DAY, 'ES10', 'one more')
        again.close()
        self.assertEqual(caught.exception.code, 'shadow_store_damaged')
        self.assertEqual(path.read_bytes(), bytes(raw))


class OlderFileTests(RecorderTest):
    def test_a_file_of_the_first_format_opens_as_it_is_and_goes_on(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        before = h.decisions(), h.store.minutes(NORMAL_DAY), h.store.notes(NORMAL_DAY)
        h.close()
        with closing(sqlite3.connect(h.path, isolation_level=None)) as db:
            db.execute('DROP TABLE history_used')  # all that the first format lacks
            db.execute('PRAGMA user_version=1')
        h.start()
        self.assertEqual((h.decisions(), h.store.minutes(NORMAL_DAY), h.store.notes(NORMAL_DAY)), before)
        self.assertIsNone(h.store.history_used(NORMAL_DAY))
        h.finalize(bars)
        self.assertEqual(h.store.days('DS18', rules.strategy_version('DS18'))[NORMAL_DAY], ('OBSERVED', ''))
        h.store.add_history(NORMAL_DAY, 'one')
        h.store.add_history(NORMAL_DAY, 'two')
        self.assertEqual(h.store.history_used(NORMAL_DAY), 'one')  # the first stays

    def test_a_day_of_the_first_format_is_judged_without_the_mark_it_never_had(self):
        seed, day, settlements, bars = es_day('entry')
        h = self.harness(day=day, settlements=settlements, history=history_before(seed, day))
        h.feed(bars)
        with closing(sqlite3.connect(h.path, isolation_level=None)) as db:
            db.execute('DELETE FROM history_used')
        h.finalize(bars)
        self.assertEqual(h.store.days('ES10', rules.strategy_version('ES10'))[day], ('OBSERVED', ''))

    def test_a_file_of_a_later_format_is_left_alone(self):
        path = Path(self.folder.name) / 'later.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA user_version=99')
        store = ShadowStore(path)
        with self.assertRaises(DomainError) as caught:
            store.notes(NORMAL_DAY)
        store.close()
        self.assertEqual(caught.exception.code, 'shadow_store_damaged')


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

    def test_a_day_recorded_before_a_version_started_is_never_judged_with_it(self):
        _, bars = ds18_day('normal')
        next_day = NORMAL_DAY + timedelta(days=1)
        after = tuple(replace(row, start=row.start + timedelta(days=1), end=row.end + timedelta(days=1), trade_date=next_day) for row in bars)
        h = self.harness()
        h.feed(bars)  # not yet judged
        old = rules.strategy_version('ES10')
        with patch.object(es, 'IBS_TH', D('0.3')):
            h.close()
            h.day, h.clock, h.live, h.previous = next_day, rules.session_open(next_day) - timedelta(minutes=5), [], NORMAL_DAY
            h.start()
            h.feed(after)
            h.finalize((*bars, *after))
            for _ in range(3):  # one day each time
                h.finalize(at=h.clock + timedelta(minutes=2))
            new = rules.strategy_version('ES10')
            self.assertNotEqual(new, old)
            self.assertEqual(list(h.store.days('ES10', new)), [next_day])
        self.assertIn(NORMAL_DAY, h.store.days('ES10', old) or h.store.days('DS18', rules.strategy_version('DS18')))


class WaitingTests(RecorderTest):
    def test_an_export_carries_every_day_still_to_compare(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.feed(bars)
        decision = h.decisions()[0]
        events = [replace(decision.event, trade_date=day, entry_date=day) for day in (NORMAL_DAY + timedelta(days=n) for n in range(25))]
        store = SimpleNamespace(
            days=lambda strategy_id, version: {},
            model_events=lambda strategy_id, version: (),
            decisions=lambda strategy_id, version: tuple(replace(decision, event=event) for event in events),
        )
        shown = shadow_record.compose_view(store, ShadowQuery('DS18'), 'WAITING', '', None)
        every = shadow_record.compose_view(store, ShadowQuery('DS18', all_rows=True), 'WAITING', '', None)
        self.assertEqual((len(shown.today), len(every.today)), (shadow_record.ROWS, 25))


class FaultTests(RecorderTest):
    def test_a_damaged_file_stops_the_record_and_is_left_as_it_is(self):
        _, bars = ds18_day('normal')
        h = self.harness()
        h.path.parent.mkdir(parents=True)
        h.path.write_bytes(b'not a database at all' * 100)
        h.feed(bars[:60])  # nothing raises to the caller
        view = h.view()
        self.assertEqual((view.state, view.code, view.comparisons), ('STOPPED', 'shadow_store_damaged', ()))
        self.assertEqual(view.version, '')  # nothing was read: the screen keeps what it had and shows no zeros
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
        self.assertEqual((view.match_rate, view.mean_price_gap, view.simulated), (D('1'), D('0'), 'UNSUPPORTED'))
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
